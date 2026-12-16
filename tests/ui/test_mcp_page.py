from __future__ import annotations

import csv
import io
import json
import re
import time
import uuid
from pathlib import Path

import httpx
import pytest
import respx
from conftest import BASE, TOKEN
from engine.fixtures import mock_contact_metadata

from d365tool.config import (
    McpEnvironment,
    McpGroups,
    McpSettings,
    load_mcp_settings,
    load_profiles,
    save_mcp_settings,
    save_profiles,
)
from d365tool.mcp import http, snippets
from d365tool.store import open_mcp_store


@pytest.fixture
def fake_keyring():
    import keyring
    from keyring.backend import KeyringBackend

    class Memory(KeyringBackend):
        priority = 1

        def __init__(self):
            self.d = {}

        def get_password(self, service, username):
            return self.d.get((service, username))

        def set_password(self, service, username, password):
            self.d[(service, username)] = password

        def delete_password(self, service, username):
            self.d.pop((service, username), None)

    old = keyring.get_keyring()
    keyring.set_keyring(Memory())
    yield
    keyring.set_keyring(old)


H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}
CREATE_URL = BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple"

POSTS = [
    ("/integrations/mcp/active", {"state": "on"}),
    ("/integrations/mcp/settings", {"plan_ttl_minutes": "5"}),
    ("/integrations/mcp/env/dev", {"what": "enabled", "state": "on"}),
    ("/integrations/mcp/test", {}),
    ("/integrations/mcp/server-name", {"server_name": "x"}),
    ("/integrations/mcp/http", {"state": "on"}),
    ("/integrations/mcp/http/token", {}),
    ("/integrations/mcp/plans/x/approve", {}),
    ("/integrations/mcp/plans/x/reject", {}),
    ("/integrations/mcp/log/settings", {"retention_days": "5"}),
]


def writes_on():
    profs = load_profiles()
    profs["dev"] = profs["dev"].model_copy(update={"allow_writes": True})
    save_profiles(profs)


def writes_switch(client, typed):
    data = {"what": "writes", "state": "on", "confirm_name": typed}
    return client.post("/integrations/mcp/env/dev", data=data, headers=H)


def log_call(tool, outcome="ok", *, ts=None, profile="dev", client="contoso-client 1", **kw):
    with open_mcp_store() as s:
        cid = s.log_mcp_call(
            tool,
            json.dumps(kw.pop("args", {"sql": "SELECT 1"})),
            outcome,
            profile=profile,
            client=client,
            rows_returned=kw.pop("rows", 3),
            result_size=120,
            duration_ms=15,
            error=kw.pop("error", None),
        )
        if ts is not None:
            s.conn.execute("UPDATE mcp_audit SET ts=? WHERE id=?", (ts, cid))
    return cid


@pytest.mark.parametrize("path,data", POSTS)
def test_every_post_needs_csrf(client, path, data):
    assert client.post(path, data=data).status_code == 403
    assert client.post(path, data={**data, "csrf": "wrong"}).status_code == 403
    assert load_mcp_settings() == McpSettings()


def test_page_off_by_default_and_in_sidebar(client):
    r = client.get("/integrations/mcp")
    assert r.status_code == 200
    assert 'aria-checked="false"' in r.text and "Inactive" in r.text
    assert 'href="/integrations/mcp"' in r.text and 'href="/integrations/mcp/log"' in r.text
    assert "Connect a client" in r.text


def test_switches(client):
    client.post("/integrations/mcp/active", data={"state": "on"}, headers=HX)
    assert load_mcp_settings().active
    client.post("/integrations/mcp/env/dev", data={"what": "enabled", "state": "on"}, headers=H)
    client.post("/integrations/mcp/env/dev", data={"what": "read", "state": "on"}, headers=H)
    client.post("/integrations/mcp/env/dev", data={"what": "control", "state": "on"}, headers=H)
    g = load_mcp_settings().env("dev")
    assert g.enabled and g.groups.read and g.groups.control and not g.groups.writes
    client.post("/integrations/mcp/env/dev", data={"what": "control", "state": "off"}, headers=H)
    assert not load_mcp_settings().env("dev").groups.control
    client.post("/integrations/mcp/active", data={"state": "off"}, headers=H)
    assert not load_mcp_settings().active
    assert (
        client.post("/integrations/mcp/env/nope", data={"state": "on"}, headers=H).status_code
        == 404
    )


