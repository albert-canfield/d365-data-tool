"""Flow `process` tasks on Windows: PATHEXT programs, case-insensitive env, no console."""

from __future__ import annotations

import asyncio
from pathlib import Path

from d365tool.jobs import flow_runner
from d365tool.jobs.flow_runner import FlowServices, command_line, resolve_program
from d365tool.oscompat import CREATE_NO_WINDOW


def test_dry_run_message_uses_windows_quoting(on_windows):
    assert command_line(["C:/Tools/load.cmd", "a b", 'say "hi"']) == (
        'C:/Tools/load.cmd "a b" "say \\"hi\\""'
    )


def test_dry_run_message_posix(on_posix):
    assert command_line(["load.sh", "a b"]) == "load.sh 'a b'"


def test_program_resolved_through_path(monkeypatch, tmp_path, on_windows):
    seen = []

    def which(name):
        seen.append(name)
        return r"C:\Tools\export.CMD" if name == "export" else None

    monkeypatch.setattr(flow_runner.shutil, "which", which)
    assert resolve_program("export", tmp_path) == r"C:\Tools\export.CMD"
    tool = tmp_path / "bin" / "run.bat"
    tool.parent.mkdir()
    tool.write_text("@echo off\n")
    assert resolve_program("bin/run.bat", tmp_path) == str(tool)
    try:
        resolve_program("missing", tmp_path)
    except flow_runner.TaskFailed as e:
        assert "PATH" in str(e)
    else:
        raise AssertionError("expected TaskFailed")


def test_env_is_case_insensitive_and_no_window(monkeypatch, tmp_path, on_windows):
    captured = {}

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"ok", b""

        def kill(self):
            pass

        async def wait(self):
            return 0

    async def fake_exec(*argv, **kw):
        captured.update(kw, argv=argv)
        return Proc()

    monkeypatch.setattr(flow_runner.os, "environ", {"Path": r"C:\Windows", "TEMP": r"C:\Temp"})
    monkeypatch.setattr(flow_runner.asyncio, "create_subprocess_exec", fake_exec)
    code, out, _ = asyncio.run(
        FlowServices(Path(tmp_path)).run_process(
            ["load.cmd"], tmp_path, {"PATH": r"D:\bin"}, lambda: False
        )
    )
    assert code == 0 and out == "ok"
    env = captured["env"]
    assert env == {"PATH": r"D:\bin", "TEMP": r"C:\Temp"}
    assert captured["creationflags"] == CREATE_NO_WINDOW
