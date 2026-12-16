"""Request timing and an event-loop watchdog, so a slow or frozen UI shows up in the log.

Every request is logged at debug level with its time; one that takes longer than
SLOW_SECONDS is logged as a warning. A watchdog thread notices when the event loop has not
run for BLOCKED_SECONDS (something in a handler is blocking it) and logs the requests in
flight and where the loop thread is stuck, once per stall.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import sys
import threading
import time
import traceback
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

SLOW_SECONDS = 2.0
BLOCKED_SECONDS = 2.0
HEARTBEAT_SECONDS = 0.25

log = logging.getLogger("d365tool.ui.timing")


class RequestTiming:
    def __init__(self, app: ASGIApp, slow: float = SLOW_SECONDS) -> None:
        self.app = app
        self.slow = slow

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        what = f"{scope['method']} {scope['path']}"
        start = time.perf_counter()
        rid = WATCHDOG.begin(asyncio.get_running_loop(), what)
        status = 0

        async def timed_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        finally:
            WATCHDOG.end(rid)
            took = time.perf_counter() - start
            if took > self.slow:
                log.warning("slow request: %s took %.1f s (status %s)", what, took, status)
            else:
                log.debug("%s %s %.0f ms", what, status, took * 1000)


class LoopWatchdog:
    """The event loop records a heartbeat; a thread warns when it stops while requests are
    in flight (a handler is blocking the loop). The thread sleeps while nothing is in flight."""

    def __init__(self) -> None:
        self.inflight: dict[int, tuple[str, float]] = {}
        self.beat = time.monotonic()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.loop_thread = 0
        self._ids = itertools.count(1)
        self._busy = threading.Event()
        self._pace = threading.Event()  # never set: a sleep that tests can't patch away
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def begin(self, loop: asyncio.AbstractEventLoop, what: str) -> int:
        if loop is not self.loop:
            self.loop = loop
            self.loop_thread = threading.get_ident()
            self.beat = time.monotonic()
            loop.call_soon(self._tick, loop)
        rid = next(self._ids)
        self.inflight[rid] = (what, time.perf_counter())
        self._busy.set()
        if self._thread is None:
            with self._lock:
                if self._thread is None:
                    self._thread = threading.Thread(
                        target=self._watch, name="ui-watchdog", daemon=True
                    )
                    self._thread.start()
        return rid

    def end(self, rid: int) -> None:
        self.inflight.pop(rid, None)

    def _tick(self, loop: asyncio.AbstractEventLoop) -> None:
        if loop is self.loop and not loop.is_closed():
            self.beat = time.monotonic()
            loop.call_later(HEARTBEAT_SECONDS, self._tick, loop)

    def _watch(self) -> None:
        worst = 0.0
        while True:
            self._busy.wait()
            self._pace.wait(HEARTBEAT_SECONDS)
            if not self.inflight:
                self._busy.clear()
                if self.inflight:
                    self._busy.set()
            stalled = time.monotonic() - self.beat if self.inflight else 0.0
            if stalled >= BLOCKED_SECONDS:
                if not worst:
                    log.warning(
                        "UI event loop blocked for %.1f s; requests in flight: %s; "
                        "loop thread at:\n%s",
                        stalled,
                        self._describe_inflight(),
                        self._loop_stack(),
                    )
                worst = stalled
            elif worst:
                log.warning("UI event loop running again after %.1f s", worst)
                worst = 0.0

    def _describe_inflight(self) -> str:
        now = time.perf_counter()
        items = list(self.inflight.values())
        return ", ".join(f"{w} ({now - t:.1f} s)" for w, t in items) or "none"

    def _loop_stack(self) -> str:
        frame: Any = sys._current_frames().get(self.loop_thread)
        if frame is None:
            return "  (unknown)"
        return "".join(traceback.format_stack(frame, limit=12))


WATCHDOG = LoopWatchdog()
