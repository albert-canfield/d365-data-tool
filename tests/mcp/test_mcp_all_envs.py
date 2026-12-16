from __future__ import annotations

import pytest
from conftest import open_mcp

from d365tool.config import AuthMode, McpGroups, Profile, save_profiles
from d365tool.mcp.server import ServerContext


def prof(url):
    return Profile(url=url, auth=AuthMode.SERVICE_PRINCIPAL, tenant="t", client_id="c")


@pytest.fixture
def two(home):
    save_profiles(
        {"dev": prof("https://a.crm.dynamics.com"), "uat": prof("https://b.crm.dynamics.com")}
    )


def test_one_open_environment_is_the_default(two):
    open_mcp(uat=McpGroups(read=True))
    assert ServerContext().resolve(None)[0] == "uat"


def test_several_open_require_a_choice(two):
    open_mcp(dev=McpGroups(read=True), uat=McpGroups(read=True))
    ctx = ServerContext()
    with pytest.raises(ValueError, match="dev, uat"):
        ctx.resolve(None)
    assert ctx.resolve("dev")[0] == "dev"


def test_none_open_is_refused(two):
    open_mcp()
    with pytest.raises(ValueError, match="No environment is open"):
        ServerContext().resolve(None)


async def test_list_profiles_only_open(two):
    from mcp.client import Client

    from d365tool.mcp.server import build_server

    open_mcp(uat=McpGroups(read=True))
    async with Client(build_server(ServerContext())) as c:
        res = await c.call_tool("list_profiles", {})
    names = [e["name"] for e in res.structured_content["result"]]
    assert names == ["uat"]
