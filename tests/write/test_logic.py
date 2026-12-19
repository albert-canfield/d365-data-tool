"""Switching plug-in steps, workflows and auditing off for a load and back on."""

from __future__ import annotations

import json
import os

import httpx
import pytest
import respx
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.client import DataverseClient
from d365tool.store import open_store
from d365tool.write import logic
from d365tool.write.logic import LogicSwitchError, Toggle, find_toggles, restore_open, switched_off

from .conftest import BASE, FakeTokens

S1 = "51515151-0000-0000-0000-000000000001"
S2 = "51515151-0000-0000-0000-000000000002"
W1 = "77777777-0000-0000-0000-000000000001"
M1 = "88888888-0000-0000-0000-000000000001"


def step(i: str) -> Toggle:
    return Toggle(kind="plugin_step", entity="account", object_id=i, name=f"step {i[-1]}")


def states(route) -> list[int]:
    return [json.loads(c.request.content)["statecode"] for c in route.calls]


@respx.mock
async def test_find_toggles_queries(client):
    steps = respx.get(BASE + "sdkmessageprocessingsteps").mock(
        return_value=httpx.Response(
            200, json={"value": [{"sdkmessageprocessingstepid": S1, "name": "Set region"}]}
        )
    )
    flows = respx.get(BASE + "workflows").mock(
        return_value=httpx.Response(200, json={"value": [{"workflowid": W1, "name": "Welcome"}]})
    )
    respx.get(BASE + "EntityDefinitions(LogicalName='account')").mock(
        return_value=httpx.Response(
            200, json={"MetadataId": M1, "IsAuditEnabled": {"Value": True, "CanBeChanged": True}}
        )
    )
    found, warns = await find_toggles(
        client, "account", "upsert", plugins=True, workflows=True, auditing=True
    )
    assert [t.label for t in found] == [
        "plug-in step 'Set region'",
        "workflow 'Welcome'",
        "auditing on account",
    ]
    assert warns == []
    f = steps.calls[0].request.url.params["$filter"]
    assert "customizationlevel eq 1" in f and "primaryobjecttypecode eq 'account'" in f
    # never the main operation (30): the platform refuses to switch those steps off
    assert "(stage eq 10 or stage eq 20 or stage eq 40)" in f and "stage eq 30" not in f
    assert "sdkmessageid/name eq 'UpsertMultiple'" in f
    wf = flows.calls[0].request.url.params["$filter"]
    assert "category eq 0" in wf and "statecode eq 1" in wf and "triggeroncreate" in wf
    assert logic.describe(found) == "1 plug-in step (Set region), 1 workflow (Welcome), " + (
        "auditing on account"
    )


@respx.mock
async def test_audit_that_cannot_change_is_a_warning(client):
    respx.get(BASE + "EntityDefinitions(LogicalName='account')").mock(
        return_value=httpx.Response(
            200, json={"MetadataId": M1, "IsAuditEnabled": {"Value": True, "CanBeChanged": False}}
        )
    )
    found, warns = await find_toggles(client, "account", "create", auditing=True)
    assert found == [] and "can't be changed" in warns[0]


@respx.mock
async def test_switched_off_restores_after_an_error(client, store):
    r1 = respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})").mock(httpx.Response(204))
    r2 = respx.patch(f"{BASE}workflows({W1})").mock(httpx.Response(204))
    wf = Toggle(kind="workflow", entity="account", object_id=W1, name="Welcome")
    with pytest.raises(RuntimeError):
        async with switched_off(client, store, [step(S1), wf], owner="test") as sw:
            assert [t.object_id for t in sw.off] == [S1, W1]
            assert len(store.open_logic_toggles()) == 2
            raise RuntimeError("write failed")
    assert states(r1) == [1, 0]
    assert states(r2) == [0, 1]
    assert json.loads(r2.calls[1].request.content) == {"statecode": 1, "statuscode": 2}
    assert store.open_logic_toggles() == []


