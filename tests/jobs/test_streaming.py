"""Sources and destinations move rows in batches: staging, resume points, column growth,
type inference after staging, duplicate input rows across chunks, exact max_errors."""

from __future__ import annotations

import csv
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
import respx
from relfixtures import metadata

from d365tool.connectors import sqldb
from d365tool.jobs import control as control_mod
from d365tool.jobs import load_job
from d365tool.jobs import runner as runner_mod
from d365tool.jobs.control import StoreRunControl
from d365tool.jobs.runner import JobRunner, RunOptions, run_job

C = [f"11111111-0000-0000-0000-00000000000{i}" for i in range(1, 6)]
API = "https://api.contoso.com/v1/"


@pytest.fixture(autouse=True)
def small_batches(monkeypatch):
    monkeypatch.setattr(runner_mod, "STAGE_ROWS", 2)
    monkeypatch.setattr(control_mod, "POLL_S", 0.0)
    monkeypatch.setattr(control_mod, "PAUSED_POLL_S", 0.01)


def go(job, store, client, profile, tmp_path, **kw):
    opts = RunOptions(
        base_dir=tmp_path,
        log_root=tmp_path / "logs",
        chunk_rows=kw.pop("chunk_rows", 10_000),
        dry_run=kw.pop("dry_run", False),
    )
    return run_job(
        load_job(job) if isinstance(job, str) else job,
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=opts,
        metadata=kw.pop("meta", None) or metadata(),
        **kw,
    )


def rows_of(rep, name):
    con = sqlite3.connect(rep.database)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
    finally:
        con.close()


def stop_at(monkeypatch, ctl, node):
    """Ask the run to stop when it reaches `node` (once)."""
    original = JobRunner.gate
    hit = []

    async def gate(self, n):
        if n == node and not hit:
            hit.append(n)
            ctl.command("stop")
        return await original(self, n)

    monkeypatch.setattr(JobRunner, "gate", gate)
    return hit


def count_staged(monkeypatch):
    """Rows appended to job tables per table name."""
    original = JobRunner._stage_rows
    seen: dict[str, int] = {}

    def spy(self, table, cols, rows, *, create):
        seen[table] = seen.get(table, 0) + len(rows)
        return original(self, table, cols, rows, create=create)

    monkeypatch.setattr(JobRunner, "_stage_rows", spy)
    return seen


async def test_files_stream_with_growing_columns(store, client, profile, tmp_path, monkeypatch):
    inbox = tmp_path / "in"
    inbox.mkdir()
    (inbox / "a.csv").write_text("id,name\n1,Contoso\n2,Fabrikam\n3,Litware\n", encoding="utf-8")
    (inbox / "b.csv").write_text("ID,name,city\n4,Northwind,Leeds\n", encoding="utf-8")
    seen = count_staged(monkeypatch)
    job = 'job: f\nsources:\n  c: {type: csv, files: "in/*.csv"}\n'
    rep = await go(job, store, client, profile, tmp_path)
    assert rep.status == "ok", rep.errors
    got = rows_of(rep, "c")
    assert list(got[0]) == ["id", "name", "city", "_file"]
    assert [r["id"] for r in got] == ["1", "2", "3", "4"]
    assert got[3] == {"id": "4", "name": "Northwind", "city": "Leeds", "_file": "b.csv"}
    assert rep.sources["c"] == {"type": "csv", "files": 2, "rows": 4}
    assert seen["c"] == 4


async def test_infer_types_sees_every_batch(store, client, profile, tmp_path):
    (tmp_path / "t.csv").write_text("n,r,code\n1,1,1\n2,2.5,2\n3,3,3\n4,4,007\n", encoding="utf-8")
    job = "job: t\nsources:\n  t: {type: csv, path: t.csv, infer_types: true}\n"
    rep = await go(job, store, client, profile, tmp_path)
    assert rep.status == "ok", rep.errors
    got = rows_of(rep, "t")
    assert [r["n"] for r in got] == [1, 2, 3, 4]
    assert [r["r"] for r in got] == [1.0, 2.5, 3.0, 4.0]
    assert [r["code"] for r in got] == ["1", "2", "3", "007"]


async def test_declared_type_error_names_the_input_row(store, client, profile, tmp_path):
    (tmp_path / "t.csv").write_text("n\n1\n2\n3\nx\n", encoding="utf-8")
    job = "job: t\nsources:\n  t: {type: csv, path: t.csv, types: {n: integer}}\n"
    rep = await go(job, store, client, profile, tmp_path)
    assert rep.status == "failed" and "row 4, column n" in rep.errors[0]


