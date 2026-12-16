from __future__ import annotations

from pathlib import Path

import pytest
from ssis_fixtures import build_package


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))


@pytest.fixture
def package_path(tmp_path: Path) -> Path:
    p = tmp_path / "proj" / "Mini.dtsx"
    p.parent.mkdir(parents=True)
    p.write_text(build_package(), encoding="utf-8")
    return p
