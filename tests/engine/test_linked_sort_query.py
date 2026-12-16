"""SQL sorted on a joined table: read with cookie paging past the legacy limit, then sorted
(and TOP applied) locally, in `d365 sql` / the Query page and in job sources."""

from __future__ import annotations

import re
import sqlite3

import pytest
import respx

from d365tool import fetchpaging
from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile
from d365tool.jobs import load_job
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.query_runner import LocalRowLimitError, QueryProgress, execute_translated
from d365tool.sql import translate
from d365tool.store import Store

from .conftest import FakeTokens
from .linkfixtures import BASE, FORMATTED, LinkedSortServer, metadata

N = 120
PROFILE = Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI)
JOIN = "FROM contact c JOIN account a ON c.parentcustomerid = a.accountid"


@pytest.fixture(autouse=True)
def small_limit(monkeypatch):
    monkeypatch.setattr(fetchpaging, "LEGACY_LIMIT", 50)


@pytest.fixture
def server():
    fake = LinkedSortServer(N)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        router.get(url__regex=re.escape(BASE) + r"contacts\?.*").mock(side_effect=fake)
        yield fake


async def run(sql: str, **kw):
    meta = metadata()
    q = translate(sql, meta, page_size=10, allow_local=True)
    async with DataverseClient(PROFILE, token_provider=FakeTokens(), http2=False) as client:
        return await execute_translated(client, meta, sql, q, page_size=10, **kw)


def expected_names(desc: bool = False) -> list[str]:
    return sorted((f"Account {N - i:06d}" for i in range(N)), reverse=desc)


async def test_sql_sorted_on_a_joined_table_reads_past_the_limit(server):
    res = await run(f"SELECT c.fullname, a.name {JOIN} ORDER BY a.name")
    assert len(res.rows) == N and res.rows_fetched == N
    assert [r[1] for r in res.rows] == expected_names()
    first = server.requests[0]
    assert first.find("entity/link-entity/order") is None
    assert first.find("entity/order").get("attribute") == "contactid"
    assert all(r.get("paging-cookie") for r in server.requests[1:])
    assert any("applied after reading" in w for w in res.warnings)


async def test_descending_and_progress(server):
    progress = QueryProgress()
    res = await run(f"SELECT c.fullname, a.name {JOIN} ORDER BY a.name DESC", progress=progress)
    assert [r[1] for r in res.rows] == expected_names(desc=True)
    assert progress.local and progress.fetched == N and progress.rows == res.rows


async def test_top_is_applied_after_the_local_sort(server):
    res = await run(f"SELECT TOP 70 c.fullname, a.name {JOIN} ORDER BY a.name")
    assert [r[1] for r in res.rows] == expected_names()[:70]
    assert res.rows_fetched == N, "every row is read before the TOP"
    assert any("TOP 70" in w and "every matching row" in w for w in res.warnings)
    assert all(r.get("top") is None for r in server.requests)


async def test_top_within_the_limit_is_left_to_the_server(server):
    res = await run(f"SELECT TOP 20 c.fullname, a.name {JOIN} ORDER BY a.name")
    assert [r[1] for r in res.rows] == expected_names()[:20]
    sent = server.requests[0]
    assert sent.get("top") == "20" and sent.find("entity/link-entity/order") is not None
    assert not any("applied after reading" in w for w in res.warnings)


async def test_max_rows_truncates_after_sorting(server):
    res = await run(f"SELECT c.fullname, a.name {JOIN} ORDER BY a.name", max_rows=5)
    assert res.truncated and [r[1] for r in res.rows] == expected_names()[:5]


async def test_local_row_cap_applies(server):
    with pytest.raises(LocalRowLimitError):
        await run(f"SELECT c.fullname, a.name {JOIN} ORDER BY a.name", max_local_rows=30)


async def test_local_remainder_scan_is_rewritten_too(server):
    res = await run(f"SELECT c.fullname, UPPER(a.name) AS u {JOIN} ORDER BY a.name")
    assert res.backend == "fetchxml+sqlite"
    assert [r[1] for r in res.rows] == [n.upper() for n in expected_names()]
    assert server.requests[0].find("entity/link-entity/order") is None
    assert any("applied after reading" in w for w in res.warnings)


async def test_without_the_rewrite_the_client_fails_loudly(server, monkeypatch):
    monkeypatch.setattr(fetchpaging, "needs_rewrite", lambda root: False)
    with pytest.raises(fetchpaging.PagingLimitError):
        await run(f"SELECT c.fullname, a.name {JOIN} ORDER BY a.name")


def test_label_sorted_columns_use_the_formatted_value():
    plan = fetchpaging.plan_paging(
        "<fetch><entity name='contact'><attribute name='fullname'/>"
        "<order attribute='parentcustomerid'/>"
        "<link-entity name='account' from='accountid' to='parentcustomerid' alias='a'>"
        "<order attribute='name'/></link-entity></entity></fetch>",
        lambda n: metadata().get_entity(n),
    )
    assert plan is not None and plan.label_sorted == {"parentcustomerid"}
    rec = {
        "_parentcustomerid_value": "guid",
        "_parentcustomerid_value" + FORMATTED: "Contoso",
        "a.name": "x",
    }
    assert plan.values(rec) == ["Contoso", "x"]
    rows = [([None], 1), (["b"], 2), (["A"], 3)]
    fetchpaging.sort_rows(rows, [fetchpaging.SortKey(None, "n", False)])
    assert [r for _, r in rows] == [1, 3, 2], "nulls first, text regardless of case"


JOB = f"""
job: linked-sort-sql
sources:
  people:
    type: dataverse
    sql: SELECT TOP 70 c.fullname, a.name AS account {JOIN} ORDER BY a.name DESC
"""