@respx.mock
async def test_refused_switch_off_stops_and_restores_the_rest(client, store):
    r1 = respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})").mock(httpx.Response(204))
    respx.patch(f"{BASE}sdkmessageprocessingsteps({S2})").mock(
        httpx.Response(403, json={"error": {"code": "0x80040220", "message": "No privilege"}})
    )
    ran = False
    with pytest.raises(LogicSwitchError, match="No privilege"):
        async with switched_off(client, store, [step(S1), step(S2)], owner="test"):
            ran = True
    assert not ran
    assert states(r1) == [1, 0]
    assert store.open_logic_toggles() == []


@respx.mock
async def test_failed_restore_stays_recorded_until_restored(client, store):
    route = respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})")
    route.side_effect = [
        httpx.Response(204),
        httpx.Response(400, json={"error": {"code": "x", "message": "Locked"}}),
        httpx.Response(204),
    ]
    async with switched_off(client, store, [step(S1)], owner="job a, run 3") as sw:
        pass
    assert sw.restore_failed == ["plug-in step 'step 1': Locked"]
    [row] = store.open_logic_toggles()
    assert row["error"] == "Locked" and row["owner"] == "job a, run 3"
    res = await restore_open(client, store)
    assert res.restored == ["plug-in step 'step 1'"] and res.failed == []
    assert states(route) == [1, 0, 0]
    assert store.open_logic_toggles() == []


def _left(store, host: str, pid: int) -> None:
    store.add_logic_toggle(
        owner="job a, run 1",
        run_id=1,
        kind="plugin_step",
        entity="account",
        object_id=S1,
        name="Set region",
        host=host,
        pid=pid,
    )


@respx.mock
async def test_restore_open_skips_loads_that_may_be_running(client, store, monkeypatch):
    route = respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})").mock(httpx.Response(204))
    _left(store, "elsewhere.example.invalid", 123)
    monkeypatch.setattr(logic, "pid_alive", lambda pid: True)
    _left(store, logic._HOST, os.getpid() + 1)
    res = await restore_open(client, store)
    assert res.restored == [] and len(res.held) == 2 and route.call_count == 0
    res = await restore_open(client, store, force=True)
    assert len(res.restored) == 2 and store.open_logic_toggles() == []


@respx.mock
async def test_restore_open_after_a_crash(client, store, monkeypatch):
    route = respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})").mock(httpx.Response(204))
    monkeypatch.setattr(logic, "pid_alive", lambda pid: False)
    _left(store, logic._HOST, 99999)
    dry = await restore_open(client, store, dry_run=True)
    assert dry.restored == ["plug-in step 'Set region'"] and route.call_count == 0
    res = await restore_open(client, store)
    assert res.restored == ["plug-in step 'Set region'"]
    assert states(route) == [0]


@respx.mock
async def test_auditing_is_switched_with_the_entity_definition(client, store):
    meta = {
        "@odata.context": "x",
        "MetadataId": M1,
        "LogicalName": "account",
        "IsAuditEnabled": {"Value": True, "CanBeChanged": True},
        "DisplayName": {"LocalizedLabels": [{"Label": "Account", "LanguageCode": 1033}]},
    }
    respx.get(f"{BASE}EntityDefinitions({M1})").mock(return_value=httpx.Response(200, json=meta))
    put = respx.put(f"{BASE}EntityDefinitions({M1})").mock(httpx.Response(204))
    pub = respx.post(BASE + "PublishXml").mock(httpx.Response(204))
    audit = Toggle(kind="auditing", entity="account", object_id=M1, name="account")
    async with switched_off(client, store, [audit], owner="test"):
        pass
    bodies = [json.loads(c.request.content) for c in put.calls]
    assert [b["IsAuditEnabled"]["Value"] for b in bodies] == [False, True]
    assert "@odata.context" not in bodies[0] and bodies[0]["LogicalName"] == "account"
    assert put.calls[0].request.headers["MSCRM.MergeLabels"] == "true"
    assert "<entity>account</entity>" in json.loads(pub.calls[0].request.content)["ParameterXml"]


cli = CliRunner()


def _profile(allow_writes: bool) -> None:
    args = ["profile", "add", "dev", "--url", "https://org.crm.dynamics.com"]
    r = cli.invoke(app, args + (["--allow-writes"] if allow_writes else []))
    assert r.exit_code == 0, r.output


