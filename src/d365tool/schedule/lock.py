"""Lock file that stops two scheduled runs of the same job set from overlapping."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from d365tool.oscompat import FileLock, pid_alive


class LockHeld(Exception):
    pass


def _alive(pid: int) -> bool:
    return pid_alive(pid)


class RunLock:
    """Exclusive lock via O_EXCL file creation. Stale locks (dead pid or too old) are taken over.

    The holder also keeps an operating-system lock on a `.held` file next to it while it
    runs, so a run that is still going is never taken over however long it takes (the age
    rule is only for a lock file whose pid now belongs to another process)."""

    def __init__(self, path: Path, max_age: float = 12 * 3600):
        self.path = path
        self.max_age = max_age
        self._held = False
        self._os = FileLock(path.with_name(path.name + ".held"))

    def _stale(self) -> bool:
        try:
            info = json.loads(self.path.read_text(encoding="utf-8"))
            pid, started = int(info["pid"]), float(info["started"])
        except (OSError, ValueError, KeyError, TypeError):
            return True
        return time.time() - started > self.max_age or not _alive(pid)

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self._os.acquire(str(os.getpid())):
            raise LockHeld(f"another run holds {self.path} (pid {self._os.note() or '?'})")
        try:
            self._acquire()
        except BaseException:
            self._os.release()
            raise

    def _acquire(self) -> None:
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._stale():
                    self.path.unlink(missing_ok=True)
                    continue
                raise LockHeld(f"another run holds {self.path}") from None
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"pid": os.getpid(), "started": time.time()}, fh)
            self._held = True
            return
        raise LockHeld(f"could not take {self.path}")

    def release(self) -> None:
        if self._held:
            self.path.unlink(missing_ok=True)
            self._held = False
        self._os.release()

    def __enter__(self) -> RunLock:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
