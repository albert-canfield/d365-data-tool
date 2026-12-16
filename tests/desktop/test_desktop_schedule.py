from __future__ import annotations

import sys

from d365tool.schedule import install
from d365tool.schedule.spec import ScheduleSpec, build_command, d365_executable

FROZEN = "/Applications/D365 Data Tools.app/Contents/MacOS/D365 Data Tools"


def _frozen(monkeypatch, exe=FROZEN):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", exe)


def test_frozen_executable(monkeypatch):
    _frozen(monkeypatch)
    assert d365_executable() == [FROZEN, "cli"]


def test_build_command_uses_bundle(monkeypatch):
    _frozen(monkeypatch)
    argv = build_command(ScheduleSpec(name="nightly", jobs=["a.yaml"], cron="0 2 * * *"))
    assert argv[:4] == [FROZEN, "cli", "run-all", "a.yaml"]


def test_launchd_plan_uses_bundle(monkeypatch):
    _frozen(monkeypatch)
    plan = install.plan_install(
        ScheduleSpec(name="nightly", jobs=["a.yaml"], cron="0 2 * * *"), os_name="macos"
    )
    assert f"<string>{FROZEN}</string>" in plan.content
    assert "<string>cli</string>" in plan.content


def test_task_scheduler_plan_uses_exe(monkeypatch):
    exe = r"C:\Users\me\AppData\Local\Programs\D365 Data Tools\D365DataTools.exe"
    _frozen(monkeypatch, exe)
    plan = install.plan_install(
        ScheduleSpec(name="nightly", jobs=["a.yaml"], cron="0 2 * * *"), os_name="windows"
    )
    assert "D365DataTools.exe" in plan.content
    assert "cli run-all a.yaml" in plan.content


def test_not_frozen_unchanged(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert d365_executable()[-1] != "cli"
