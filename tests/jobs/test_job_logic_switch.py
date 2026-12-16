"""Job destinations that switch workflows / auditing off while writing, and value options."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
import respx
from jobfixtures import BASE, metadata

from d365tool.config import Profile
from d365tool.jobs import load_job
from d365tool.jobs.runner import JobRefused, RunOptions, run_job
from d365tool.write import logic

W1 = "77777777-0000-0000-0000-000000000001"
S9 = "59595959-0000-0000-0000-000000000009"
JOB = """
job: switches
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
    x_cbid: {column: cbid, changed_from: cbid_changed}
  options:
    disable_workflows: true
    strip_invalid_chars: true
    truncate_text: true
"""
CSV = "name,cbid,cbid_changed\nn1\x01,c1,true\nn2,c2,false\n" + "n3" * 60 + ",c3,1\n"


def created(request: httpx.Request) -> httpx.Response:
    targets = json.loads(request.content)["Targets"]
    return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})


async def run(tmp_path, client, store, *, writes=True, **kw):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    (work / "lines.csv").write_text(CSV, encoding="utf-8")
    return await run_job(
        load_job(JOB),
        profile_name="dev",
        profile=Profile(url="https://org.crm.dynamics.com", allow_writes=writes),
        store=store,
        client=client,
        options=RunOptions(base_dir=work, log_root=tmp_path / "logs", **kw),
        metadata=metadata(),
    )


def mock_workflows():
    find = respx.get(BASE + "workflows").mock(
        return_value=httpx.Response(200, json={"value": [{"workflowid": W1, "name": "Notify"}]})
    )
    switch = respx.patch(f"{BASE}workflows({W1})").mock(httpx.Response(204))
    return find, switch


@respx.mock
async def test_dry_run_reports_and_changes_nothing(tmp_path, client, store):
    _, switch = mock_workflows()
    create = respx.post(BASE + "x_lines/Microsoft.Dynamics.CRM.CreateMultiple").mock(
        side_effect=created
    )
    rep = await run(tmp_path, client, store, dry_run=True)
    assert rep.status == "planned", rep.errors
    d = rep.destinations[0]
    assert d.logic_off == ["workflow 'Notify'"]
    assert "would switch off while writing: 1 workflow (Notify)" in d.warnings
    assert d.value_stats == {"stripped": 1, "truncated": 1, "unflagged": 1}
    assert any("1 text value(s) were cut" in w for w in d.warnings)
    assert switch.call_count == 0 and create.call_count == 0


@respx.mock
async def test_workflows_are_off_while_writing_and_values_are_cleaned(tmp_path, client, store):
    find, switch = mock_workflows()
    order: list[str] = []
    switch.side_effect = lambda r: (
        order.append(f"wf:{json.loads(r.content)['statecode']}") or httpx.Response(204)
    )

    def write(request: httpx.Request) -> httpx.Response:
        order.append("write")
        return created(request)

    create = respx.post(BASE + "x_lines/Microsoft.Dynamics.CRM.CreateMultiple").mock(
        side_effect=write
    )
    rep = await run(tmp_path, client, store)
    assert rep.status == "ok", rep.errors
    assert order == ["wf:0", "write", "wf:1"]
    assert "triggeroncreate eq true" in find.calls[0].request.url.params["$filter"]
    targets = json.loads(create.calls[0].request.content)["Targets"]
    assert targets[0]["x_name"] == "n1" and targets[0]["x_cbid"] == "c1"
    assert "x_cbid" not in targets[1]
    assert targets[2]["x_name"] == ("n3" * 60)[:100]
    assert rep.destinations[0].logic_off == ["workflow 'Notify'"]
    assert store.open_logic_toggles() == []


@respx.mock
async def test_read_only_profile_refuses_before_switching(tmp_path, client, store):
    _, switch = mock_workflows()
    create = respx.post(BASE + "x_lines/Microsoft.Dynamics.CRM.CreateMultiple").mock(
        side_effect=created
    )
    with pytest.raises(JobRefused, match="read-only"):
        await run(tmp_path, client, store, writes=False)
    assert switch.call_count == 0 and create.call_count == 0


@respx.mock
async def test_next_run_restores_what_a_crashed_run_left_off(tmp_path, client, store, monkeypatch):
    mock_workflows()
    left = respx.patch(f"{BASE}sdkmessageprocessingsteps({S9})").mock(httpx.Response(204))
    respx.post(BASE + "x_lines/Microsoft.Dynamics.CRM.CreateMultiple").mock(side_effect=created)
    monkeypatch.setattr(logic, "pid_alive", lambda pid: False)
    store.add_logic_toggle(
        owner="job switches, run 1, made",
        run_id=1,
        kind="plugin_step",
        entity="x_line",
        object_id=S9,
        name="Old step",
        host=logic._HOST,
        pid=99999,
    )
    rep = await run(tmp_path, client, store)
    assert rep.status == "ok", rep.errors
    assert [json.loads(c.request.content)["statecode"] for c in left.calls] == [0]
    assert store.open_logic_toggles() == []
