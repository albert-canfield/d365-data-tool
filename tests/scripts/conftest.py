from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


@pytest.fixture
def con() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def work(tmp_path: Path) -> Path:
    d = tmp_path / "job"
    d.mkdir()
    return d
