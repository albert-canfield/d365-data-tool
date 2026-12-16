"""Helpers for clean-up work that must finish even when the task running it is cancelled."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable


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