async def test_job_sql_source_sorted_on_a_joined_table(server, tmp_path, monkeypatch):
    store = Store(tmp_path / "store.sqlite")
    client = DataverseClient(PROFILE, token_provider=FakeTokens(), http2=False)
    try:
        rep = await run_job(
            load_job(JOB),
            profile_name="dev",
            profile=PROFILE,
            store=store,
            client=client,
            options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
            metadata=metadata(),
        )
    finally:
        await client.aclose()
        store.close()
    assert rep.status == "ok", rep.errors
    assert rep.sources["people"]["rows"] == 70
    assert any("TOP 70" in w for w in rep.warnings)
    assert all(r.find("entity/link-entity/order") is None for r in server.requests)
    con = sqlite3.connect(rep.database)
    try:
        cols = [d[0] for d in con.execute("SELECT * FROM people LIMIT 0").description]
        names = [r[0] for r in con.execute("SELECT account FROM people ORDER BY rowid")]
    finally:
        con.close()
    assert cols == ["fullname", "account"], "the hidden sort columns are dropped"
    assert names == expected_names(desc=True)[:70]


@pytest.fixture
def grouped():
    fake = LinkedSortServer(N, group=2)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        router.get(url__regex=re.escape(BASE) + r"contacts\?.*").mock(side_effect=fake)
        yield fake


def distinct_names(fake: LinkedSortServer, desc: bool = False) -> list[str]:
    first: dict[str, str] = {}
    for i in range(fake.n):
        name = fake.record(i)["a.name"]
        first.setdefault(name.casefold(), name)
    return sorted(first.values(), key=str.casefold, reverse=desc)


async def test_distinct_sorted_on_a_joined_table_reads_past_the_limit(grouped):
    expected = distinct_names(grouped)
    assert len(expected) > fetchpaging.LEGACY_LIMIT
    res = await run(f"SELECT DISTINCT a.name {JOIN} ORDER BY a.name")
    assert [r[0] for r in res.rows] == expected
    assert res.rows_fetched == N
    assert all(r.get("distinct") is None for r in grouped.requests)
    assert all(r.find("entity/link-entity/order") is None for r in grouped.requests)
    assert any("DISTINCT is applied after reading" in w for w in res.warnings)


async def test_distinct_top_desc_is_applied_after_the_local_sort(grouped):
    res = await run(f"SELECT DISTINCT TOP 55 a.name {JOIN} ORDER BY a.name DESC")
    assert [r[0] for r in res.rows] == distinct_names(grouped, desc=True)[:55]
    assert all(r.get("top") is None for r in grouped.requests)


async def test_distinct_matches_the_server_when_it_can_sort(grouped, monkeypatch):
    sql = f"SELECT DISTINCT TOP 100 a.name {JOIN} ORDER BY a.name DESC"
    local = await run(sql)
    monkeypatch.setattr(fetchpaging, "LEGACY_LIMIT", 1000)
    grouped.requests.clear()
    server_side = await run(sql)
    assert grouped.requests[0].get("distinct") == "true"
    assert local.rows == server_side.rows and len(local.rows) == len(distinct_names(grouped))


async def test_distinct_without_the_rewrite_fails_loudly(grouped, monkeypatch):
    monkeypatch.setattr(fetchpaging, "needs_rewrite", lambda root: False)
    with pytest.raises(fetchpaging.PagingLimitError):
        await run(f"SELECT DISTINCT a.name {JOIN} ORDER BY a.name")


def test_seen_rows_compare_text_regardless_of_case():
    seen = fetchpaging.SeenRows()
    assert seen.first(["Acme", 1]) and not seen.first(["ACME", 1]) and seen.first(["Acme", 2])
    assert seen.first([None, ["x"]]) and not seen.first([None, ["x"]])


DISTINCT_JOBS = {
    "fetchxml": """
job: linked-sort-distinct
sources:
  names:
    type: dataverse
    fetchxml: |
      <fetch distinct="true">
        <entity name="contact">
          <link-entity name="account" from="accountid" to="parentcustomerid" alias="a">
            <attribute name="name"/>
            <order attribute="name" descending="true"/>
          </link-entity>
        </entity>
      </fetch>
""",
    "sql": f"""
job: linked-sort-distinct
sources:
  names:
    type: dataverse
    sql: SELECT DISTINCT TOP 55 a.name AS "a.name" {JOIN} ORDER BY a.name DESC
""",
}


@pytest.mark.parametrize("kind", sorted(DISTINCT_JOBS))
async def test_job_source_distinct_sorted_on_a_joined_table(grouped, tmp_path, kind):
    store = Store(tmp_path / "store.sqlite")
    client = DataverseClient(PROFILE, token_provider=FakeTokens(), http2=False)
    try:
        rep = await run_job(
            load_job(DISTINCT_JOBS[kind]),
            profile_name="dev",
            profile=PROFILE,
            store=store,
            client=client,
            options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
            metadata=metadata(),
        )
    finally:
        await client.aclose()
        store.close()
    assert rep.status == "ok", rep.errors
    expected = distinct_names(grouped, desc=True)[: 55 if kind == "sql" else None]
    assert all(r.get("distinct") is None for r in grouped.requests)
    con = sqlite3.connect(rep.database)
    try:
        cols = [d[0] for d in con.execute("SELECT * FROM names LIMIT 0").description]
        names = [r[0] for r in con.execute('SELECT "a.name" FROM names ORDER BY rowid')]
    finally:
        con.close()
    assert cols == ["a.name"]
    assert [n.casefold() for n in names] == [n.casefold() for n in expected]
    assert rep.sources["names"]["rows"] == len(expected)
