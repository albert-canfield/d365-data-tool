from __future__ import annotations

import json
import time
import uuid

import httpx
import pytest
import respx
from conftest import open_mcp
from engine.fixtures import mock_contact_metadata
from mcp.client import Client

from d365tool.config import (
    McpGroups,
    load_mcp_settings,
    load_profiles,
    save_mcp_settings,
    save_profiles,
)
from d365tool.mcp import writes
from d365tool.store import open_mcp_store

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
CREATE_URL = BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple"


def ok_create(request: httpx.Request) -> httpx.Response:
    targets = json.loads(request.content)["Targets"]
    return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})


@pytest.fixture
def writable(profiles, ctx, tmp_path):
    profs = load_profiles()
    profs["dev"] = profs["dev"].model_copy(update={"allow_writes": True})
    save_profiles(profs)
    open_mcp(dev=McpGroups(read=True, writes=True))
    ctx.runs_dir = tmp_path / "runs"


def settings(**kw):
    s = load_mcp_settings()
    save_mcp_settings(s.model_copy(update=kw))


async def call(c, name, args):
    res = await c.call_tool(name, args)
    if res.is_error:
        return res.content[0].text
    sc = res.structured_content
    return sc.get("result", sc) if sc is not None and list(sc) == ["result"] else sc


def audit():
    with open_mcp_store() as s:
        return s.list_mcp_audit(100)


PEOPLE = [{"lastname": "Lovelace"}, {"lastname": "Hopper"}]


@respx.mock
async def test_plan_then_execute(server, writable):
    mock_contact_metadata(respx, BASE)
    route = respx.post(CREATE_URL).mock(side_effect=ok_create)
    async with Client(server) as c:
        plan = await call(
            c, "plan_write", {"entity": "contact", "action": "create", "rows": PEOPLE}
        )
        assert plan["counts"]["create"] == 2 and plan["total"] == 2 and route.call_count == 0
        assert plan["samples"] and plan["requires_approval"] is False
        status = await call(c, "plan_status", {"plan_id": plan["plan_id"]})
        assert status["status"] == "planned"
        done = await call(c, "execute_plan", {"plan_id": plan["plan_id"]})
        assert done["status"] == "executed" and done["result"]["written"] == 2
        assert route.call_count == 1
        # Running it again doesn't write twice.
        again = await call(c, "execute_plan", {"plan_id": plan["plan_id"]})
        assert again["status"] == "executed" and route.call_count == 1
    tools = [r["tool"] for r in audit()]
    assert tools == ["execute_plan", "execute_plan", "plan_status", "plan_write"]
    planned = audit()[-1]
    assert json.loads(planned["args_json"])["rows"] == PEOPLE and planned["outcome"] == "ok"


@respx.mock
async def test_plan_from_source_and_delete_needs_where(server, writable):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").respond(json={"value": [{"lastname": "Turing"}]})
    async with Client(server) as c:
        plan = await call(
            c,
            "plan_write",
            {"entity": "contact", "action": "create", "source": "SELECT lastname FROM contact"},
        )
        assert plan["counts"]["create"] == 1 and plan["input"] == "source"
        err = await call(
            c,
            "plan_write",
            {"entity": "contact", "action": "delete", "source": "SELECT contactid FROM contact"},
        )
        assert "WHERE" in err
        err = await call(
            c,
            "plan_write",
            {"entity": "contact", "action": "delete", "source": "DELETE FROM contact"},
        )
        assert "SELECT" in err


async def test_plan_guards(server, writable):
    settings(plan_row_cap=3)
    async with Client(server) as c:
        many = [{"lastname": f"n{i}"} for i in range(4)]
        err = await call(c, "plan_write", {"entity": "contact", "action": "create", "rows": many})
        assert "cap per plan" in err
        err = await call(c, "plan_write", {"entity": "contact", "action": "merge", "rows": PEOPLE})
        assert "action must be one of" in err
        err = await call(
            c,
            "plan_write",
            {"entity": "contact", "action": "create", "rows": PEOPLE, "source": "SELECT 1"},
        )
        assert "either `rows` or `source`" in err
        err = await call(c, "execute_plan", {"plan_id": "nope"})
        assert "No plan 'nope' made through MCP" in err


