"""Incident trace hooks for the HTTP clients and the write engine.

A job run installs its journal (`d365tool.jobs.journal.Journal`) with `use(...)`; code
running inside the run (in the same task, its child tasks and threads started with
`asyncio.to_thread`) then reports retries, failed requests, write batches and what it is
waiting on with `record` and `waiting`. Outside a run these are no-ops.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Protocol

import httpx


class Sink(Protocol):
    def record(self, kind: str, **fields: Any) -> None: ...

    def wait_begin(self, what: str) -> int: ...

    def wait_end(self, token: int) -> None: ...


_sink: ContextVar[Sink | None] = ContextVar("d365_trace_sink", default=None)

# Response headers that identify a request to Microsoft support.
REQUEST_ID_HEADERS = ("x-ms-service-request-id", "request-id", "req_id", "x-ms-request-id")


def current() -> Sink | None:
    return _sink.get()


@contextmanager
def use(sink: Sink | None) -> Iterator[None]:
    token = _sink.set(sink)
    try:
        yield
    finally:
        _sink.reset(token)


def record(kind: str, **fields: Any) -> None:
    sink = _sink.get()
    if sink is not None:
        sink.record(kind, **fields)


@contextmanager
def waiting(what: str) -> Iterator[None]:
    """Mark `what` (a request, a retry wait) as outstanding for the stall watchdog."""
    sink = _sink.get()
    if sink is None:
        yield
        return
    token = sink.wait_begin(what)
    try:
        yield
    finally:
        sink.wait_end(token)


def request_id(resp: httpx.Response | None) -> str | None:
    """The service's id of a request (what Microsoft support asks for), if it sent one."""
    if resp is None:
        return None
    for h in REQUEST_ID_HEADERS:
        v = resp.headers.get(h)
        if v:
            return v
    return None


def short_path(path: str, limit: int = 120) -> str:
    """A request path for logs: no query string (FetchXML can be long), at most `limit`."""
    p = str(path).split("?", 1)[0]
    if "/api/data/" in p:
        p = p.split("/api/data/", 1)[1].split("/", 1)[-1]
    return p if len(p) <= limit else p[: limit - 3] + "..."
