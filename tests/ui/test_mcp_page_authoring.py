from __future__ import annotations

from conftest import TOKEN

from d365tool.config import (
    McpEnvironment,
    McpGroups,
    McpSettings,
    load_mcp_settings,
    save_mcp_settings,
)
from d365tool.mcp import catalog
from d365tool.store import open_mcp_store

H = {"X-CSRF-Token": TOKEN}


def test_authoring_switch_per_environment(client):
    client.post("/integrations/mcp/env/dev", data={"what": "enabled", "state": "on"}, headers=H)
    assert not load_mcp_settings().env("dev").groups.authoring
    client.post("/integrations/mcp/env/dev", data={"what": "authoring", "state": "on"}, headers=H)
    assert load_mcp_settings().env("dev").groups.authoring
    client.post("/integrations/mcp/env/dev", data={"what": "authoring", "state": "off"}, headers=H)
    assert not load_mcp_settings().env("dev").groups.authoring


def test_page_shows_group_resources_prompts_and_tips(client):
    t = client.get("/integrations/mcp").text
    assert "Jobs authoring" in t and "create_job" in t and "update_flow" in t
    for uri, _ in catalog.RESOURCES:
        assert uri in t
    for name, _ in catalog.PROMPTS:
        assert name in t
    assert "Tips for coding clients" in t
    assert "one server for all open environments" in t.lower()
    assert "validate, then dry run, then run" in t.lower()


def test_test_button_counts_resources_and_prompts(client):
    save_mcp_settings(
        McpSettings(
            active=True,
            environments={
                "dev": McpEnvironment(enabled=True, groups=McpGroups(read=True, authoring=True))
            },
        )
    )
    r = client.post("/integrations/mcp/test", headers=H)
    assert "create_job" in r.text and "Jobs authoring" in r.text
    assert "5 prompts" in r.text
    with open_mcp_store() as s:
        assert s.list_mcp_audit(1)[0]["client"] == "D365 Data Tools test 1"
