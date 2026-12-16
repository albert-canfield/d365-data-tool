from __future__ import annotations

import json
import sqlite3

import pytest
import respx
from engine.fixtures import mock_contact_metadata
from mcp.client import Client

from d365tool.jobs.control import StoreRunControl
from d365tool.jobs.execution import RunEvent
from d365tool.store import open_mcp_store, open_store

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"

SIMPLE_JOB = """\
job: contoso-load
profile: dev
sources:
  input:
    type: csv
    path: data/load.csv
destinations:
- description: Load contacts
  entity: contact
  from: input
  action: create
  columns: {lastname: lastname}
"""


async def call(server, name, args=None):
    async with Client(server) as c:
        return await c.call_tool(name, args or {})


def payload(res):
    assert not res.is_error, res.content[0].text
    sc = res.structured_content
    if sc is not None:
        return sc.get("result", sc) if list(sc) == ["result"] else sc
    return json.loads(res.content[0].text)


def last_audit():
    with open_mcp_store() as s:
        return s.list_mcp_audit(1)[0]


@pytest.fixture
def jobs(ctx, tmp_path):
    d = tmp_path / "jobs"
    (d / "data").mkdir(parents=True)
    (d / "load.yaml").write_text(SIMPLE_JOB)
    (d / "data" / "load.csv").write_text("lastname\nLovelace\nHopper\n")
    (d / "flows").mkdir()
    (d / "flows" / "nightly.yaml").write_text("flow: contoso-nightly\ntasks: []\n")
    ctx.jobs_dir = d
    ctx.runs_dir = tmp_path / "runs"
    return d


@respx.mock
async def test_fetchxml_to_sql_and_back(server):
    mock_contact_metadata(respx, BASE)
    xml = '<fetch top="5"><entity name="contact"><attribute name="fullname"/></entity></fetch>'
    out = payload(await call(server, "fetchxml_to_sql", {"fetchxml": xml}))
    assert "FROM contact" in out["sql"] and "fullname" in out["sql"]
    back = payload(await call(server, "sql_to_fetchxml", {"sql": out["sql"]}))
    assert '<entity name="contact"' in back["fetchxml"] and back["backend"] == "fetchxml"
    assert not any(r.url.path.endswith("/contacts") for r, _ in respx.calls)
    assert last_audit()["tool"] == "sql_to_fetchxml"


async def test_sql_to_fetchxml_rejects_dml(server):
    res = await call(server, "sql_to_fetchxml", {"sql": "DELETE FROM contact"})
    assert res.is_error and "SELECT" in res.content[0].text


async def test_list_jobs_and_flows(server, jobs):
    out = payload(await call(server, "list_jobs"))
    assert [j["ref"] for j in out["jobs"]] == ["load.yaml"]
    assert out["jobs"][0]["name"] == "contoso-load" and out["jobs"][0]["profile"] == "dev"
    flows = payload(await call(server, "list_flows", {"filter": "night"}))
    assert [f["name"] for f in flows["flows"]] == ["contoso-nightly"]
    assert payload(await call(server, "list_jobs", {"filter": "zzz"}))["jobs"] == []
    assert last_audit()["rows_returned"] == 0


async def test_list_runs_and_events(server):
    with open_store("dev") as store:
        ctl = StoreRunControl.start(store, "job", "contoso-load", heartbeat=False)
        for i in range(3):
            ctl.emit(RunEvent(run_id=ctl.run_id, kind="node_progress", node="input", rows=i))
        ctl.flush()
        store.finish_run(store.start_run("load", "contact"), "ok", rows_written=2)
        try:
            runs = payload(await call(server, "list_runs"))["runs"]
            assert [r["kind"] for r in runs] == ["load", "job"]
            only = payload(await call(server, "list_runs", {"kind": "job"}))["runs"]
            assert [r["run_id"] for r in only] == [ctl.run_id]
            ev = payload(await call(server, "run_events", {"run_id": ctl.run_id}))
            assert [e["rows"] for e in ev["events"]] == [0, 1, 2] and ev["state"] == "running"
            more = payload(
                await call(server, "run_events", {"run_id": ctl.run_id, "since": ev["last_id"]})
            )
            assert more["events"] == [] and more["last_id"] == ev["last_id"]
            assert last_audit()["rows_returned"] == 0
        finally:
            ctl.close()


