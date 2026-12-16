from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    for k in list(__import__("os").environ):
        if k.startswith("D365TOOL_PROFILE_"):
            monkeypatch.delenv(k)
    return tmp_path / "home"
