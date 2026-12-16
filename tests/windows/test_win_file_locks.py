"""File locking, replace and delete: Windows refuses to replace or delete a file another
process has open (often only for a moment: antivirus, the search indexer)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time

import pytest

from d365tool import oscompat
from d365tool.jobs.io import write_text_atomic


def sharing_violation() -> PermissionError:
    return PermissionError(13, "The process cannot access the file because it is being used")


def flaky(monkeypatch, module, name, failures):
    real = getattr(module, name)
    calls = {"n": 0}

    def fake(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= failures:
            raise sharing_violation()
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, fake)
    return calls


def test_replace_retries_while_the_target_is_locked(on_windows, monkeypatch, no_sleep, tmp_path):
    src, dst = tmp_path / "a.tmp", tmp_path / "a.yaml"
    src.write_text("new", encoding="utf-8")
    dst.write_text("old", encoding="utf-8")
    calls = flaky(monkeypatch, os, "replace", 2)
    oscompat.replace_file(src, dst)
    assert calls["n"] == 3 and dst.read_text(encoding="utf-8") == "new"
    assert no_sleep == list(oscompat.RETRY_DELAYS[:2])


def test_replace_gives_up_after_the_backoff(on_windows, monkeypatch, no_sleep, tmp_path):
    src, dst = tmp_path / "a.tmp", tmp_path / "a.yaml"
    src.write_text("new", encoding="utf-8")
    flaky(monkeypatch, os, "replace", 99)
    with pytest.raises(PermissionError):
        oscompat.replace_file(src, dst)
    assert len(no_sleep) == len(oscompat.RETRY_DELAYS)


def test_no_retry_off_windows(on_posix, monkeypatch, no_sleep, tmp_path):
    flaky(monkeypatch, os, "replace", 1)
    with pytest.raises(PermissionError):
        oscompat.replace_file(tmp_path / "a", tmp_path / "b")
    assert no_sleep == []


def test_job_file_save_survives_a_brief_lock(on_windows, monkeypatch, no_sleep, tmp_path):
    path = tmp_path / "jobs" / "people.yaml"
    write_text_atomic(path, "job: people\n")
    flaky(monkeypatch, os, "replace", 1)
    write_text_atomic(path, "job: people2\n")
    assert path.read_bytes() == b"job: people2\n"
    assert (tmp_path / "jobs" / "people.yaml.bak").read_bytes() == b"job: people\n"
    assert sorted(p.name for p in path.parent.iterdir()) == [
        ".d365-history",
        "people.yaml",
        "people.yaml.bak",
    ]


def test_atomic_write_uses_lf_and_cleans_up(on_windows, monkeypatch, no_sleep, tmp_path):
    path = tmp_path / "profiles.yaml"
    oscompat.atomic_write_text(path, "a: 1\nb: é\n")
    assert path.read_bytes() == "a: 1\nb: é\n".encode()
    flaky(monkeypatch, os, "replace", 99)
    with pytest.raises(PermissionError):
        oscompat.atomic_write_text(path, "c: 3\n")
    assert [p.name for p in tmp_path.iterdir()] == ["profiles.yaml"]


def test_settings_and_profiles_use_the_atomic_writer(on_windows, monkeypatch, no_sleep, home):
    from d365tool.config import Profile, load_profiles, save_profiles

    flaky(monkeypatch, os, "replace", 1)
    save_profiles({"dev": Profile(url="https://x.crm.dynamics.com")})
    assert "dev" in load_profiles()
    assert b"\r" not in (home / "profiles.yaml").read_bytes()


def test_remove_tree_clears_read_only_files(on_windows, monkeypatch, tmp_path):
    run = tmp_path / "logs" / "job" / "7"
    run.mkdir(parents=True)
    (run / "run.log").write_text("x", encoding="utf-8")
    (run / "report.json").write_text("{}", encoding="utf-8")
    real_unlink = os.unlink
    chmods: list[str] = []
    readonly = {"run.log"}

    def unlink(path, *, dir_fd=None):
        if os.path.basename(path) in readonly:
            raise PermissionError(13, "Access is denied")
        return real_unlink(path, dir_fd=dir_fd)

    def chmod(path, mode, **kw):
        chmods.append(os.path.basename(path))
        readonly.discard(os.path.basename(path))

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "chmod", chmod)
    assert oscompat.remove_tree(run)
    assert not run.exists() and chmods == ["run.log"]


def test_remove_tree_retries_then_reports_failure(on_windows, monkeypatch, no_sleep, tmp_path):
    run = tmp_path / "r"
    run.mkdir()
    (run / "job.sqlite").write_bytes(b"x")
    calls = flaky(monkeypatch, shutil, "rmtree", 99)
    assert oscompat.remove_tree(run) is False
    assert run.exists() and calls["n"] == len(oscompat.RETRY_DELAYS) + 1
    monkeypatch.undo()
    assert oscompat.remove_tree(run) and not run.exists()
    assert oscompat.remove_tree(run)  # already gone


def _old_run(store, folder):
    rid = store.start_run("job", "x")
    store.finish_run(rid, "ok", detail=json.dumps({"log_dir": str(folder)}))
    with store.tx() as c:
        c.execute("UPDATE runs SET started_at=? WHERE id=?", (time.time() - 100 * 86400, rid))
    return rid


def test_prune_keeps_runs_whose_folder_is_still_open(monkeypatch, tmp_path):
    from d365tool.cli import runs
    from d365tool.store import Store

    locked, free = tmp_path / "locked", tmp_path / "free"
    locked.mkdir()
    free.mkdir()
    with Store(tmp_path / "s.sqlite") as store:
        keep, gone = _old_run(store, locked), _old_run(store, free)
        real = runs.remove_tree
        monkeypatch.setattr(runs, "remove_tree", lambda f: False if f == locked else real(f))
        assert runs.prune_store(store, time.time() - 30 * 86400, dry_run=False) == (1, 1)
        assert store.get_run(keep) is not None and store.get_run(gone) is None
        assert locked.exists() and not free.exists()


def test_staging_database_is_closed_when_the_report_cannot_be_written(monkeypatch, tmp_path):
    from test_win_paths import _job_run

    from d365tool.jobs import runner as runner_mod

    opened: list[sqlite3.Connection] = []
    real_connect = runner_mod.connect

    def connect(path):
        con = real_connect(path)
        opened.append(con)
        return con

    def fail(self, rep):
        raise OSError("disk full")

    monkeypatch.setattr(runner_mod, "connect", connect)
    monkeypatch.setattr(runner_mod.JobRunner, "_write_outputs", fail)
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.csv").write_text("id\n1\n", encoding="utf-8")
    with pytest.raises(OSError, match="disk full"):
        _job_run(tmp_path, "job: j\nsources:\n  a: {type: csv, path: a.csv}\n")
    assert opened
    for con in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            con.execute("SELECT 1")
    log_dir = next((tmp_path / "logs").glob("j/*"))
    assert oscompat.remove_tree(log_dir)
