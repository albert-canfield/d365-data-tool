"""Store robustness with real SQLite files: newer schemas, locks, damage, full or read-only
disks, migrations and the app version stamp."""

from __future__ import annotations

import hashlib
import multiprocessing
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

from d365tool.store import (
    SCHEMA_VERSION,
    Store,
    StoreError,
    StoreLocked,
    StoreTooNew,
    StoreUnavailable,
    inspect_store,
    notices,
)
from d365tool.store import db as dbmod
from d365tool.store.errors import RELEASES_URL


@pytest.fixture(autouse=True)
def _fresh_notices():
    notices.reset()
    yield
    notices.reset()


def _digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _newer_store(path: Path, version: int = SCHEMA_VERSION + 2, by: str = "9.1.0") -> None:
    with Store(path) as s:
        s.conn.execute("UPDATE schema_version SET version=?", (version,))
        s.kv_set(dbmod.KV_NEWEST_APP, by)
        s.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


# newer store


def test_newer_store_is_refused_and_left_untouched(tmp_path):
    path = tmp_path / "dev.sqlite"
    _newer_store(path)
    before = _digest(path)
    with pytest.raises(StoreTooNew) as ei:
        Store(path)
    e = ei.value
    assert isinstance(e, StoreError) and isinstance(e, RuntimeError)
    assert (e.found, e.supported, e.saved_by) == (SCHEMA_VERSION + 2, SCHEMA_VERSION, "9.1.0")
    assert e.path == path
    msg = str(e)
    assert "\n" not in msg and RELEASES_URL in msg and "untouched" in msg
    assert f"v{SCHEMA_VERSION + 2}" in msg and "9.1.0" in msg
    assert "newer version of D365 Data Tools" in e.detail
    assert _digest(path) == before
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == (
        SCHEMA_VERSION + 2
    )
    stamps = dict(conn.execute("SELECT key, value FROM kv WHERE key LIKE 'app.%'").fetchall())
    conn.close()
    assert stamps[dbmod.KV_NEWEST_APP] == "9.1.0"


def test_inspect_store_reads_without_writing(tmp_path):
    path = tmp_path / "dev.sqlite"
    with Store(path):
        pass
    info = inspect_store(path)
    assert info["schema"] == SCHEMA_VERSION and info["last_app"] == dbmod.APP_VERSION
    assert inspect_store(tmp_path / "missing.sqlite") is None
    _newer_store(path)
    before = _digest(path)
    with pytest.raises(StoreTooNew):
        inspect_store(path)
    assert _digest(path) == before


# locks


def test_locked_store_gives_a_clear_error(tmp_path):
    path = tmp_path / "dev.sqlite"
    holder = Store(path)
    other = Store(path, busy_timeout=0.2)
    holder.conn.execute("BEGIN IMMEDIATE")
    try:
        t0 = time.monotonic()
        with pytest.raises(StoreLocked) as ei:
            other.kv_set("k", "v")
        assert time.monotonic() - t0 < 10
        assert isinstance(ei.value, sqlite3.OperationalError)
        assert "another D365 Data Tools process" in str(ei.value)
        assert other.kv_get("k") is None  # reads still work under WAL
    finally:
        holder.conn.execute("ROLLBACK")
    other.kv_set("k", "v")  # free again
    assert holder.kv_get("k") == "v"
    holder.close()
    other.close()


def test_waits_for_a_short_lock_instead_of_failing(tmp_path):
    path = tmp_path / "dev.sqlite"
    with Store(path):
        pass
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    other = Store(path, busy_timeout=5)
    holder.execute("BEGIN IMMEDIATE")
    threading.Timer(0.3, lambda: holder.execute("COMMIT")).start()
    other.kv_set("k", "v")
    assert other.kv_get("k") == "v"
    holder.close()
    other.close()


def test_open_while_another_process_migrates_waits_then_finds_it_done(tmp_path):
    path = tmp_path / "dev.sqlite"
    with Store(path) as s:
        s.conn.execute("UPDATE schema_version SET version=?", (SCHEMA_VERSION - 1,))
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    with pytest.raises(StoreLocked):
        Store(path, busy_timeout=0.2)
    holder.execute("ROLLBACK")
    holder.close()
    with Store(path) as s:
        assert s.schema_version() == SCHEMA_VERSION


# damaged files


def test_damaged_store_is_moved_aside_and_a_fresh_one_started(tmp_path):
    path = tmp_path / "dev.sqlite"
    path.write_bytes(b"this is not a database " * 200)
    with Store(path) as s:
        assert s.schema_version() == SCHEMA_VERSION
        moved = s.recovered_from
        assert moved is not None and moved.parent == tmp_path
        assert moved.name.startswith("dev.corrupt-") and moved.suffix == ".sqlite"
        assert moved.read_bytes().startswith(b"this is not a database")
        s.kv_set("k", "v")
    got = notices.take()
    assert len(got) == 1 and moved.name in got[0].text and "fresh" in got[0].text
    with Store(path) as s:  # healthy now: nothing moved, no second notice
        assert s.recovered_from is None and s.kv_get("k") == "v"
    assert notices.take() == []


def test_damaged_store_without_recovery_raises(tmp_path):
    path = tmp_path / "dev.sqlite"
    path.write_bytes(b"garbage" * 1000)
    with pytest.raises(sqlite3.DatabaseError):
        Store(path, recover=False)
    assert path.read_bytes().startswith(b"garbage")


def test_corrupt_name_never_overwrites(tmp_path):
    path = tmp_path / "dev.sqlite"
    first = dbmod.corrupt_name(path, when=0)
    first.write_bytes(b"x")
    second = dbmod.corrupt_name(path, when=0)
    assert second != first and second.name.endswith("-2.sqlite")


# disk full / read-only


