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
    # Starting the app turns interactive sign-in off for the process; later tests need it.
    from d365tool import auth

    monkeypatch.setattr(auth, "_interactive", [True])
    return tmp_path / "home"
