"""A Dataverse source sorted on a linked table, against a fake that behaves like the
service: such a query is paged by page number and silently ends at 50,000 rows, while a
query sorted on the root table is paged with a cookie and has no limit."""

from __future__ import annotations

import re
import sqlite3
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree as ET

import httpx
import pytest
import respx
from relfixtures import metadata

from d365tool import fetchpaging
from d365tool.jobs import load_job
from d365tool.jobs.runner import RunOptions, run_job

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
MORE = "@Microsoft.Dynamics.CRM.morerecords"
COOKIE = "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie"
N = 52_000
# How the service decides (kept before a test replaces the runner's copy).
LEGACY = fetchpaging.needs_rewrite

JOB = """
job: linked-sort
sources:
  accounts:
    type: dataverse
    fetchxml: |-
      <fetch>
        <entity name="account">
          <attribute name="accountid" />
          <attribute name="name" />
          <link-entity name="contact" from="contactid" to="primarycontactid" alias="pc">
            <attribute name="lastname" />
            <order attribute="lastname" />
          </link-entity>
        </entity>
      </fetch>
"""


class LegacyPagingServer:
    def __init__(self, n: int):
        self.n = n
        self.requests: list[ET.Element] = []

    def record(self, i: int) -> dict[str, Any]:
        return {
            "accountid": f"00000000-0000-0000-0000-{i + 1:012d}",
            "name": f"Contoso {i:06d}",
            # Reverse order, so the linked sort differs from the id order.
            "pc.lastname": f"Lastname {self.n - i:06d}",
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        root = ET.fromstring(request.url.params["fetchXml"])
        if root.get("aggregate") == "true":
            return httpx.Response(200, json={"value": [{"n": self.n}]})
        self.requests.append(root)
        page = int(root.get("page", "1"))
        size = int(root.get("count", "5000"))
        legacy = LEGACY(root)
        limit = min(self.n, fetchpaging.LEGACY_LIMIT) if legacy else self.n
        start = (page - 1) * size
        end = min(start + size, limit)
        body: dict[str, Any] = {"value": [self.record(i) for i in range(start, end)]}
        if end < limit:
            body[MORE] = True
            if not legacy:
                inner = quote(quote(f'<cookie page="{page}"/>'))
                body[COOKIE] = f'<cookie pagenumber="{page + 1}" pagingcookie="{inner}" />'
        return httpx.Response(200, json=body)


@pytest.fixture
def server():
    fake = LegacyPagingServer(N)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        router.get(url__regex=re.escape(BASE) + r"accounts\?.*").mock(side_effect=fake)
        yield fake


def go(store, client, profile, tmp_path):
    return run_job(
        load_job(JOB),
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
        metadata=metadata(),
    )


async def test_linked_sort_is_paged_with_a_cookie_and_sorted_after(
    store, client, profile, tmp_path, server
):
    rep = await go(store, client, profile, tmp_path)
    assert rep.status == "ok", rep.errors
    assert rep.sources["accounts"]["rows"] == N
    sent = server.requests[0]
    assert sent.find("entity/link-entity/order") is None, "the linked sort was moved out"
    assert sent.find("entity/order").get("attribute") == "accountid"
    assert all(r.get("paging-cookie") for r in server.requests[1:])
    con = sqlite3.connect(rep.database)
    try:
        names = [r[0] for r in con.execute('SELECT "pc.lastname" FROM accounts ORDER BY rowid')]
    finally:
        con.close()
    assert len(names) == N and len(set(names)) == N
    assert names == sorted(names), "staged rows follow the query's own (linked) sort"


async def test_without_the_rewrite_the_limit_fails_loudly(
    store, client, profile, tmp_path, server, monkeypatch
):
    monkeypatch.setattr(fetchpaging, "needs_rewrite", lambda root: False)
    rep = await go(store, client, profile, tmp_path)
    assert rep.status == "failed"
    assert "50,000" in rep.errors[0] and "incomplete" in rep.errors[0]
    assert not any(r.get("paging-cookie") for r in server.requests)
