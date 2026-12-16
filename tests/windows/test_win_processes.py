"""Processes: pid liveness without signals, child processes without console windows,
case-insensitive environment names, .cmd shims."""

from __future__ import annotations

import os
import sqlite3
import time

import pytest

from d365tool import oscompat
from d365tool.desktop import shim


class FakeKernel32:
    """OpenProcess / GetExitCodeProcess / CloseHandle over a table of pids."""

    def __init__(self, procs: dict[int, int | None], denied: set[int] = frozenset()):
        self.procs = procs  # pid -> exit code (259 while running)
        self.denied = denied
        self.closed: list[int] = []
        self.last_error = 0

    def OpenProcess(self, access, inherit, pid):  # noqa: N802
        assert access == oscompat.PROCESS_QUERY_LIMITED_INFORMATION
        if pid in self.denied:
            self.last_error = oscompat.ERROR_ACCESS_DENIED
            return 0
        if pid not in self.procs:
            self.last_error = 87  # ERROR_INVALID_PARAMETER: no such process
            return 0
        return 1000 + pid

    def GetExitCodeProcess(self, handle, ref):  # noqa: N802
        ref._obj.value = self.procs[handle - 1000]
        return 1

    def CloseHandle(self, handle):  # noqa: N802
        self.closed.append(handle)
        return 1


_win_pid_alive = oscompat._win_pid_alive


def win_alive(k: FakeKernel32, pid: int) -> bool:
    return _win_pid_alive(pid, k, lambda: k.last_error)


def test_pid_liveness_through_kernel32():
    k = FakeKernel32({10: oscompat.STILL_ACTIVE, 11: 0}, denied={12})
    assert win_alive(k, 10) is True
    assert win_alive(k, 11) is False  # exited, handle still open somewhere
    assert win_alive(k, 12) is True  # someone else's process
    assert win_alive(k, 13) is False
    assert k.closed == [1010, 1011]


def test_pid_alive_never_signals_on_windows(on_windows, monkeypatch):
    def kill(*a):
        raise AssertionError("os.kill(pid, 0) terminates the process on Windows")

    monkeypatch.setattr(os, "kill", kill)
    k = FakeKernel32({42: oscompat.STILL_ACTIVE})
    monkeypatch.setattr(oscompat, "_win_pid_alive", lambda pid: win_alive(k, pid))
    assert oscompat.pid_alive(42) and not oscompat.pid_alive(43)
    assert not oscompat.pid_alive(0) and not oscompat.pid_alive(None)


def test_pid_alive_posix(on_posix):
    assert oscompat.pid_alive(os.getpid())
    assert not oscompat.pid_alive(2**22 + 4321)


def test_mark_interrupted_on_windows(on_windows, monkeypatch, tmp_path):
    from d365tool.jobs import control
    from d365tool.store import Store

    monkeypatch.setattr(os, "kill", lambda *a: pytest.fail("os.kill used on Windows"))
    k = FakeKernel32({500: oscompat.STILL_ACTIVE})
    monkeypatch.setattr(oscompat, "_win_pid_alive", lambda pid: win_alive(k, pid))
    with Store(tmp_path / "s.sqlite") as store:
        dead = store.start_run("job", "a")
        store.control_init(dead, kind="job", state="running", pid=501, host=control._HOST)
        store.control_update(dead, heartbeat=time.time() - 3600)
        live = store.start_run("job", "b")
        store.control_init(live, kind="job", state="running", pid=500, host=control._HOST)
        store.control_update(live, heartbeat=time.time() - 3600)
        assert control.mark_interrupted(store) == [dead]
        assert store.control_get(live)["state"] == "running"


def test_merge_env_is_case_insensitive_on_windows(on_windows):
    base = {"PATH": "C:\\Windows", "TEMP": "C:\\t"}
    out = oscompat.merge_env(base, {"Path": "C:\\tools", "NEW": "1"})
    assert out == {"TEMP": "C:\\t", "Path": "C:\\tools", "NEW": "1"}
    assert base["PATH"] == "C:\\Windows"


