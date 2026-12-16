"""Windows simulation suite: these tests run on any OS and fake the Windows behaviour
(`sys.platform`, legacy code pages, file locks, the registry, kernel32, Credential Manager)
that the code has to cope with."""

from __future__ import annotations

import sys
import sysconfig

import pytest


@pytest.fixture
def on_windows(monkeypatch):
    """Make code that checks `sys.platform` take its Windows branch."""
    sysconfig.get_config_vars()  # loads lazily per platform; load the real one first
    monkeypatch.setattr(sys, "platform", "win32")


@pytest.fixture
def on_posix(monkeypatch):
    sysconfig.get_config_vars()
    monkeypatch.setattr(sys, "platform", "linux")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def no_sleep(monkeypatch):
    import d365tool.oscompat as oscompat

    slept: list[float] = []
    monkeypatch.setattr(oscompat.time, "sleep", slept.append)
    return slept
