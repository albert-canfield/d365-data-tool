from __future__ import annotations

import json

import respx
from conftest import open_mcp
from engine.fixtures import mock_contact_metadata
from mcp.client import Client
from mcp_types import Implementation
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.config import (
    AuthMode,
    McpGroups,
    McpSettings,
    Profile,
    load_mcp_settings,
    load_profiles,
    save_mcp_settings,
    save_profiles,
)
from d365tool.mcp.access import REDACTED, redact, rows_returned
from d365tool.store import open_mcp_store

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"


def audit():
    with open_mcp_store() as s:
        return s.list_mcp_audit()


async def call(server, name, args=None, **kw):
    async with Client(server, **kw) as c:
        return await c.call_tool(name, args or {})


def test_everything_off_by_default(home):
    s = load_mcp_settings()
    assert s == McpSettings() and not s.active and s.environments == {}
    assert s.env("dev").enabled is False
    g = s.env("dev").groups
    assert (g.read, g.control, g.writes) == (False, False, False)


async def test_inactive_hides_and_refuses_every_tool(server):
    open_mcp(active=False, dev=McpGroups(read=True, control=True))
    async with Client(server) as c:
        assert (await c.list_tools()).tools == []
        for tool in ("list_profiles", "query_sql", "pause_run"):
            res = await c.call_tool(tool, {"sql": "SELECT 1", "run_id": 1})
            assert res.is_error and "inactive" in res.content[0].text
    rows = audit()
    assert {r["outcome"] for r in rows} == {"refused"} and len(rows) == 3


def test_cli_refuses_to_start_when_inactive(home, profiles):
    open_mcp(active=False)
    res = CliRunner().invoke(app, ["mcp"])
    assert res.exit_code != 0 and "MCP access is inactive" in res.output
    open_mcp(other=McpGroups(read=True))
    res = CliRunner().invoke(app, ["mcp", "--profile", "dev"])
    assert res.exit_code != 0 and "not open to MCP clients" in res.output


@respx.mock
async def test_environment_switch_checked_per_call(server):
    mock_contact_metadata(respx, BASE)
    profs = load_profiles()
    profs["prod"] = profs["dev"].model_copy()
    save_profiles(profs)
    res = await call(server, "describe_entity", {"entity": "contact", "profile": "prod"})
    assert res.is_error and "'prod' is not open" in res.content[0].text
    assert audit()[0]["profile"] == "prod" and audit()[0]["outcome"] == "refused"

    async with Client(server) as c:
        ok = await c.call_tool("describe_entity", {"entity": "contact", "profile": "dev"})
        assert not ok.is_error
        # Switched off while the server runs: the next call is refused at once.
        open_mcp(prod=McpGroups(read=True))
        res = await c.call_tool("describe_entity", {"entity": "contact", "profile": "dev"})
        assert res.is_error and "'dev' is not open" in res.content[0].text


async def test_group_switch_checked_per_call(server):
    open_mcp(dev=McpGroups(read=True))
    async with Client(server) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert "pause_run" not in names and "query_sql" in names
        res = await c.call_tool("pause_run", {"run_id": 1})
        assert res.is_error and "Run control tools are off" in res.content[0].text
        open_mcp(dev=McpGroups(read=True, control=True))
        res = await c.call_tool("pause_run", {"run_id": 1})
        assert res.is_error and "No run 1" in res.content[0].text


async def test_writes_group_needs_writes_allowed(server):
    open_mcp(dev=McpGroups(read=True, writes=True))
    res = await call(server, "plan_write", {"entity": "contact", "action": "create", "rows": []})
    assert res.is_error and "read-only" in res.content[0].text
    assert audit()[0]["outcome"] == "refused"


async def test_list_profiles_only_open_environments(server):
    profs = load_profiles()
    profs["prod"] = profs["dev"].model_copy()
    profs["uat"] = Profile(url="https://uat.crm.dynamics.com", auth=AuthMode.AZCLI)
    save_profiles(profs)
    open_mcp(dev=McpGroups(read=True), uat=McpGroups())
    async with Client(server) as c:
        res = await c.call_tool("list_profiles", {})
    names = [p["name"] for p in res.structured_content["result"]]
    assert sorted(names) == ["dev", "uat"]


async def test_default_environment_is_the_only_open_one(server, ctx):
    profs = load_profiles()
    profs["prod"] = profs["dev"].model_copy()
    save_profiles(profs)
    ctx.default_profile = None
    res = await call(server, "list_runs", {})
    assert not res.is_error and json.loads(res.content[0].text)["profile"] == "dev"


@respx.mock
async def test_client_name_and_redaction_in_log(server):
    mock_contact_metadata(respx, BASE)
    info = Implementation(name="contoso-client", version="1.2")
    sql = "SELECT fullname FROM contact WHERE lastname = 'keychain:d365tool/x'"
    await call(server, "explain_sql", {"sql": sql}, client_info=info)
    row = audit()[0]
    assert row["client"] == "contoso-client 1.2"
    assert "keychain:" not in row["args_json"] and REDACTED in row["args_json"]


def test_redact_and_rows_returned():
    out = redact(
        {
            "client_secret": "abc",
            "headers": {"Authorization": "Bearer xyz"},
            "conn": "Server=x;Password=hunter2;",
            "rows": [{"a": i} for i in range(8)],
            "note": "x" * 5000,
        }
    )
    assert out["client_secret"] == REDACTED and out["headers"]["Authorization"] == REDACTED
    assert "hunter2" not in out["conn"]
    assert len(out["rows"]) == 6 and out["rows"][-1] == "... 3 more"
    assert len(out["note"]) < 4100
    assert rows_returned({"rows": [1, 2], "x": 1}) == 2
    assert rows_returned({"row_count": 9, "rows": [1]}) == 9
    assert rows_returned([1, 2, 3]) == 3 and rows_returned({"a": 1}) is None


def test_settings_round_trip(home):
    s = McpSettings(active=True, require_approval=True, plan_ttl_minutes=5)
    s.environments["dev"] = s.env("dev").model_copy(
        update={"enabled": True, "groups": McpGroups(read=True)}
    )
    save_mcp_settings(s)
    assert load_mcp_settings() == s