async def test_file_source_resumes_from_its_row_offset(
    store, client, profile, tmp_path, monkeypatch
):
    lines = ["id,name"] + [f"{i},Contoso {i}" for i in range(7)]
    (tmp_path / "big.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    job = load_job("job: r\nsources:\n  big: {type: csv, path: big.csv}\n")
    ctl = StoreRunControl.start(store, "job", "r")
    stop_at(monkeypatch, ctl, "source:big/batch:3")
    rep = await go(job, store, client, profile, tmp_path, control=ctl)
    assert rep.status == "stopped"
    seen = count_staged(monkeypatch)
    again = await go(job, store, client, profile, tmp_path, resume_from=rep.run_id)
    assert again.status == "ok", again.errors
    assert seen["big"] == 3, "only the rows after the stored offset are staged again"
    assert [r["id"] for r in rows_of(again, "big")] == [str(i) for i in range(7)]


async def test_file_source_with_changed_files_reads_again(
    store, client, profile, tmp_path, monkeypatch
):
    inbox = tmp_path / "in"
    inbox.mkdir()
    for f in ("a", "b"):
        (inbox / f"{f}.csv").write_text("id\n1\n2\n3\n", encoding="utf-8")
    job = load_job('job: r\nsources:\n  x: {type: csv, files: "in/*.csv"}\n')
    ctl = StoreRunControl.start(store, "job", "r")
    stop_at(monkeypatch, ctl, "source:x/batch:2")
    rep = await go(job, store, client, profile, tmp_path, control=ctl)
    assert rep.status == "stopped"
    (inbox / "c.csv").write_text("id\n9\n", encoding="utf-8")
    again = await go(job, store, client, profile, tmp_path, resume_from=rep.run_id)
    assert again.status == "ok", again.errors
    assert any("files changed" in w for w in again.warnings)
    assert [r["id"] for r in rows_of(again, "x")] == ["1", "2", "3", "1", "2", "3", "9"]


@respx.mock
async def test_http_source_resumes_from_the_next_link(
    store, client, profile, tmp_path, monkeypatch
):
    def page(n: int, more: bool) -> httpx.Response:
        body = {"results": [{"id": n * 10 + i} for i in range(2)]}
        if more:
            body["next"] = f"{API}people?page={n + 1}"
        return httpx.Response(200, json=body)

    routes = [
        respx.get(f"{API}people", params={"page": str(n)}).mock(return_value=page(n, n < 3))
        for n in range(4)
    ]
    job = load_job(
        f"""
job: h
sources:
  people:
    type: http
    url: {API}people?page=0
    records: results
    pagination: {{kind: next_link, next_link: next}}
"""
    )
    ctl = StoreRunControl.start(store, "job", "h")
    stop_at(monkeypatch, ctl, "source:people/batch:3")
    rep = await go(job, store, client, profile, tmp_path, control=ctl)
    assert rep.status == "stopped"
    assert [r.call_count for r in routes] == [1, 1, 0, 0]
    again = await go(job, store, client, profile, tmp_path, resume_from=rep.run_id)
    assert again.status == "ok", again.errors
    assert [r.call_count for r in routes] == [1, 1, 1, 1], "staged pages are not read again"
    assert [r["id"] for r in rows_of(again, "people")] == [0, 1, 10, 11, 20, 21, 30, 31]
    assert again.sources["people"]["pages"] == 4


class FakeDb:
    def __init__(self, fail_at: int | None = None):
        self.batches: list[list] = []
        self.commits = 0
        self.rollbacks = 0
        self.fail_at = fail_at


def fake_driver(db: FakeDb):
    class Cur:
        def execute(self, sql, params=None):
            pass

        def executemany(self, sql, rows):
            if db.fail_at is not None and len(db.batches) == db.fail_at:
                raise RuntimeError("constraint violated")
            db.batches.append(list(rows))

        def close(self):
            pass

    class Conn:
        def cursor(self, *a, **kw):
            return Cur()

        def commit(self):
            db.commits += 1

        def rollback(self):
            db.rollbacks += 1

        def close(self):
            pass

    return SimpleNamespace(connect=lambda *a, **kw: Conn(), Error=RuntimeError)


DB_JOB = """
job: db
sources:
  rows: {type: csv, path: rows.csv}
destinations:
  - type: postgres
    from: rows
    table: public.rows
    host: db.contoso.com
    database: crm
    batch_size: 2
"""


@pytest.mark.parametrize("fail_at", [None, 2])
async def test_db_destination_streams_in_one_transaction(
    store, client, profile, tmp_path, monkeypatch, fail_at
):
    (tmp_path / "rows.csv").write_text(
        "id\n" + "\n".join(str(i) for i in range(7)) + "\n", encoding="utf-8"
    )
    db = FakeDb(fail_at)
    monkeypatch.setattr(sqldb, "driver", lambda kind: fake_driver(db))
    rep = await go(DB_JOB, store, client, profile, tmp_path, chunk_rows=3)
    if fail_at is None:
        assert rep.status == "ok", rep.errors
        assert [len(b) for b in db.batches] == [2, 1, 2, 1, 1]
        assert db.commits == 1 and db.rollbacks == 0
        assert rep.destinations[0].written == 7
    else:
        assert rep.status == "failed"
        assert "rolled back" in rep.errors[0]
        assert db.commits == 0 and db.rollbacks >= 1


async def test_csv_and_xlsx_destinations_stream(store, client, profile, tmp_path):
    (tmp_path / "rows.csv").write_text(
        "id,name\n" + "\n".join(f"{i},n{i}" for i in range(5)) + "\n", encoding="utf-8"
    )
    job = """
job: out
sources:
  rows: {type: csv, path: rows.csv}
destinations:
  - {type: csv, from: rows, path: out/a.csv, name: copy, when: "id <> '3'"}
  - {type: xlsx, from: rows, path: out/a.xlsx}
"""
    rep = await go(job, store, client, profile, tmp_path, chunk_rows=2)
    assert rep.status == "ok", rep.errors
    with (tmp_path / "out" / "a.csv").open(encoding="utf-8-sig") as fh:
        assert [r[0] for r in csv.reader(fh)] == ["id", "0", "1", "2", "4"]
    assert [r["id"] for r in rows_of(rep, "copy")] == ["0", "1", "2", "4"]
    from openpyxl import load_workbook

    ws = load_workbook(tmp_path / "out" / "a.xlsx").active
    assert [c.value for c in ws["A"]] == ["id", "0", "1", "2", "3", "4"]


def dup_job(policy: str) -> str:
    return f"""
job: dups
compare: false  # no current-value reads: nothing here answers them
sources:
  people: {{type: csv, path: people.csv}}
destinations:
  - name: load
    entity: contact
    from: people
    action: upsert
    match: {{primary_key: contactid, on_duplicate_input: {policy}}}
    columns:
      contactid: id
      lastname: name
"""


@pytest.mark.parametrize(
    ("policy", "results"),
    [
        ("error", ["would_upsert"] * 3 + ["invalid", "invalid"]),
        ("first", ["would_upsert"] * 3 + ["skipped", "skipped"]),
        ("last", ["skipped", "skipped"] + ["would_upsert"] * 3),
    ],
)
async def test_duplicate_input_rows_across_chunks(
    store, client, profile, tmp_path, policy, results
):
    ids = [C[0], C[1], C[2], C[0], C[1]]
    (tmp_path / "people.csv").write_text(
        "id,name\n" + "\n".join(f"{c},n{i}" for i, c in enumerate(ids)) + "\n", encoding="utf-8"
    )
    rep = await go(dup_job(policy), store, client, profile, tmp_path, chunk_rows=2, dry_run=True)
    d = rep.destinations[0]
    assert d.chunks == 3
    got = rows_of(rep, "load")
    assert [r["_result"] for r in got] == results
    assert d.counts == {"upsert": 3}
    if policy == "error":
        assert d.invalid == 2
        assert "same record as row 1" in got[3]["_error"]
        assert "same record as row 2" in got[4]["_error"]
    elif policy == "last":
        assert d.skipped == 2
        assert "same record as row 4" in got[0]["_error"]
    assert d.reconciled is True


@respx.mock
async def test_max_errors_counts_failures_of_earlier_chunks(store, client, profile, tmp_path):
    base = "https://org.crm.dynamics.com/api/data/v9.2/"
    calls = []

    def create(request):
        calls.append(request)
        return httpx.Response(400, json={"error": {"code": "0x1", "message": "bad row"}})

    respx.post(base + "contacts").mock(side_effect=create)
    respx.post(base + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(
        return_value=httpx.Response(400, json={"error": {"code": "0x1", "message": "bad"}})
    )
    respx.post(base + "$batch").mock(side_effect=create)
    (tmp_path / "people.csv").write_text(
        "name\n" + "\n".join(f"n{i}" for i in range(6)) + "\n", encoding="utf-8"
    )
    job = """
job: me
sources:
  people: {type: csv, path: people.csv}
destinations:
  - entity: contact
    from: people
    action: create
    columns: {lastname: name}
    errors: {mode: redirect, max_errors: 2}
    options: {batch_size: 1, concurrency: 1}
"""
    rep = await go(job, store, client, profile, tmp_path, chunk_rows=2)
    d = rep.destinations[0]
    assert rep.status == "failed"
    assert any("3 failed rows exceeds max_errors=2" in e for e in d.errors)
    assert d.failed == 3, "stops on the batch that goes over the limit"
