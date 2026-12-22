from __future__ import annotations

import csv
import json
from types import SimpleNamespace

import httpx
import pytest
import respx
from connfixtures import BASE, go, table
from openpyxl import Workbook

from d365tool.connectors import parquet, sqlserver

API = "https://api.contoso.com/v1/"


@pytest.fixture
def workdir(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    return d


async def test_csv_glob_json_and_sheet_index(store, client, workdir, tmp_path):
    inbox = workdir / "in"
    inbox.mkdir()
    (inbox / "a.csv").write_text("id,name\n1,Contoso\n", encoding="utf-8")
    (inbox / "b.csv").write_text("id,name,city\n2,Fabrikam,Leeds\n", encoding="utf-8")
    (workdir / "orders.jsonl").write_text(
        '{"id": 1, "customer": {"name": "Contoso"}}\n\n{"id": 2, "customer": {"name": "Fab"}}\n',
        encoding="utf-8",
    )
    (workdir / "doc.json").write_text(
        json.dumps({"data": {"rows": [{"k": "x", "tags": [1, 2]}]}}), encoding="utf-8"
    )
    wb = Workbook()
    wb.active.title = "Cover"
    ws = wb.create_sheet("Data")
    ws.append(["code", "qty"])
    ws.append(["A", 3])
    wb.save(workdir / "book.xlsx")
    job = """
job: files
sources:
  customers: {type: csv, files: "in/*.csv"}
  orders: {type: json, path: orders.jsonl}
  doc: {type: json, path: doc.json, records: data.rows}
  stock: {type: xlsx, path: book.xlsx, sheet: 2}
destinations:
  - type: csv
    from: customers
    path: out/customers.csv
    quoting: all
  - type: csv
    from: orders
    path: out/orders.csv
    mode: append
    header: false
"""
    (workdir / "out").mkdir()
    (workdir / "out" / "orders.csv").write_text("id,customer_name\n0,Old\n", encoding="utf-8")
    rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    assert table(rep, "customers") == [
        {"id": "1", "name": "Contoso", "city": None, "_file": "a.csv"},
        {"id": "2", "name": "Fabrikam", "city": "Leeds", "_file": "b.csv"},
    ]
    assert rep.sources["customers"]["files"] == 2
    assert table(rep, "orders") == [
        {"id": 1, "customer_name": "Contoso"},
        {"id": 2, "customer_name": "Fab"},
    ]
    assert table(rep, "doc") == [{"k": "x", "tags": "[1, 2]"}]
    assert table(rep, "stock") == [{"code": "A", "qty": 3}]
    text = (workdir / "out" / "customers.csv").read_text(encoding="utf-8-sig")
    assert text.splitlines()[0] == '"id","name","city","_file"'
    lines = list(csv.reader((workdir / "out" / "orders.csv").open(encoding="utf-8")))
    assert lines == [["id", "customer_name"], ["0", "Old"], ["1", "Contoso"], ["2", "Fab"]]


async def test_glob_without_matches_fails(store, client, workdir, tmp_path):
    rep = await go(
        "job: g\nsources:\n  x: {type: csv, files: 'none/*.csv'}\n",
        store,
        client,
        workdir,
        tmp_path,
    )
    assert rep.status == "failed" and "no files match" in rep.errors[0]


@pytest.mark.skipif(not parquet.available(), reason="pyarrow not installed")
async def test_parquet_round_trip(store, client, workdir, tmp_path):
    (workdir / "in.csv").write_text("id,name\n1,Contoso\n2,Fabrikam\n", encoding="utf-8")
    job = """
job: pq
sources:
  rows: {type: csv, path: in.csv}
destinations:
  - {type: parquet, from: rows, path: out/rows.parquet}
  - {type: parquet, from: rows, path: out/rows.parquet, mode: append}
"""
    rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    back = "job: pq2\nsources:\n  r: {type: parquet, path: out/rows.parquet}\n"
    rep = await go(back, store, client, workdir, tmp_path)
    assert [r["name"] for r in table(rep, "r")] == ["Contoso", "Fabrikam", "Contoso", "Fabrikam"]


async def test_http_source_and_destination(store, client, workdir, tmp_path):
    job = """
job: api
sources:
  people:
    type: http
    url: https://api.contoso.com/v1/people
    records: results
    pagination: {kind: next_link, next_link: next}
destinations:
  - type: http
    name: pushed
    from: people
    url: https://api.contoso.com/v1/import
    batch_size: 10
    columns: {fullName: name_full, "address.city": address_city}
    nest: true
"""
    pages = {
        None: {
            "results": [{"name": {"full": "Ann"}, "address": {"city": "Leeds"}}],
            "next": "?p=2",
        },
        "2": {"results": [{"name": {"full": "Bea"}, "address": {"city": "York"}}]},
    }
    posted = []
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(API + "people").mock(
            side_effect=lambda r: httpx.Response(200, json=pages[r.url.params.get("p")])
        )
        imp = router.post(API + "import").mock(
            side_effect=lambda r: posted.append(json.loads(r.content)) or httpx.Response(202)
        )
        rep = await go(job, store, client, workdir, tmp_path, dry_run=True)
        assert rep.status == "planned" and imp.call_count == 0
        d = rep.destinations[0]
        assert d.counts == {"send": 2}
        preview = json.loads(next((tmp_path / "logs").rglob("pushed.json")).read_text())
        assert preview[0][0] == {"fullName": "Ann", "address": {"city": "Leeds"}}
        assert {r["_result"] for r in table(rep, "pushed")} == {"would_send"}

        rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    assert posted == [
        [
            {"fullName": "Ann", "address": {"city": "Leeds"}},
            {"fullName": "Bea", "address": {"city": "York"}},
        ]
    ]
    out = table(rep, "pushed")
    assert [(r["_result"], r["_status"]) for r in out] == [("sent", 202), ("sent", 202)]


async def test_http_destination_failure_stops_the_job(store, client, workdir, tmp_path):
    (workdir / "in.csv").write_text("id\n1\n", encoding="utf-8")
    job = """
job: api2
sources:
  rows: {type: csv, path: in.csv}
destinations:
  - {type: http, from: rows, url: "https://api.contoso.com/v1/import", retries: 0}
"""
    with respx.mock(assert_all_mocked=True) as router:
        router.post(API + "import").mock(return_value=httpx.Response(400, text="bad"))
        rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "failed" and "HTTP 400" in rep.errors[0]


ENV_URL = "https://flows.contoso.com/sync?sig=secret123"
ENV_JOB = """
job: resync
sources:
  rows: {type: csv, path: in.csv}
destinations:
  - type: http
    name: synced
    from: rows
    url: "dataverse-env:new_SyncFlowURL"
    columns: {id: id}
    retries: 0
"""


def _env_var(router, value=ENV_URL, default=None):
    return router.get(BASE + "environmentvariabledefinitions").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "schemaname": "new_SyncFlowURL",
                        "defaultvalue": default,
                        "environmentvariabledefinition_environmentvariablevalue": (
                            [{"value": value}] if value else []
                        ),
                    }
                ]
            },
        )
    )


