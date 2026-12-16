from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.conftest import FakeTokens  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from d365tool.client import DataverseClient  # noqa: E402
from d365tool.config import AuthMode, Profile, save_profiles  # noqa: E402
from d365tool.ui.app import create_app  # noqa: E402

TOKEN = "test-token"
BASE = "https://org.crm.dynamics.com/api/data/v9.2/"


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
                tenant="tenant-xyz",
                client_id="client-xyz",
                secret_ref="keychain:d365tool/supersecret",
            )
        }
    )


@pytest.fixture
def jobs_dir(tmp_path):
    d = tmp_path / "jobs"
    d.mkdir()
    return d


@pytest.fixture
def client(profiles, jobs_dir, tmp_path) -> TestClient:
    app = create_app(
        client_factory=lambda p: DataverseClient(p, token_provider=FakeTokens(), http2=False),
        token=TOKEN,
        jobs_dir=jobs_dir,
        logs_dir=tmp_path / "logs",
    )
    return TestClient(app)


@pytest.fixture
def offline():
    """Block every HTTP request that a test hasn't mocked (no real environment is called)."""
    import respx

    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        yield router
