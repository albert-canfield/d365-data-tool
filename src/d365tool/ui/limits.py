"""Time limits for UI requests, so none hangs: calls to Dataverse, F&O, Business Central
or the TDS endpoint answer with a clear message when the service is slow, and every page
(GET) gives up after PAGE_SECONDS."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import BaseRoute, Route

REMOTE_SECONDS = 60.0
QUERY_SECONDS = 180.0
PAGE_SECONDS = 120.0

log = logging.getLogger("d365tool.ui")


class RemoteTimeout(ValueError):
    """A service the UI called did not answer in time (shown to the user as is)."""


async def remote[T](
    aw: Awaitable[T], what: str = "The environment", seconds: float | None = None
) -> T:
    """Await a call to Dataverse / F&O / Business Central, giving up after `seconds`
    (REMOTE_SECONDS by default)."""
    seconds = REMOTE_SECONDS if seconds is None else seconds
    try:
        return await asyncio.wait_for(aw, seconds)
    except TimeoutError:
        raise RemoteTimeout(
            f"{what} did not answer within {round(seconds)} s. It may be busy or "
            "unreachable; try again in a moment."
        ) from None


def page_deadline(
    routes: list[BaseRoute], seconds: float = PAGE_SECONDS, skip: tuple[str, ...] = ()
) -> list[BaseRoute]:
    """The routes with a time limit on GET requests (a page or fragment that takes longer
    answers 504 with a message instead of hanging). Paths starting with `skip` keep none."""
    out: list[BaseRoute] = []
    for r in routes:
        if isinstance(r, Route) and "GET" in (r.methods or ()) and not r.path.startswith(skip):
            r = Route(
                r.path, _limited(r.endpoint, seconds), methods=list(r.methods or ()), name=r.name
            )
        out.append(r)
    return out


def _limited(endpoint: Callable[[Request], Any], seconds: float) -> Callable[[Request], Any]:
    async def wrapper(request: Request) -> Response:
        if request.method not in ("GET", "HEAD"):
            return await endpoint(request)
        try:
            return await asyncio.wait_for(endpoint(request), seconds)
        except TimeoutError:
            log.warning("gave up on %s after %.0f s", request.url.path, seconds)
            msg = (
                f"This page took longer than {round(seconds)} s, so it was stopped. "
                "The environment or a file it needs may be slow to answer; try again."
            )
            if request.headers.get("hx-request"):
                return HTMLResponse(f'<div class="msg err" role="alert">{msg}</div>')
            return HTMLResponse(
                f"<!doctype html><title>Timed out</title><p>504: {msg}</p>", status_code=504
            )

    wrapper.__name__ = getattr(endpoint, "__name__", "endpoint")
    wrapper.__doc__ = getattr(endpoint, "__doc__", None)
    return wrapper