@pytest.fixture
def fake_cli_client(monkeypatch):
    monkeypatch.setattr(
        "d365tool.cli._common.make_client",
        lambda p: DataverseClient(p, token_provider=FakeTokens(), http2=False),
    )
    monkeypatch.setattr(logic, "pid_alive", lambda pid: False)


def test_cli_restore_logic(fake_cli_client):
    _profile(allow_writes=True)
    r = cli.invoke(app, ["runs", "restore-logic"])
    assert r.exit_code == 0 and "Nothing is left switched off" in r.output
    with open_store("dev") as s:
        _left(s, logic._HOST, 99999)
    r = cli.invoke(app, ["runs"])
    assert "left switched off by a load" in r.output
    r = cli.invoke(app, ["runs", "restore-logic", "--dry-run"])
    assert r.exit_code == 0 and "Would switch back on: plug-in step 'Set region'" in r.output
    with respx.mock:
        route = respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})").mock(httpx.Response(204))
        r = cli.invoke(app, ["runs", "restore-logic"])
    assert r.exit_code == 0, r.output
    assert "Switched back on: plug-in step 'Set region'" in r.output and route.call_count == 1
    with open_store("dev") as s:
        assert s.open_logic_toggles() == []


def test_cli_restore_logic_needs_writes(fake_cli_client):
    _profile(allow_writes=False)
    with open_store("dev") as s:
        _left(s, logic._HOST, 99999)
    r = cli.invoke(app, ["runs", "restore-logic"])
    assert r.exit_code == 1 and "read-only" in r.output


@respx.mock
async def test_find_toggles_leaves_out_real_time_workflow_steps(client):
    steps = respx.get(BASE + "sdkmessageprocessingsteps").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "sdkmessageprocessingstepid": S1,
                        "name": "Set region",
                        "plugintypeid": {"typename": "Contoso.Plugins.SetRegion"},
                    },
                    {
                        "sdkmessageprocessingstepid": S2,
                        "name": "ObjectModel Implementation",
                        "plugintypeid": {"typename": logic.SYNC_WORKFLOW_PLUGIN},
                    },
                    {"sdkmessageprocessingstepid": W1, "name": "Webhook", "plugintypeid": None},
                ]
            },
        )
    )
    found, _ = await find_toggles(client, "account", "update", plugins=True)
    assert [t.object_id for t in found] == [S1, W1]
    params = steps.calls[0].request.url.params
    assert params["$expand"] == "plugintypeid($select=typename)"
    assert "_plugintypeid_value" in params["$select"]


@respx.mock
async def test_switching_never_creates_a_missing_step(client, store):
    route = respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})").mock(httpx.Response(204))
    async with switched_off(client, store, [step(S1)], owner="test"):
        pass
    assert [c.request.headers.get("If-Match") for c in route.calls] == ["*", "*"]


@respx.mock
async def test_restore_of_a_step_that_is_gone_closes_it_with_a_note(client, store):
    route = respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})")
    route.side_effect = [
        httpx.Response(204),
        httpx.Response(404, json={"error": {"code": "0x80040217", "message": "Does Not Exist"}}),
    ]
    async with switched_off(client, store, [step(S1)], owner="test") as sw:
        pass
    assert sw.gone == ["plug-in step 'step 1'"] and sw.restore_failed == []
    assert store.open_logic_toggles() == []
    row = store.conn.execute("SELECT restored_at, error FROM logic_toggles").fetchone()
    assert row["restored_at"] and row["error"] == logic.GONE_NOTE


@respx.mock
async def test_restore_open_closes_a_step_that_is_gone(client, store, monkeypatch):
    respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})").mock(
        httpx.Response(404, json={"error": {"code": "0x80040217", "message": "Does Not Exist"}})
    )
    monkeypatch.setattr(logic, "pid_alive", lambda pid: False)
    _left(store, logic._HOST, 99999)
    res = await restore_open(client, store)
    assert res.restored == [f"plug-in step 'Set region' ({logic.GONE_NOTE})"] and not res.failed
    assert store.open_logic_toggles() == []
