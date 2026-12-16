from __future__ import annotations

import json
import os
import time

import pytest

from d365tool.schedule.lock import LockHeld, RunLock


def test_lock_excludes_second_holder(tmp_path):
    p = tmp_path / "x.lock"
    with RunLock(p):
        with pytest.raises(LockHeld):
            RunLock(p).acquire()
    assert not p.exists()
    RunLock(p).acquire()


def test_stale_lock_old_is_taken_over(tmp_path):
    p = tmp_path / "x.lock"
    p.write_text(json.dumps({"pid": os.getpid(), "started": time.time() - 99999}))
    with RunLock(p, max_age=60):
        assert json.loads(p.read_text())["pid"] == os.getpid()


def test_corrupt_lock_is_taken_over(tmp_path):
    p = tmp_path / "x.lock"
    p.write_text("not json")
    with RunLock(p):
        pass


@pytest.mark.skipif(os.name == "nt", reason="pid probing is POSIX only")
def test_dead_pid_is_taken_over(tmp_path):
    p = tmp_path / "x.lock"
    p.write_text(json.dumps({"pid": 2**22 + 12345, "started": time.time()}))
    with RunLock(p):
        pass


def test_a_live_run_is_not_taken_over_however_old(tmp_path):
    """A scheduled run still going after `max_age` keeps its lock: the next one is skipped
    instead of running alongside it."""
    import subprocess
    import sys

    p = tmp_path / "nightly.lock"
    code = (
        "import time\n"
        "from pathlib import Path\n"
        "from d365tool.schedule.lock import RunLock\n"
        f"RunLock(Path({str(p)!r})).acquire()\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "held"
        with pytest.raises(LockHeld):
            RunLock(p, max_age=0).acquire()
    finally:
        child.kill()
        child.wait()
        if child.stdout:
            child.stdout.close()
    with RunLock(p, max_age=0):
        pass
