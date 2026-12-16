from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Each test gets its own config home (connections.yaml) and never the user's."""
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    return tmp_path / "home"