def test_writes_group_needs_allow_writes_and_typed_name(client):
    client.post("/integrations/mcp/env/dev", data={"what": "enabled", "state": "on"}, headers=H)
    r = writes_switch(client, "dev")
    assert "read-only" in r.text and not load_mcp_settings().env("dev").groups.writes
    assert "read-only" in client.get("/integrations/mcp/env/dev/writes/confirm").text

    writes_on()
    r = client.get("/integrations/mcp/env/dev/writes/confirm")
    assert 'name="confirm_name"' in r.text and 'role="alertdialog"' in r.text
    r = writes_switch(client, "deV")
    assert "The name you typed" in r.text and not load_mcp_settings().env("dev").groups.writes
    writes_switch(client, "dev")
    assert load_mcp_settings().env("dev").groups.writes
    # Turning off needs no confirmation.
    client.post("/integrations/mcp/env/dev", data={"what": "writes", "state": "off"}, headers=H)
    assert not load_mcp_settings().env("dev").groups.writes


def test_settings_form(client):
    client.post(
        "/integrations/mcp/settings",
        data={"require_approval": "on", "plan_ttl_minutes": "30", "plan_row_cap": "50"},
        headers=H,
    )
    s = load_mcp_settings()
    assert s.require_approval and s.plan_ttl_minutes == 30 and s.plan_row_cap == 50
    r = client.post("/integrations/mcp/settings", data={"plan_ttl_minutes": "9999"}, headers=H)
    assert "Not saved" in r.text and load_mcp_settings().plan_ttl_minutes == 30


def test_test_button_lists_tools(client):
    r = client.post("/integrations/mcp/test", headers=H)
    assert "MCP access is inactive" in r.text
    save_mcp_settings(
        McpSettings(
            active=True,
            environments={"dev": McpEnvironment(enabled=True, groups=McpGroups(read=True))},
        )
    )
    r = client.post("/integrations/mcp/test", headers=H)
    assert "query_sql" in r.text and "pause_run" not in r.text and "dev" in r.text
    with open_mcp_store() as s:
        assert s.list_mcp_audit(1)[0]["client"] == "D365 Data Tools test 1"


@pytest.mark.parametrize("install", snippets.INSTALL_IDS)
def test_snippets_per_install(client, jobs_dir, install):
    r = client.get(f"/integrations/mcp/snippets?install={install}&env=dev")
    assert r.status_code == 200
    for title in ("JSON configuration (mcpServers)", "JSON configuration (servers)"):
        assert title in r.text
    assert "Command to launch" in r.text
    tail = ["mcp", "--jobs", str(jobs_dir)]
    for env, extra in ((None, []), ("dev", ["--profile", "dev"])):
        sn = {
            s["id"]: s
            for s in snippets.snippets(
                install, env, name="contoso", jobs=jobs_dir, repo="/src/repo", platform="linux"
            )
        }
        assert list(sn) == ["mcpservers", "servers", "command"]
        a = ["mcp", *extra, "--jobs", str(jobs_dir)]
        entry = json.loads(sn["mcpservers"]["text"])["mcpServers"]["contoso"]
        vs = json.loads(sn["servers"]["text"])["servers"]["contoso"]
        assert vs["type"] == "stdio" and vs["command"] == entry["command"]
        assert vs["args"] == entry["args"]
        expected = {
            "dev": ("uv", ["--directory", "/src/repo", "run", "d365", *a]),
            "tool": ("d365", a),
            "mac": (
                "/Applications/D365 Data Tools.app/Contents/MacOS/D365 Data Tools",
                ["cli", *a],
            ),
        }
        if install == "win":
            assert entry["command"].endswith("\\Programs\\D365 Data Tools\\d365.exe")
            assert entry["args"] == a
            assert '"' in sn["command"]["text"]
            assert "alt" not in sn["command"]
        else:
            assert (entry["command"], entry["args"]) == expected[install]
        assert ("--profile" in entry["args"]) == bool(extra)
        if install in ("dev", "tool"):
            assert {sn["command"]["line_label"], sn["command"]["alt"]["label"]} == {
                "macOS / Linux",
                "Windows",
            }
    assert tail  # keeps the shape visible


def test_snippet_windows_shell_line():
    sn = snippets.snippets("tool", None, platform="win32")
    assert sn[2]["line_label"] == "Windows" and sn[2]["alt"]["label"] == "macOS / Linux"


def test_snippet_quoting_posix():
    sn = snippets.snippets("mac", "dev", platform="darwin")
    assert (
        "'/Applications/D365 Data Tools.app/Contents/MacOS/D365 Data Tools' cli mcp"
        in (sn[2]["text"])
    )
    with pytest.raises(ValueError):
        snippets.command("nope", "dev")


def test_snippets_http_only_when_asked():
    assert "http" not in [s["id"] for s in snippets.snippets("tool", None)]
    sn = snippets.snippets("tool", None, http_port=8766)[-1]
    assert sn["id"] == "http"
    assert "http://127.0.0.1:8766/mcp" in sn["text"] and "Authorization: Bearer" in sn["text"]