async def test_pause_resume_stop(server):
    with open_store("dev") as store:
        ctl = StoreRunControl.start(store, "job", "contoso-load", heartbeat=False)
        try:
            out = payload(await call(server, "pause_run", {"run_id": ctl.run_id}))
            assert out["state"] == "pausing" and out["changed"]
            out = payload(await call(server, "resume_run", {"run_id": ctl.run_id}))
            assert out["state"] == "running"
            out = payload(await call(server, "stop_run", {"run_id": ctl.run_id}))
            assert out["state"] == "stopping"
            res = await call(server, "stop_run", {"run_id": 999})
            assert res.is_error and "No run 999" in res.content[0].text
        finally:
            ctl.close()


def staging_run(tmp_path, n=30):
    folder = tmp_path / "run1"
    folder.mkdir()
    db = folder / "job.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE input (lastname TEXT, n INTEGER, blob BLOB)")
    con.executemany(
        "INSERT INTO input VALUES (?,?,?)", [(f"L{i}", i, b"\x00\x01") for i in range(n)]
    )
    con.commit()
    con.close()
    with open_store("dev") as store:
        rid = store.start_run("job", "contoso-load")
        store.finish_run(rid, "ok", detail=json.dumps({"database": str(db)}))
    return rid


async def test_data_viewer_rows(server, tmp_path, monkeypatch):
    rid = staging_run(tmp_path, 700)
    out = payload(await call(server, "data_viewer_rows", {"run_id": rid}))
    assert out["tables"] == ["input"]
    out = payload(
        await call(
            server, "data_viewer_rows", {"run_id": rid, "table": "INPUT", "offset": 5, "limit": 2}
        )
    )
    assert [r["lastname"] for r in out["rows"]] == ["L5", "L6"] and out["total"] == 700
    assert out["rows"][0]["blob"] == "<2 bytes>" and out["more"]
    capped = payload(
        await call(server, "data_viewer_rows", {"run_id": rid, "table": "input", "limit": 5000})
    )
    assert len(capped["rows"]) == 500
    bad = await call(server, "data_viewer_rows", {"run_id": rid, "table": 'input"; DROP TABLE x'})
    assert bad.is_error and "No table" in bad.content[0].text


async def test_data_viewer_columns_and_max_rows(server, tmp_path):
    rid = staging_run(tmp_path, 50)
    out = payload(
        await call(
            server,
            "data_viewer_rows",
            {"run_id": rid, "table": "input", "columns": ["LASTNAME"], "max_rows": 3},
        )
    )
    assert out["columns"] == ["lastname"] and len(out["rows"]) == 3
    assert set(out["rows"][0]) == {"lastname"} and out["total"] == 50 and out["more"]
    bad = await call(
        server, "data_viewer_rows", {"run_id": rid, "table": "input", "columns": ["nope"]}
    )
    assert bad.is_error and "No column nope" in bad.content[0].text


async def test_data_viewer_refuses_other_files(server, tmp_path):
    other = tmp_path / "secrets.sqlite"
    sqlite3.connect(other).close()
    with open_store("dev") as store:
        rid = store.start_run("job", "x")
        store.finish_run(rid, "ok", detail=json.dumps({"database": str(other)}))
    res = await call(server, "data_viewer_rows", {"run_id": rid, "table": "x"})
    assert res.is_error and "no staging data" in res.content[0].text


@respx.mock
async def test_dry_run_job(server, jobs):
    mock_contact_metadata(respx, BASE)
    out = payload(await call(server, "dry_run_job", {"job": "load.yaml"}))
    assert out["status"] == "planned", out
    d = out["destinations"][0]
    assert d["counts"] == {"create": 2} and d["target"] == "contact"
    # Summary first: counts, reconciliation and top errors; no full report.
    assert "report" not in out and "sources" not in out and "detail" in out
    assert d["reconciled"] is True and out["reconciled"] is True and out["top_errors"] == []
    assert out["error_count"] == 0 and "warnings" not in d
    full = payload(await call(server, "dry_run_job", {"job": "load.yaml", "detail": True}))
    assert full["report"] and "contoso-load" in full["report"] and "sources" in full
    assert "warnings" in full["destinations"][0] and "detail" not in full
    assert not any(r.method == "POST" for r, _ in respx.calls)


@pytest.mark.parametrize("ref", ["../outside.yaml", "/etc/passwd.yaml", "missing.yaml"])
async def test_dry_run_job_stays_in_jobs_folder(server, jobs, ref):
    res = await call(server, "dry_run_job", {"job": ref})
    assert res.is_error
    assert last_audit()["outcome"] == "error"
