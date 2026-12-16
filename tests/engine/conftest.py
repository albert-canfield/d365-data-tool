from __future__ import annotations

import pytest

from d365tool.config import AuthMode, Profile


class FakeTokens:
    def __init__(self) -> None:
        self.invalidated = 0

    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        self.invalidated += 1

    async def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def profile() -> Profile:
    return Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI)


@pytest.fixture
def tokens() -> FakeTokens:
    return FakeTokens()