@pytest.mark.parametrize("bad", ["", "my env", "a/b", "x.y", "é"])
def test_server_name_validation(bad):
    with pytest.raises(ValueError):
        McpSettings(server_name=bad)
    with pytest.raises(ValueError):
        snippets.snippets("tool", None, name=bad)
    assert McpSettings(server_name="my-Env_1").server_name == "my-Env_1"


def test_server_name_saved_and_used(client):
    assert load_mcp_settings().server_name == "d365"
    r = client.post("/integrations/mcp/server-name", data={"server_name": "contoso-crm"}, headers=H)
    assert r.status_code in (200, 303)
    assert load_mcp_settings().server_name == "contoso-crm"
    assert "contoso-crm" in client.get("/integrations/mcp/snippets?install=tool").text
    r = client.post("/integrations/mcp/server-name", data={"server_name": "bad name"}, headers=H)
    assert load_mcp_settings().server_name == "contoso-crm"
    assert "letters, digits" in r.text


BANNED = ("claude", "claude_desktop", "vs code", "vscode", ".vscode")


def test_no_product_names(client):
    import d365tool.mcp.snippets as mod

    def without_paths(text: str) -> str:
        # Absolute paths (the checkout or temp folders) can contain any word; only UI copy counts.
        return re.sub(r"(?:[A-Za-z]:)?(?:[\\/][^\\/\s\"'<>]+){2,}", " ", text).lower()

    page = without_paths(client.get("/integrations/mcp").text)
    snips = without_paths(client.get("/integrations/mcp/snippets?install=dev&env=dev").text)
    code = Path(mod.__file__).read_text(encoding="utf-8").lower()
    for word in BANNED:
        assert word not in page and word not in snips and word not in code


def test_page_explains_modes_and_env_choice(client):
    t = client.get("/integrations/mcp").text
    assert "nothing listens on the network" in t
    assert "All open environments (recommended)" in t
    assert "listens on 127.0.0.1 only and needs the token" in t


def test_http_switch_and_snippet_gating(client, fake_keyring):
    assert not load_mcp_settings().http_access
    assert "Authorization: Bearer" not in client.get("/integrations/mcp/snippets").text
    client.post("/integrations/mcp/http", data={"state": "on"}, headers=H)
    assert load_mcp_settings().http_access
    t = client.get("/integrations/mcp/snippets").text
    assert "http://127.0.0.1:8766/mcp" in t and "Authorization: Bearer" in t
    client.post("/integrations/mcp/http", data={"state": "off"}, headers=H)
    assert not load_mcp_settings().http_access


def test_token_shown_once_and_rotates(client, fake_keyring):
    r = client.post("/integrations/mcp/http/token", headers=H)
    first = http.load_token()
    assert first and first in r.text and "only once" in r.text
    assert first not in client.get("/integrations/mcp").text
    r = client.post("/integrations/mcp/http/token", headers=H)
    second = http.load_token()
    assert second != first and second in r.text and first not in r.text
    assert "Rotate token" in client.get("/integrations/mcp").text


def test_snippets_reject_unknown(client):
    assert client.get("/integrations/mcp/snippets?install=zzz&env=dev").status_code == 400
    assert client.get("/integrations/mcp/snippets?install=dev&env=zzz").status_code == 404


def test_log_page_filters_and_detail(client):
    now = time.time()
    a = log_call("query_sql", args={"sql": "SELECT fullname FROM contact"})
    log_call("pause_run", "refused", profile="prod", error="off", args={"run_id": 3})
    log_call("describe_entity", "error", ts=now - 3 * 86400, args={"entity": "zzz"})
    r = client.get("/integrations/mcp/log")
    assert r.status_code == 200 and "3 calls" in r.text and "contoso-client 1" in r.text
    r = client.get("/integrations/mcp/log/rows?env=prod")
    assert "pause_run" in r.text and "query_sql" not in r.text and "1 call match" in r.text
    r = client.get("/integrations/mcp/log/rows?outcome=error")
    assert "describe_entity" in r.text and "pause_run" not in r.text
    r = client.get("/integrations/mcp/log/rows?tool=query_sql")
    assert "1 call match" in r.text
    r = client.get("/integrations/mcp/log/rows?q=FULLNAME")
    assert "query_sql" in r.text and "pause_run" not in r.text
    day = time.strftime("%Y-%m-%d", time.localtime(now - 3 * 86400))
    r = client.get(f"/integrations/mcp/log/rows?from={day}&to={day}")
    assert "describe_entity" in r.text and "query_sql" not in r.text
    r = client.get("/integrations/mcp/log/rows?q=nothing-like-this")
    assert "No calls match" in r.text
    r = client.get(f"/integrations/mcp/log/{a}")
    assert 'role="dialog"' in r.text and "SELECT fullname FROM contact" in r.text
    assert client.get("/integrations/mcp/log/99999").status_code == 404


