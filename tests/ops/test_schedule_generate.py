from __future__ import annotations

import plistlib
import subprocess
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.schedule import generate, install
from d365tool.schedule.cron import CronError, CronExpr
from d365tool.schedule.spec import ScheduleSpec, build_command, load_spec

runner = CliRunner()
EXE = ["/usr/local/bin/d365"]


def spec(**kw):
    base = {"name": "nightly", "jobs": ["/jobs/a.yaml"], "cron": "0 2 * * *", "profile": "contoso"}
    return ScheduleSpec(**{**base, **kw})


def test_command_has_yes_lock_and_logs():
    argv = build_command(spec(), EXE)
    assert argv[:4] == [EXE[0], "run-all", "/jobs/a.yaml", "--yes"]
    assert "--lock" in argv and "--log-file" in argv and "--profile" in argv


def test_command_env_is_optional():
    assert "--env" not in build_command(spec(), EXE)
    argv = build_command(spec(env="uat"), EXE)
    assert argv[argv.index("--env") + 1] == "uat"
    assert ScheduleSpec.model_validate_json(spec(env="uat").model_dump_json()).env == "uat"


def test_calendar_intervals():
    assert generate.calendar_intervals(CronExpr.parse("0 2 * * *")) == [{"Minute": 0, "Hour": 2}]
    got = generate.calendar_intervals(CronExpr.parse("30 6 * * 1-2"))
    assert got == [{"Minute": 30, "Hour": 6, "Weekday": 1}, {"Minute": 30, "Hour": 6, "Weekday": 2}]
    with pytest.raises(CronError):
        generate.calendar_intervals(CronExpr.parse("0 0 1 * 1"))
    assert generate.calendar_intervals(CronExpr.parse("* * * * *")) == [{}]


def test_launchd_plist():
    data = generate.launchd_plist(
        "nightly", ["/x/d365", "run-all"], CronExpr.parse("5 4 * * *"), "/l/n.log"
    )
    p = plistlib.loads(data)
    assert p["Label"] == "io.d365tool.nightly"
    assert p["ProgramArguments"] == ["/x/d365", "run-all"]
    assert p["StartCalendarInterval"] == [{"Minute": 5, "Hour": 4}]


def test_crontab_line_and_merge():
    line = generate.crontab_line(
        "nightly",
        ["/x/d365", "run-all", "a b.yaml", "--x=5%"],
        CronExpr.parse("0 2 * * *"),
        "/l/n.log",
    )
    assert line.startswith("0 2 * * * ") and "/x/d365 run-all 'a b.yaml'" in line
    assert "\\%" in line and line.endswith("# d365tool:nightly")
    merged = generate.merge_crontab("MAILTO=x\n0 1 * * * other\n", "nightly", line)
    assert merged.count("d365tool:nightly") == 1 and "other" in merged
    again = generate.merge_crontab(merged, "nightly", line.replace("0 2", "0 3"))
    assert again.count("d365tool:nightly") == 1 and "0 3 * * *" in again
    assert "d365tool" not in generate.merge_crontab(again, "nightly", None)


def test_task_xml_daily_weekly_and_repeat():
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    argv = ["C:\\d365\\d365.exe", "run-all", "C:\\jobs dir\\a.yaml", "--yes"]
    daily = ET.fromstring(
        generate.task_xml("n", argv, CronExpr.parse("30 2 * * *"), env={}).split("\n", 1)[1]
    )
    assert daily.find(".//t:ScheduleByDay", ns) is not None
    assert daily.find(".//t:StartBoundary", ns).text == "2000-01-01T02:30:00"
    assert '"C:\\jobs dir\\a.yaml"' in daily.find(".//t:Arguments", ns).text
    weekly = ET.fromstring(
        generate.task_xml("n", argv, CronExpr.parse("0 6 * * mon,fri"), env={}).split("\n", 1)[1]
    )
    assert [c.tag.split("}")[1] for c in weekly.find(".//t:DaysOfWeek", ns)] == ["Monday", "Friday"]
    rep = ET.fromstring(
        generate.task_xml("n", argv, CronExpr.parse("*/10 * * * *"), env={}).split("\n", 1)[1]
    )
    assert len(rep.findall(".//t:CalendarTrigger", ns)) == 1
    assert rep.find(".//t:Interval", ns).text == "PT10M"
    monthly = ET.fromstring(
        generate.task_xml("n", argv, CronExpr.parse("0 1 15 * *"), env={}).split("\n", 1)[1]
    )
    assert monthly.find(".//t:ScheduleByMonth/t:DaysOfMonth/t:Day", ns).text == "15"
    with_env = ET.fromstring(
        generate.task_xml(
            "n", argv, CronExpr.parse("0 1 * * *"), env={"D365TOOL_HOME": "C:\\h"}
        ).split("\n", 1)[1]
    )
    assert with_env.find(".//t:Command", ns).text == "cmd.exe"
    assert 'set "D365TOOL_HOME=C:\\h"' in with_env.find(".//t:Arguments", ns).text