def test_merge_env_posix_keeps_both(on_posix):
    assert oscompat.merge_env({"PATH": "/bin"}, {"Path": "/x"}) == {"PATH": "/bin", "Path": "/x"}


def test_script_worker_starts_without_a_console_window(on_windows, monkeypatch, tmp_path):
    from d365tool.jobs import script
    from d365tool.jobs.transforms import ScriptStep

    seen: dict = {}

    class Stop(Exception):
        pass

    def popen(argv, **kw):
        seen.update(kw, argv=argv)
        raise Stop

    monkeypatch.setattr(script.subprocess, "Popen", popen)
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (a)")
    spec = ScriptStep.model_validate({"inputs": ["t"], "code": "def process(row, ctx): ..."})
    with pytest.raises(Stop):
        script.run_script(con, "out", spec, vars={}, base_dir=tmp_path)
    assert seen["creationflags"] == oscompat.CREATE_NO_WINDOW
    assert "shell" not in seen and isinstance(seen["argv"], list)


def test_no_window_flag_is_zero_elsewhere(on_posix):
    assert oscompat.no_window_flags() == 0


def test_script_output_with_non_ascii_text(tmp_path):
    from d365tool.jobs.script import run_script
    from d365tool.jobs.transforms import ScriptStep

    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (name)")
    con.execute("INSERT INTO t VALUES ('Zoë')")
    code = (
        "def process(row, ctx):\n"
        "    print('✓ →', row['name'])\n"
        "    return {'name': row['name'] + ' ✓'}\n"
    )
    spec = ScriptStep.model_validate({"inputs": ["t"], "code": code})
    logs: list[str] = []
    assert run_script(con, "out", spec, vars={}, base_dir=tmp_path, log=logs.append) == 1
    assert con.execute("SELECT name FROM out").fetchone() == ("Zoë ✓",)
    assert any("✓ → Zoë" in m for m in logs)


def test_cmd_shim_ascii_path_is_plain():
    text = shim.windows_script([r"C:\Program Files\D365\D365DataTools.exe", "cli"])
    assert "chcp" not in text
    assert text.endswith('"C:\\Program Files\\D365\\D365DataTools.exe" cli %*\r\n')


def test_cmd_shim_non_ascii_path_switches_code_page():
    exe = r"C:\Users\José Müller\AppData\Local\D365\D365DataTools.exe"
    text = shim.windows_script([exe, "cli"])
    lines = text.split("\r\n")
    assert "chcp 65001 >nul" in lines
    run = lines.index(f'"{exe}" cli %*')
    assert lines.index("chcp 65001 >nul") < run < lines.index("chcp %D365_CP% >nul")
    assert lines[-2] == "exit /b %D365_RC%"
    assert "\n" not in text.replace("\r\n", "")


def test_cmd_shim_written_with_exact_crlf(tmp_path):
    exe = r"C:\Users\José\D365DataTools.exe"

    class Reg:
        HKEY_CURRENT_USER, KEY_READ, KEY_WRITE, REG_SZ, REG_EXPAND_SZ = "HKCU", 1, 2, 1, 2

        def OpenKey(self, *a):  # noqa: N802
            reg = self

            class Key:
                def __enter__(self):
                    return reg

                def __exit__(self, *e):
                    return False

            return Key()

        def QueryValueEx(self, key, name):  # noqa: N802
            return (str(tmp_path / "bin"), 2)

        def SetValueEx(self, *a):  # noqa: N802
            raise AssertionError("already on PATH")

    res = shim.install_windows([exe, "cli"], bin_dir=tmp_path / "bin", winreg_mod=Reg())
    data = res.path.read_bytes()
    assert b"\r\r\n" not in data and data.count(b"\r\n") == data.count(b"\n")
    assert exe.encode("utf-8") in data