@respx.mock
async def test_source_over_cap_refused(server, writable):
    mock_contact_metadata(respx, BASE)
    settings(plan_row_cap=2)
    respx.get(BASE + "contacts").respond(json={"value": [{"lastname": f"L{i}"} for i in range(3)]})
    async with Client(server) as c:
        err = await call(
            c,
            "plan_write",
            {"entity": "contact", "action": "create", "source": "SELECT lastname FROM contact"},
        )
    assert "more than 2 rows" in err


@respx.mock
async def test_plan_expires(server, writable):
    mock_contact_metadata(respx, BASE)
    route = respx.post(CREATE_URL).mock(side_effect=ok_create)
    async with Client(server) as c:
        plan = await call(
            c, "plan_write", {"entity": "contact", "action": "create", "rows": PEOPLE}
        )
        with open_mcp_store() as ms:
            ms.update_mcp_plan(plan["plan_id"], expires_at=time.time() - 1)
        err = await call(c, "execute_plan", {"plan_id": plan["plan_id"]})
        assert "expired" in err and route.call_count == 0
        status = await call(c, "plan_status", {"plan_id": plan["plan_id"]})
        assert status["status"] == "expired"


@respx.mock
async def test_writes_switched_off_before_execute(server, writable):
    mock_contact_metadata(respx, BASE)
    route = respx.post(CREATE_URL).mock(side_effect=ok_create)
    async with Client(server) as c:
        plan = await call(
            c, "plan_write", {"entity": "contact", "action": "create", "rows": PEOPLE}
        )
        open_mcp(dev=McpGroups(read=True))
        err = await call(c, "execute_plan", {"plan_id": plan["plan_id"]})
        assert "Writes tools are off" in err and route.call_count == 0
        open_mcp(dev=McpGroups(read=True, writes=True))
        profs = load_profiles()
        profs["dev"] = profs["dev"].model_copy(update={"allow_writes": False})
        save_profiles(profs)
        err = await call(c, "execute_plan", {"plan_id": plan["plan_id"]})
        assert "read-only" in err and route.call_count == 0


@respx.mock
async def test_approval_flow(server, writable, ctx):
    mock_contact_metadata(respx, BASE)
    route = respx.post(CREATE_URL).mock(side_effect=ok_create)
    settings(require_approval=True)
    async with Client(server) as c:
        plan = await call(
            c, "plan_write", {"entity": "contact", "action": "create", "rows": PEOPLE}
        )
        assert plan["requires_approval"] is True
        wait = await call(c, "execute_plan", {"plan_id": plan["plan_id"]})
        assert wait["status"] == "waiting_for_approval" and route.call_count == 0
        assert audit()[0]["outcome"] == "waiting"
        assert [p["plan_id"] for p in writes.pending_plans()] == [plan["plan_id"]]
        status = await call(c, "plan_status", {"plan_id": plan["plan_id"]})
        assert status["status"] == "pending_approval"
        done = await writes.approve(plan["plan_id"], ctx.client_factory, "ada", ctx.run_root())
        assert done["status"] == "executed" and route.call_count == 1
        status = await call(c, "plan_status", {"plan_id": plan["plan_id"]})
        assert status["status"] == "executed" and status["result"]["written"] == 2

        other = await call(
            c, "plan_write", {"entity": "contact", "action": "create", "rows": PEOPLE[:1]}
        )
        await call(c, "execute_plan", {"plan_id": other["plan_id"]})
        writes.reject(other["plan_id"], "ada")
        err = await call(c, "execute_plan", {"plan_id": other["plan_id"]})
        assert "rejected" in err and route.call_count == 1
        with pytest.raises(writes.PlanError, match="not pending"):
            await writes.approve(other["plan_id"], ctx.client_factory, "ada")
