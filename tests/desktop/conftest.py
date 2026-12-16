from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    for k in list(os.environ):
        if k.startswith("D365TOOL_PROFILE_"):
            monkeypatch.delenv(k)
    docs = tmp_path / "Documents"
    monkeypatch.setattr("platformdirs.user_documents_dir", lambda: str(docs))
    return tmp_path / "home"
