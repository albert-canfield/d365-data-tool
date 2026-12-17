from __future__ import annotations

import sqlite3

import httpx
import pytest
import respx
from odatafixtures import (
    BC_METADATA,
    BC_ROOT,
    COMPANY,
    COMPANY_ID,
    CUST1,
    CUST2,
    FakeTokens,
    bc_client,
    bc_profile,
    fo_profile,
    json_body,
)

from d365tool.client import DataverseClient
from d365tool.config import ConfigError, Profile
from d365tool.jobs import load_job
from d365tool.jobs.runner import JobRefused, RunOptions, run_job
from d365tool.metadata.models import InMemoryMetadata
from d365tool.query_runner import make_client
from d365tool.store import Store

DV = Profile(url="https://org.crm.dynamics.com")

JOB = """
job: bc_rename
sources:
  custs: {type: bc, profile: fin, entity: customers, select: [id, number, displayName]}
steps:
  - name: renamed
    sql: SELECT id, upper(displayName) AS displayName, _etag FROM custs
destinations:
  - type: bc
    name: out
    profile: fin
    entity: customers
    from: renamed
    action: update
    etag_column: _etag
"""


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store.sqlite")
    yield s
    s.close()


async def go(job: str, store, tmp_path, prof: Profile, **kw):
    client = DataverseClient(DV, token_provider=FakeTokens(), http2=False)
    try:
        return await run_job(
            load_job(job),
            profile_name="dv",
            profile=DV,
            store=store,
            client=client,
            options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", **kw),
            metadata=InMemoryMetadata([]),
            odata_connect=lambda name: (prof, bc_client(prof), store),
        )
    finally:
        await client.aclose()


@pytest.fixture
def bc():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as r:
        r.get(BC_ROOT + "$metadata").respond(200, text=BC_METADATA)
        r.get(BC_ROOT + "companies").respond(
            200, json={"value": [{"id": COMPANY_ID, "name": "CONTOSO"}]}
        )
        r.get(url__startswith=BC_ROOT + COMPANY + "customers").respond(
            200,
            json={
                "value": [
                    {"id": CUST1, "number": "C1", "displayName": "Contoso",
                     "@odata.etag": 'W/"e1"'},
                    {"id": CUST2, "number": "C2", "displayName": "Fabrikam",
                     "@odata.etag": 'W/"e2"'},
                ]
            },
        )  # fmt: skip
        r.sent = []

        def batch(request):
            body = json_body(request)
            r.sent.extend(body["requests"])
            return httpx.Response(
                200,
                json={"responses": [{"id": x["id"], "status": 200, "body": x["body"]}
                                    for x in body["requests"]]},
            )  # fmt: skip

        r.post(BC_ROOT + "$batch").mock(side_effect=batch)
        yield r


async def test_read_then_update_with_etags(bc, store, tmp_path):
    rep = await go(JOB, store, tmp_path, bc_profile(allow_writes=True))
    assert rep.status == "ok", rep.errors
    assert [(x["method"], x["url"], x["headers"]["If-Match"]) for x in bc.sent] == [
        ("PATCH", f"{COMPANY}customers({CUST1})", 'W/"e1"'),
        ("PATCH", f"{COMPANY}customers({CUST2})", 'W/"e2"'),
    ]
    assert bc.sent[0]["body"] == {"displayName": "CONTOSO"}
    con = sqlite3.connect(rep.database)
    assert con.execute('SELECT _result, _key FROM "out"').fetchall() == [
        ("updated", CUST1),
        ("updated", CUST2),
    ]
    con.close()
    assert rep.destinations[0].counts == {"update": 2}


async def test_dry_run_sends_nothing(bc, store, tmp_path):
    rep = await go(JOB, store, tmp_path, bc_profile(), dry_run=True)
    assert rep.status == "planned" and not bc.sent
    assert rep.destinations[0].counts == {"update": 2}


async def test_a_read_only_profile_runs_dry(bc, store, tmp_path):
    rep = await go(JOB, store, tmp_path, bc_profile())
    assert rep.dry_run and rep.dry_reason == "read_only" and rep.read_only
    assert rep.status == "planned", rep.errors
    assert not [c for c in bc.calls if c.request.method != "GET"]


async def test_wrong_kind_profile(bc, store, tmp_path):
    with pytest.raises(JobRefused, match="Finance & Operations profile"):
        await go(JOB, store, tmp_path, fo_profile(allow_writes=True), dry_run=True)


def test_dataverse_only_features_refuse_cleanly():
    with pytest.raises(ConfigError, match="Business Central profile"):
        make_client(bc_profile())


def test_job_models_parse_and_reject():
    with pytest.raises(ValueError, match="exactly one of entity, service or sql"):
        load_job("job: x\nsources:\n  a: {type: bc}\n")
    with pytest.raises(ValueError, match="go with entity"):
        load_job("job: x\nsources:\n  a: {type: fo, sql: SELECT 1 FROM A, top: 3}\n")
    job = load_job(
        "job: x\nsources:\n  a: {type: csv, path: a.csv}\n"
        "destinations:\n  - {type: bc, entity: items, from: a, action: upsert, keys: [number],"
        " name: w, errors: {mode: redirect}}\n"
    )
    assert "w_errors" in job.tables()