def test_disk_full_gives_a_clear_error(tmp_path):
    path = tmp_path / "dev.sqlite"
    with Store(path) as s:
        pages = s.conn.execute("PRAGMA page_count").fetchone()[0]
        s.conn.execute(f"PRAGMA max_page_count={pages + 1}")
        with pytest.raises(StoreUnavailable) as ei:
            s.kv_set("big", "x" * 200_000)
        assert "disk is full" in str(ei.value)
        assert s.kv_get("big") is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_read_only_folder_gives_a_clear_error(tmp_path):
    folder = tmp_path / "ro"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        with pytest.raises(StoreUnavailable) as ei:
            Store(folder / "dev.sqlite")
        assert "read-only" in str(ei.value)
    finally:
        folder.chmod(0o700)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_read_only_file_gives_a_clear_error_on_write(tmp_path):
    path = tmp_path / "dev.sqlite"
    with Store(path):
        pass
    for p in tmp_path.iterdir():
        p.chmod(0o400)
    try:
        with pytest.raises(StoreUnavailable):
            with Store(path) as s:
                s.kv_set("k", "v")
    finally:
        for p in tmp_path.iterdir():
            p.chmod(0o600)


# migrations


def test_migrations_rerun_safely(tmp_path):
    path = tmp_path / "dev.sqlite"
    with Store(path) as s:
        s.kv_set("keep", "me")
        s.conn.execute("UPDATE schema_version SET version=3")
    with Store(path) as s:  # 4.. re-applied over tables and columns that already exist
        assert s.schema_version() == SCHEMA_VERSION
        assert s.kv_get("keep") == "me"
        assert s.conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 1


def test_failed_migration_rolls_back_completely(tmp_path, monkeypatch):
    path = tmp_path / "dev.sqlite"
    with Store(path):
        pass
    bad = "CREATE TABLE half_done (x INTEGER); INSERT INTO no_such_table VALUES (1)"
    monkeypatch.setattr(dbmod, "MIGRATIONS", [*dbmod.MIGRATIONS, bad])
    monkeypatch.setattr(dbmod, "SCHEMA_VERSION", SCHEMA_VERSION + 1)
    with pytest.raises(sqlite3.OperationalError):
        Store(path)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == SCHEMA_VERSION
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='half_done'").fetchone()
    conn.close()


def test_concurrent_first_open_in_threads_migrates_once(tmp_path):
    path = tmp_path / "dev.sqlite"
    n = 8
    barrier = threading.Barrier(n)
    errors: list[BaseException] = []

    def open_it() -> None:
        try:
            barrier.wait(5)
            with Store(path) as s:
                s.kv_set(f"t{threading.get_ident()}", "1")
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=open_it) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT version FROM schema_version").fetchall() == [(SCHEMA_VERSION,)]
    assert conn.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 't%'").fetchone()[0] == n
    conn.close()


def _open_in_process(path: str, start_at: float) -> None:
    from d365tool.store import Store as S

    time.sleep(max(0.0, start_at - time.time()))
    with S(path) as s:
        s.kv_set(f"p{os.getpid()}", "1")


def test_concurrent_first_open_in_processes_migrates_once(tmp_path):
    path = tmp_path / "dev.sqlite"
    ctx = multiprocessing.get_context("spawn")
    start_at = time.time() + 3.0
    procs = [ctx.Process(target=_open_in_process, args=(str(path), start_at)) for _ in range(3)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    assert [p.exitcode for p in procs] == [0, 0, 0]
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT version FROM schema_version").fetchall() == [(SCHEMA_VERSION,)]
    assert conn.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 'p%'").fetchone()[0] == 3
    conn.close()


# app version stamp


def test_store_records_the_app_version(tmp_path, monkeypatch):
    path = tmp_path / "dev.sqlite"
    monkeypatch.setattr(dbmod, "APP_VERSION", "0.3.0")
    with Store(path) as s:
        assert s.kv_get(dbmod.KV_LAST_APP) == "0.3.0"
        assert s.kv_get(dbmod.KV_NEWEST_APP) == "0.3.0"
        assert s.newer_app is None
    monkeypatch.setattr(dbmod, "APP_VERSION", "0.4.0")
    with Store(path) as s:
        assert s.kv_get(dbmod.KV_NEWEST_APP) == "0.4.0"
    assert notices.take() == []


def test_older_app_warns_but_opens_a_store_a_newer_app_used(tmp_path, monkeypatch):
    path = tmp_path / "dev.sqlite"
    monkeypatch.setattr(dbmod, "APP_VERSION", "0.5.0")
    with Store(path):
        pass
    monkeypatch.setattr(dbmod, "APP_VERSION", "0.4.2")
    with Store(path) as s:
        assert s.newer_app == "0.5.0"
        s.kv_set("works", "yes")
        assert s.kv_get(dbmod.KV_LAST_APP) == "0.4.2"
        assert s.kv_get(dbmod.KV_NEWEST_APP) == "0.5.0"
    got = notices.take()
    assert len(got) == 1 and "0.5.0" in got[0].text and "0.4.2" in got[0].text
    assert got[0].key == f"{notices.NEWER_APP}0.5.0:{path}"
    with Store(path):  # once per process
        pass
    assert notices.take() == []


def test_version_stamp_never_blocks_opening(tmp_path, monkeypatch):
    path = tmp_path / "dev.sqlite"
    with Store(path):
        pass
    monkeypatch.setattr(dbmod, "APP_VERSION", "0.9.0")
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        t0 = time.monotonic()
        with Store(path, busy_timeout=5) as s:  # stamp skipped, open succeeds
            assert s.schema_version() == SCHEMA_VERSION
        assert time.monotonic() - t0 < 3
    finally:
        holder.execute("ROLLBACK")
        holder.close()