def test_log_csv_export(client):
    log_call("query_sql", args={"sql": "SELECT 1"})
    log_call("pause_run", "refused", profile="prod", error="Run control tools are off")
    r = client.get("/integrations/mcp/log/export.csv?outcome=refused")
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert len(rows) == 1 and rows[0]["tool"] == "pause_run"
    assert rows[0]["environment"] == "prod" and rows[0]["client"] == "contoso-client 1"
    assert rows[0]["error"] == "Run control tools are off"


def test_log_retention_prunes(client):
    old = log_call("query_sql", ts=time.time() - 40 * 86400)
    new = log_call("query_sql", ts=time.time() - 10 * 86400)
    client.get("/integrations/mcp/log")  # default 30 days
    with open_mcp_store() as s:
        assert s.get_mcp_call(old) is None and s.get_mcp_call(new) is not None
    r = client.post("/integrations/mcp/log/settings", data={"retention_days": "5"}, headers=H)
    assert r.status_code in (200, 303)
    assert load_mcp_settings().retention_days == 5
    with open_mcp_store() as s:
        assert s.get_mcp_call(new) is None
    r = client.post("/integrations/mcp/log/settings", data={"retention_days": "0"}, headers=H)
    assert "1 to 3650" in r.text and load_mcp_settings().retention_days == 5


def _pending_plan():
    with open_mcp_store() as s:
        s.put_mcp_plan(
            {
                "plan_id": "p-1",
                "profile": "dev",
                "entity": "contact",
                "action": "create",
                "total": 2,
                "summary_json": json.dumps(
                    {"counts": {"create": 2}, "input": "rows", "rows_read": 2, "samples": []}
                ),
                "client": "contoso-client 1",
                "created_at": time.time(),
                "expires_at": time.time() + 600,
                "status": "pending_approval",
            }
        )


def test_pending_approval_card_and_reject(client):
    save_mcp_settings(McpSettings(active=True))
    _pending_plan()
    r = client.get("/integrations/mcp")
    assert "Waiting for approval" in r.text and "Create 2 contact records" in r.text
    r = client.get("/integrations/mcp/plans/p-1/confirm?do=reject")
    assert 'role="alertdialog"' in r.text
    r = client.post("/integrations/mcp/plans/p-1/reject", headers=HX)
    assert "Rejected" in r.text
    with open_mcp_store() as s:
        assert s.get_mcp_plan("p-1")["status"] == "rejected"
    assert "Waiting for approval" not in client.get("/integrations/mcp").text


@respx.mock
def test_approve_runs_plan(client, tmp_path):
    import asyncio

    from engine.conftest import FakeTokens
    from mcp.client import Client

    from d365tool.client import DataverseClient
    from d365tool.mcp.server import ServerContext, build_server

    writes_on()
    save_mcp_settings(
        McpSettings(
            active=True,
            require_approval=True,
            environments={
                "dev": McpEnvironment(enabled=True, groups=McpGroups(read=True, writes=True))
            },
        )
    )
    mock_contact_metadata(respx, BASE)

    def ok_create(request: httpx.Request) -> httpx.Response:
        targets = json.loads(request.content)["Targets"]
        return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})

    route = respx.post(CREATE_URL).mock(side_effect=ok_create)
    ctx = ServerContext(
        client_factory=lambda p: DataverseClient(p, token_provider=FakeTokens(), http2=False),
        runs_dir=tmp_path / "runs",
    )

    async def plan_and_request() -> str:
        async with Client(build_server(ctx)) as c:
            res = await c.call_tool(
                "plan_write",
                {"entity": "contact", "action": "create", "rows": [{"lastname": "Hopper"}]},
            )
            plan_id = res.structured_content["plan_id"]
            res = await c.call_tool("execute_plan", {"plan_id": plan_id})
            assert res.structured_content["status"] == "waiting_for_approval"
            return plan_id

    plan_id = asyncio.run(plan_and_request())
    assert route.call_count == 0
    r = client.get(f"/integrations/mcp/plans/{plan_id}/confirm?do=approve")
    assert "Approve and run" in r.text
    r = client.post(f"/integrations/mcp/plans/{plan_id}/approve", headers=HX)
    assert "Approved. 1 records written" in r.text and route.call_count == 1
    with open_mcp_store() as s:
        p = s.get_mcp_plan(plan_id)
    assert p["status"] == "executed" and p["decided_by"]
    r = client.post(f"/integrations/mcp/plans/{plan_id}/approve", headers=HX)
    assert "not pending" in r.text and route.call_count == 1