async def test_http_destination_url_from_an_environment_variable(store, client, workdir, tmp_path):
    (workdir / "in.csv").write_text("id\nA1\nA2\n", encoding="utf-8")
    posted = []
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        env = _env_var(router)
        hook = router.post(ENV_URL).mock(
            side_effect=lambda r: posted.append(json.loads(r.content)) or httpx.Response(200)
        )
        # A dry run neither reads the variable nor sends anything.
        rep = await go(ENV_JOB, store, client, workdir, tmp_path, dry_run=True)
        assert rep.status == "planned" and env.call_count == 0 and hook.call_count == 0
        rep = await go(ENV_JOB, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    assert env.call_count == 1 and posted == [{"id": "A1"}, {"id": "A2"}]
    assert rep.destinations[0].target == "dataverse-env:new_SyncFlowURL"
    logs = "".join(
        p.read_text(errors="ignore")
        for p in (tmp_path / "logs").rglob("*")
        if p.is_file() and p.suffix in (".json", ".jsonl", ".log", ".md")
    )
    assert "secret123" not in logs


async def test_environment_variable_url_failures_never_show_the_url(
    store, client, workdir, tmp_path
):
    (workdir / "in.csv").write_text("id\nA1\n", encoding="utf-8")
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        _env_var(router)
        router.post(ENV_URL).mock(side_effect=httpx.ConnectError("refused"))
        rep = await go(ENV_JOB, store, client, workdir, tmp_path)
    assert rep.status == "failed"
    assert "dataverse-env:new_SyncFlowURL" in rep.errors[0] and "secret123" not in rep.errors[0]
    assert all("secret123" not in (r["_error"] or "") for r in table(rep, "synced"))

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        _env_var(router, value=None, default=None)
        rep = await go(ENV_JOB, store, client, workdir, tmp_path)
    assert rep.status == "failed" and "has no value" in rep.errors[0]


class _Cursor:
    def __init__(self, db):
        self.db, self.description, self.fast_executemany = db, None, False

    def execute(self, sql, *params):
        self.db["log"].append(("execute", sql, params))
        if sql.startswith("SELECT"):
            self.description = [("Id",), ("Name",)]

    def executemany(self, sql, rows):
        self.db["log"].append(("executemany", sql, [list(r) for r in rows]))

    def fetchall(self):
        return [(1, "Contoso"), (2, "Fabrikam")]

    def close(self):
        pass


@pytest.fixture
def fake_odbc(monkeypatch):
    db: dict = {"log": [], "connects": []}

    class Conn:
        def cursor(self):
            return _Cursor(db)

        def commit(self):
            db["log"].append(("commit",))

        def rollback(self):
            db["log"].append(("rollback",))

        def close(self):
            pass

    def connect(cs, **kw):
        db["connects"].append((cs, kw))
        return Conn()

    monkeypatch.setattr(
        sqlserver, "_pyodbc", lambda: SimpleNamespace(connect=connect, Error=OSError)
    )

    async def token(profile):
        return "entra-token"

    monkeypatch.setattr(sqlserver, "entra_token", token)
    return db


SQL_JOB = """
job: sql
vars: {region: north}
sources:
  src:
    type: sqlserver
    connection: "Driver={ODBC Driver 18 for SQL Server};Server=tcp:contoso.sql;Database=crm"
    auth: entra
    query: SELECT Id, Name FROM dbo.Accounts WHERE Region = ?
    params: [":region"]
destinations:
  - type: sqlserver
    name: copied
    from: src
    connection: "Driver={ODBC Driver 18 for SQL Server};Server=tcp:contoso.sql;Database=dw"
    auth: entra
    table: stage.Accounts
    mode: upsert
    keys: [AccountId]
    batch_size: 1
    columns: {AccountId: Id, AccountName: Name}
"""


async def test_sqlserver_source_and_upsert(store, client, workdir, tmp_path, fake_odbc):
    rep = await go(SQL_JOB, store, client, workdir, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    # The dry run reads the source but never connects for the destination.
    assert len(fake_odbc["connects"]) == 1
    assert rep.destinations[0].counts == {"upsert": 2}
    assert fake_odbc["log"][0][2] == ("north",)
    assert 1256 in fake_odbc["connects"][0][1]["attrs_before"]

    fake_odbc["log"].clear()
    rep = await go(SQL_JOB, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    many = [x for x in fake_odbc["log"] if x[0] == "executemany"]
    assert len(many) == 2 and many[0][2] == [[1, "Contoso"]]
    assert many[0][1].startswith("MERGE INTO [stage].[Accounts]")
    assert fake_odbc["log"][-1] == ("commit",)
    assert rep.destinations[0].written == 2
    assert table(rep, "copied")[0] == {"Id": 1, "Name": "Contoso"}


async def test_sqlserver_upsert_key_must_be_written(store, client, workdir, tmp_path, fake_odbc):
    job = SQL_JOB.replace("keys: [AccountId]", "keys: [Code]")
    rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "failed" and "key column(s) not written: Code" in rep.errors[0]
