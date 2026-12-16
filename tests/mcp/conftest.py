from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.conftest import FakeTokens  # noqa: E402

from d365tool.client import DataverseClient  # noqa: E402
from d365tool.config import (  # noqa: E402
    AuthMode,
    McpEnvironment,
    McpGroups,
    McpSettings,
    Profile,
    save_mcp_settings,
    save_profiles,
)
from d365tool.mcp.server import ServerContext, build_server  # noqa: E402


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def profiles(home):
    save_profiles(
        {
            "dev": Profile(
                url="https://org.crm.dynamics.com",
                auth=AuthMode.SERVICE_PRINCIPAL,
                tenant="t-1",
                client_id="c-1",
                secret_ref="keychain:d365tool/supersecret",
            )
        }
    )
    open_mcp(dev=McpGroups(read=True, control=True))


def open_mcp(active: bool = True, **envs: McpGroups) -> None:
    """Switch MCP access on for the given environments and tool groups."""
    save_mcp_settings(
        McpSettings(
            active=active,
            environments={n: McpEnvironment(enabled=True, groups=g) for n, g in envs.items()},
        )
    )


@pytest.fixture
def ctx(profiles, tmp_path) -> ServerContext:
    return ServerContext(
        default_profile="dev",
        max_rows=3,
        client_factory=lambda p: DataverseClient(p, token_provider=FakeTokens(), http2=False),
        results_dir=tmp_path / "spill",
    )


@pytest.fixture
def server(ctx):
    return build_server(ctx)
