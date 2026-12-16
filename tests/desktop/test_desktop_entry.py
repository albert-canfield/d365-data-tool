from __future__ import annotations

import sys

from d365tool import __version__
from d365tool.desktop import __main__ as entry
from d365tool.desktop import console_cli, default_jobs_dir, frozen_cli


def test_cli_dispatch_runs_typer(capsys):
    assert entry.main(["cli", "version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_cli_dispatch_returns_exit_code(capsys):
    assert entry.main(["cli", "no-such-command"]) == 2


def test_cli_help(capsys):
    assert entry.main(["cli", "--help"]) == 0
    assert "run-all" in capsys.readouterr().out


def test_no_args_opens_window(monkeypatch):
    calls = []
    monkeypatch.setattr("d365tool.desktop.app.run", lambda: calls.append("run"))
    assert entry.main([]) == 0
    assert entry.main(["-psn_0_12345"]) == 0
    assert calls == ["run", "run"]


def test_smoke_flag(monkeypatch):
    monkeypatch.setattr("d365tool.desktop.app.smoke_test", lambda: 0)
    assert entry.main(["--smoke-test"]) == 0


def test_version_flag(capsys):
    assert entry.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_console_exe_runs_cli(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "d365.exe"))
    assert entry.is_console_exe()
    assert entry.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_app_exe_is_not_console(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "D365DataTools.exe"))
    assert not entry.is_console_exe()
    assert frozen_cli() == [str(tmp_path / "D365DataTools.exe"), "cli"]


def test_console_cli_prefers_windows_console_twin(tmp_path):
    app = tmp_path / "D365DataTools.exe"
    assert console_cli(str(app), "win32") == [str(app), "cli"]
    (tmp_path / "d365.exe").write_bytes(b"")
    assert console_cli(str(app), "win32") == [str(tmp_path / "d365.exe")]
    mac = tmp_path / "D365 Data Tool"
    assert console_cli(str(mac), "darwin") == [str(mac), "cli"]


def test_default_jobs_dir_is_created(tmp_path):
    d = default_jobs_dir()
    assert d == tmp_path / "Documents" / "D365 Data Tool" / "Jobs"
    assert d.is_dir()
