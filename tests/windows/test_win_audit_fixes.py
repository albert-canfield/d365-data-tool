"""Audit fixes: schedule lock liveness, schtasks output in the console code page, project
files written byte-for-byte the same, and generated job / download names Windows accepts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from winsim import windows_valid_name

from d365tool import oscompat
from d365tool.desktop.bridge import safe_filename
from d365tool.importers.ssis.importer import job_file
from d365tool.schedule import install
from d365tool.schedule.lock import LockHeld, RunLock
from d365tool.schedule.spec import ScheduleSpec
from d365tool.ui.workspace import Workspace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "exporters"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "importers"))

ACCESS_DENIED_CP850 = "ERROR: Accès refusé.\r\n".encode("cp850")


# 1. schedule lock


def _lock_file(path: Path, pid: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "started": time.time()}), encoding="utf-8")


@pytest.mark.parametrize(("alive", "taken"), [(False, True), (True, False)])
def test_lock_liveness_on_windows(on_windows, monkeypatch, tmp_path, alive, taken):
    monkeypatch.setattr(oscompat, "_win_pid_alive", lambda pid: alive)
    monkeypatch.setattr(os, "kill", lambda *a: pytest.fail("os.kill terminates on Windows"))
    path = tmp_path / "locks" / "nightly.lock"
    _lock_file(path, 4242)
    lock = RunLock(path)
    if taken:
        lock.acquire()
        assert json.loads(path.read_text())["pid"] == os.getpid()
        lock.release()
    else:
        with pytest.raises(LockHeld):
            lock.acquire()


# 3. schtasks output


class BytesSchtasks:
    """schtasks as Windows runs it: output bytes in the OEM code page."""

    def __init__(self, code: int = 0, out: bytes = b"", err: bytes = b""):
        self.code, self.out, self.err = code, out, err
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kw):
        assert not kw.get("text") and not kw.get("encoding"), "schtasks must be read as bytes"
        self.calls.append((list(argv), kw))
        return subprocess.CompletedProcess(argv, self.code, self.out, self.err)


def spec() -> ScheduleSpec:
    return ScheduleSpec(name="nightly", jobs=["C:\\jobs\\a.yaml"], cron="0 2 * * *")


def test_schtasks_error_decoded_from_oem_code_page(on_windows, monkeypatch):
    monkeypatch.setattr(install, "console_encoding", lambda: "cp850")
    run = BytesSchtasks(1, err=ACCESS_DENIED_CP850)
    with pytest.raises(subprocess.CalledProcessError) as e:
        install.install(spec(), os_name="windows", exe=["C:\\d365.exe"], run=run)
    assert "Accès refusé" in e.value.stderr
    assert run.calls[0][0][:2] == ["schtasks", "/Create"]


def test_schtasks_query_and_delete_read_bytes(on_windows, monkeypatch):
    monkeypatch.setattr(install, "console_encoding", lambda: "cp850")
    ok = BytesSchtasks(0, out="Prêt".encode("cp850"))
    assert install.is_installed("nightly", os_name="windows", run=ok)
    assert not install.is_installed("nightly", os_name="windows", run=BytesSchtasks(1))
    install.uninstall("nightly", os_name="windows", run=BytesSchtasks(1, err=ACCESS_DENIED_CP850))


def test_decode_output():
    assert install.decode_output("Prêt".encode()) == "Prêt"
    assert install.decode_output(None) == "" and install.decode_output("x") == "x"


def test_task_temp_dir_ignores_cleanup_errors(on_windows, monkeypatch):
    seen: list[dict] = []
    real = tempfile.TemporaryDirectory

    def spy(*a, **kw):
        seen.append(kw)
        return real(*a, **kw)

    monkeypatch.setattr(install.tempfile, "TemporaryDirectory", spy)
    install.install(spec(), os_name="windows", exe=["C:\\d365.exe"], run=BytesSchtasks())
    assert seen == [{"ignore_cleanup_errors": True}]


# 4. CRLF project files


def test_export_files_identical_on_windows(monkeypatch, tmp_path):
    from export_jobs import jobs

    from d365tool.exporters.ssis import ExportOptions, export_ssis

    opts = ExportOptions(project_name="Contoso Export", created=datetime(2026, 1, 2, tzinfo=UTC))
    posix = export_ssis(jobs(), tmp_path / "posix", opts)
    real = Path.write_text

    def windows_write_text(self, data, encoding=None, errors=None, newline=None):
        # Text mode on Windows turns every "\n" into "\r\n" unless newline="" is given,
        # which would double any "\r\n" a project file already carries.
        if newline is None:
            data = data.replace("\n", "\r\n")
        return real(self, data, encoding=encoding, errors=errors, newline="")

    monkeypatch.setattr(Path, "write_text", windows_write_text)
    win = export_ssis(jobs(), tmp_path / "win", opts)
    assert len(win.files) == len(posix.files) > 0
    for a, b in zip(posix.files, win.files, strict=True):
        assert a.name == b.name and a.read_bytes() == b.read_bytes(), b.name
        assert b"\r\r\n" not in b.read_bytes()


# 5, 6. generated names


@pytest.mark.parametrize(
    ("name", "ref"),
    [
        ("CON", "_CON.yaml"),
        ("nul", "_nul.yaml"),
        ("com1.yaml", "_com1.yaml"),
        ("LPT9 report", "LPT9-report.yaml"),
        ("nightly...", "nightly.yaml"),
        ("contoso accounts", "contoso-accounts.yaml"),
    ],
)
def test_workspace_job_ref_is_windows_safe(tmp_path, name, ref):
    got = Workspace(tmp_path).job_ref_for(name)
    assert got == ref and windows_valid_name(got)


@pytest.mark.parametrize("name", ["CON", "aux", "Load: Accounts / 2024?", "x" * 300, "job. "])
def test_importer_job_file_is_windows_safe(name):
    f = job_file(name)
    assert f.endswith(".yaml") and windows_valid_name(f) and len(f) <= 105


@pytest.mark.parametrize(
    "name", ["CON.csv", "nul", "PRN.xlsx", "a<b>:c?.csv", "x" * 400 + ".csv", "COM3 .txt"]
)
def test_download_name_is_windows_safe(name):
    got = safe_filename(name)
    assert windows_valid_name(got) and len(got) <= 200
    if name.endswith(".csv"):
        assert got.endswith(".csv")