class Recorder:
    def __init__(self, crontab=""):
        self.calls = []
        self.crontab = crontab

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        out = self.crontab if argv[:2] == ["crontab", "-l"] else ""
        if argv[:2] == ["crontab", "-"]:
            self.crontab = kw["input"]
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


def test_install_linux_merges_crontab():
    rec = Recorder("0 1 * * * keep\n")
    install.install(spec(), os_name="linux", exe=EXE, run=rec)
    assert "keep" in rec.crontab and "# d365tool:nightly" in rec.crontab
    install.uninstall("nightly", os_name="linux", run=rec)
    assert rec.crontab == "0 1 * * * keep\n"
    assert not install.is_installed("nightly", os_name="linux", run=rec)


def test_install_macos_writes_plist_and_loads(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "launch_agents_dir", lambda: tmp_path / "LaunchAgents")
    rec = Recorder()
    install.install(spec(), os_name="macos", exe=EXE, run=rec)
    plist = tmp_path / "LaunchAgents" / "io.d365tool.nightly.plist"
    assert plist.exists()
    cmds = [c[0][:2] for c in rec.calls]
    assert ["launchctl", "bootstrap"] in cmds
    install.uninstall("nightly", os_name="macos", run=rec)
    assert not plist.exists()


def test_install_windows_calls_schtasks():
    rec = Recorder()
    install.install(spec(), os_name="windows", exe=["C:\\d365.exe"], run=rec)
    argv = rec.calls[-1][0]
    assert argv[:2] == ["schtasks", "/Create"] and "d365tool\\nightly" in argv and "/XML" in argv


def test_cli_dry_install_changes_nothing(tmp_path, monkeypatch):
    job = tmp_path / "a.yaml"
    job.write_text("job: a\n", encoding="utf-8")
    boom = Recorder()
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("must not run"))
    r = runner.invoke(
        app,
        [
            "schedule",
            "add",
            "nightly",
            "--jobs",
            str(tmp_path),
            "--cron",
            "0 2 * * *",
            "--dry-install",
        ],
    )
    assert r.exit_code == 0, r.output
    assert "Would install" in r.output and "Next runs" in r.output
    assert boom.calls == []
    r = runner.invoke(app, ["schedule", "list"])
    assert "No schedules" in r.output


def test_cli_add_list_show_remove(tmp_path, monkeypatch):
    job = tmp_path / "a.yaml"
    job.write_text("job: a\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        install,
        "install",
        lambda s, **k: calls.append(("install", s.name)) or install.plan_install(s),
    )
    monkeypatch.setattr(install, "uninstall", lambda n, **k: calls.append(("uninstall", n)))
    monkeypatch.setattr(install, "is_installed", lambda n, **k: True)
    r = runner.invoke(
        app, ["schedule", "add", "nightly", "--jobs", str(job), "--cron", "0 2 * * *"]
    )
    assert r.exit_code == 0, r.output
    assert load_spec("nightly").cron == "0 2 * * *"
    assert "nightly" in runner.invoke(app, ["schedule", "list"]).output
    assert "run-all" in runner.invoke(app, ["schedule", "show", "nightly"]).output.replace("\n", "")
    again = runner.invoke(
        app, ["schedule", "add", "nightly", "--jobs", str(job), "--cron", "0 3 * * *"]
    )
    assert again.exit_code == 1
    assert runner.invoke(app, ["schedule", "remove", "nightly"]).exit_code == 0
    assert calls == [("install", "nightly"), ("uninstall", "nightly")]


def test_cli_rejects_bad_cron_and_cycle(tmp_path):
    (tmp_path / "a.yaml").write_text("job: a\nafter: [b]\n", encoding="utf-8")
    (tmp_path / "b.yaml").write_text("job: b\nafter: [a]\n", encoding="utf-8")
    r = runner.invoke(
        app, ["schedule", "add", "x", "--jobs", str(tmp_path), "--cron", "99 * * * *"]
    )
    assert r.exit_code == 1 and "minute" in r.output
    r = runner.invoke(
        app,
        ["schedule", "add", "x", "--jobs", str(tmp_path), "--cron", "0 2 * * *", "--dry-install"],
    )
    assert r.exit_code == 1 and "cycle" in r.output
