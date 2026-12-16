"""Job destinations using text lookups, option policies, state, ignore mode and actions."""

from __future__ import annotations

import json
import sqlite3
import uuid

import httpx
import pytest
import respx
from jobfixtures import BASE, P1, entities, metadata
from pydantic import ValidationError
from write.batchfake import BatchFake

from d365tool.config import Profile
from d365tool.jobs import load_job
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.jobs.validate import validate_job

JOB = """
job: features
profile: dev
sources:
  lines:
    type: csv
    path: ./lines.csv
destinations:
- name: made
  entity: x_line
  from: lines
  action: create
  columns:
    x_name: name
    x_product:
      lookup: {entity: product, by: name, value: prod, on_missing: skip_row}
    statecode:
      optionset: {from_label: state, on_unknown: "null"}
    x_quantity: qty
  errors: {mode: ignore}
"""
CSV = "name,prod,state,qty\nn1,milk,Inactive,1\nn2,Nope,Active,2\nn3,Milk,Weird,x\n"


def products(request: httpx.Request) -> httpx.Response:
    f = request.url.params["$filter"]
    out = [{"productid": P1, "name": "Milk"}] if "'milk'" in f.lower() else []
    return httpx.Response(200, json={"value": out})


def created(request: httpx.Request) -> httpx.Response:
    targets = json.loads(request.content)["Targets"]
    return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})


async def run(tmp_path, client, store, text=JOB, **kw):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    (work / "lines.csv").write_text(CSV)
    return await run_job(
        load_job(text),
        profile_name="dev",
        profile=Profile(url="https://org.crm.dynamics.com", allow_writes=True),
        store=store,
        client=client,
        options=RunOptions(base_dir=work, log_root=tmp_path / "logs", **kw),
        metadata=metadata(),
    )


def table(rep, name):
    con = sqlite3.connect(rep.database)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
    finally:
        con.close()


@respx.mock
async def test_lookup_option_policy_state_and_ignore_mode(tmp_path, client, store):
    lookups = respx.get(BASE + "products").mock(side_effect=products)
    create = respx.post(BASE + "x_lines/Microsoft.Dynamics.CRM.CreateMultiple").mock(
        side_effect=created
    )
    batch = BatchFake()
    respx.post(BASE + "$batch").mock(side_effect=batch)

    dry = await run(tmp_path, client, store, dry_run=True)
    assert dry.status == "planned", dry.errors
    d = dry.destinations[0]
    assert d.counts == {"create": 1} and d.skipped == 1 and d.invalid == 1
    assert create.call_count == 0

    rep = await run(tmp_path, client, store)
    assert rep.status == "ok", rep.errors
    assert lookups.call_count == 2  # one batched query per run
    [target] = json.loads(create.calls[0].request.content)["Targets"]
    assert target["x_product@odata.bind"] == f"/products({P1})"
    assert "statecode" not in target
    assert [p.body for p in batch.of("PATCH")] == [{"statecode": 1}]
    out = table(rep, "made")
    assert [r["_result"] for r in out] == ["created", "skipped", "failed"]
    d = rep.destinations[0]
    assert d.failed == 1 and any("ignored (errors: ignore)" in w for w in d.warnings)
    [err] = table(rep, "made_errors")
    assert err["name"] == "n3" and err["ErrorCode"] == "INVALID_VALUE"


async def test_validate_reports_bad_lookup_attribute(tmp_path):
    job = load_job(JOB.replace("by: name", "by: nam"))
    by = {e.logical_name: e for e in entities()}

    async def entity_of(name):
        return by.get(name.lower())

    work = tmp_path / "w"
    work.mkdir()
    (work / "lines.csv").write_text(CSV)
    findings = await validate_job(job, base_dir=work, entity_of=entity_of)
    assert any("lookup attribute 'nam' is not on product" in f.message for f in findings)


async def test_action_destination_needs_its_params():
    with pytest.raises(ValidationError, match="params.related"):
        load_job(JOB.replace("action: create", "action: associate\n  params: {relationship: r}"))
