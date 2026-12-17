"""Helpers for clean-up work that must finish even when the task running it is cancelled,
and for stopping a run gracefully on SIGTERM."""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

# Seconds a run gets to stop at its next gate after SIGTERM before it is cancelled.
STOP_GRACE_S = 60.0


async def finish[T](aw: Awaitable[T]) -> T:
    """Await `aw` to the end even if this task is cancelled meanwhile (once or many times:
    a second Ctrl+C, a shutdown); a cancellation is raised again once `aw` has finished."""
    fut = asyncio.ensure_future(aw)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(fut)
        except asyncio.CancelledError:
            if not fut.done():
                cancelled = True
                continue
            if fut.cancelled():
                raise
            # `fut` failed or finished as the cancellation came in.
            cancelled = True
            result = fut.result()
        break
    if cancelled:
        raise asyncio.CancelledError
    return result


@contextmanager
def stop_on_terminate(
    request_stop: Callable[[str], None], grace: float = STOP_GRACE_S
) -> Iterator[None]:
    """Inside a running task: SIGTERM asks for a graceful stop (`request_stop`, which stops
    the run at its next gate) and cancels the task if it is still running `grace` seconds
    later; a second SIGTERM cancels it at once. A cancelled run ends interrupted (resumable)
    with its logs closed and business logic switched back on."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    count = 0
    timer: asyncio.TimerHandle | None = None

    def on_term() -> None:
        nonlocal count, timer
        count += 1
        if count == 1:
            request_stop("SIGTERM")
            if task is not None:
                timer = loop.call_later(grace, task.cancel)
        elif task is not None:
            task.cancel()

    if not hasattr(signal, "SIGTERM"):
        yield
        return
    prev: Any = None
    native = True
    try:
        loop.add_signal_handler(signal.SIGTERM, on_term)
    except (NotImplementedError, RuntimeError, ValueError):
        native = False
        try:
            prev = signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(on_term))
        except ValueError:  # not the main thread
            prev = False
    try:
        yield
    finally:
        if timer is not None:
            timer.cancel()
        if native:
            loop.remove_signal_handler(signal.SIGTERM)
        elif prev is not False:
            signal.signal(signal.SIGTERM, prev)


async def stoppable[T](
    run: Callable[[], Awaitable[T]],
    request_stop: Callable[[str], None],
    interrupted: Callable[[], T | None],
    *,
    grace: float = STOP_GRACE_S,
) -> T:
    """Await `run()` with SIGTERM handling (`stop_on_terminate`). When SIGTERM cancelled the
    run, `interrupted()` supplies the result (the report of the run that ended interrupted);
    without a result, or for any other cancellation (Ctrl+C), the cancellation is raised."""
    asked = False

    def stop(why: str) -> None:
        nonlocal asked
        asked = True
        request_stop(why)

    with stop_on_terminate(stop, grace):
        try:
            return await run()
        except asyncio.CancelledError:
            result = interrupted() if asked else None
            if result is None:
                raise
            return result
