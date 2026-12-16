"""Queries run from the UI as stoppable background tasks.

Each runs in its own thread and event loop; Stop cancels the asyncio task there, so no
further Dataverse requests are sent. A query whose page stops polling (tab closed, network
gone) is cancelled too."""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from d365tool.query_runner import QueryProgress

IDLE_SECONDS = 20.0
KEEP = 30


@dataclass
class QueryTask:
    id: str
    kind: str  # sql / fetch
    progress: QueryProgress = field(default_factory=QueryProgress)
    started: float = field(default_factory=time.monotonic)
    last_seen: float = field(default_factory=time.monotonic)
    status: str = "running"  # running / done / error / stopped
    result: Any = None
    error: BaseException | None = None
    stop_reason: str = ""
    finished: float | None = None
    ctx: dict[str, Any] = field(default_factory=dict)
    _loop: asyncio.AbstractEventLoop | None = None
    _task: asyncio.Task[Any] | None = None
    _thread: threading.Thread | None = None
    _ready: threading.Event = field(default_factory=threading.Event)

    @property
    def done(self) -> bool:
        return self.status != "running"

    @property
    def elapsed(self) -> float:
        return (self.finished or time.monotonic()) - self.started

    def wait(self, timeout: float = 10) -> None:
        if self._thread is not None:
            self._thread.join(timeout)


class QueryTasks:
    def __init__(self, idle_seconds: float = IDLE_SECONDS) -> None:
        self._tasks: dict[str, QueryTask] = {}
        self._lock = threading.Lock()
        self.idle_seconds = idle_seconds

    def get(self, task_id: str) -> QueryTask | None:
        t = self._tasks.get(task_id)
        if t is not None:
            t.last_seen = time.monotonic()
        return t

    def running(self) -> int:
        return sum(1 for t in list(self._tasks.values()) if not t.done)

    def start(
        self,
        kind: str,
        work: Callable[[QueryProgress], Awaitable[Any]],
        ctx: dict[str, Any] | None = None,
    ) -> QueryTask:
        t = QueryTask(secrets.token_hex(8), kind, ctx=ctx or {})

        def target() -> None:
            loop = asyncio.new_event_loop()
            t._loop = loop
            try:
                t._task = loop.create_task(work(t.progress))
                t._ready.set()
                loop.call_later(1.0, self._watch, t)
                t.result = loop.run_until_complete(t._task)
                t.status = "done"
            except asyncio.CancelledError:
                t.status = "stopped"
            except BaseException as e:  # noqa: BLE001 - reported to the page
                t.error = e
                t.status = "error"
            finally:
                t._ready.set()
                t.finished = time.monotonic()
                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.close()

        t._thread = threading.Thread(target=target, name=f"query-{t.id}", daemon=True)
        with self._lock:
            self._tasks[t.id] = t
            for old in [x for x in self._tasks.values() if x.done][:-KEEP]:
                self._tasks.pop(old.id, None)
        t._thread.start()
        t._ready.wait(5)
        return t

    def cancel(self, task_id: str, reason: str = "stopped") -> QueryTask | None:
        """Stop a running query; safe to call again or after it finished."""
        t = self._tasks.get(task_id)
        if t is None:
            return None
        if not t.done and t._loop is not None and t._task is not None:
            if not t.stop_reason:
                t.stop_reason = reason
            try:
                t._loop.call_soon_threadsafe(t._task.cancel)
            except RuntimeError:  # the loop just closed: it finished meanwhile
                pass
            t.wait(10)
        return t

    def _watch(self, t: QueryTask) -> None:
        if t.done or t._loop is None or t._task is None or t._task.done():
            return
        if time.monotonic() - t.last_seen > self.idle_seconds:
            t.stop_reason = "the page stopped asking for it"
            t._task.cancel()
            return
        t._loop.call_later(1.0, self._watch, t)
