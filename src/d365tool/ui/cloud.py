"""Cloud-only files (iCloud "Optimise Mac storage", OneDrive Files On-Demand).

Reading such a file blocks until the provider has downloaded it, which can take minutes. The
UI never does that: it asks for the download and answers with a "still downloading" page or
fragment that retries by itself until the file is here (or a time limit passes).
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from d365tool.oscompat import is_dataless, request_download

if TYPE_CHECKING:
    from d365tool.ui.app import UI

RETRY_SECONDS = 3
GIVE_UP_SECONDS = 180
MAX_TOKENS = 500
PROVIDER = "iCloud" if sys.platform == "darwin" else "the cloud"
WAIT_HEADER = "x-cloud-wait"


class StillDownloading(HTTPException):
    """A file the request needs is cloud-only; its download has been requested."""

    def __init__(self, path: Path) -> None:
        self.path = path
        super().__init__(503, f"{path.name} is still downloading from {PROVIDER}.")


def ensure_local(path: Path) -> None:
    """Raise StillDownloading (after asking for the download) when `path` is cloud-only."""
    if is_dataless(path):
        request_download(path)
        raise StillDownloading(path)


def ensure_editable(path: Path) -> None:
    """Like `ensure_local` for a job or flow file that is about to be edited: its version
    history (read and written on every save) must be here too."""
    from d365tool.jobs.history import FileHistory

    ensure_local(path)
    fh = FileHistory(path)
    for p in (fh.dir, fh.index_path):
        if is_dataless(p):
            request_download(p)
            raise StillDownloading(path)


def cloud_inputs(job: Any, base: Path) -> list[Path]:
    """Local files a job's sources read that are cloud-only (their download is requested)."""
    from d365tool.oscompat import user_path

    out = []
    for src in (getattr(job, "sources", None) or {}).values():
        path = getattr(src, "path", None)
        if not isinstance(path, str) or not path or "://" in path:
            continue
        if getattr(src, "connection", None):
            continue
        p = user_path(path, base)
        if is_dataless(p):
            request_download(p)
            out.append(p)
    return out


_lock = threading.Lock()
_pending: dict[str, tuple[str, float]] = {}


def _token_for(path: Path) -> str:
    """A token for the status poll of `path`; the time limit starts again from now."""
    now = time.monotonic()
    with _lock:
        for t, (p, _) in _pending.items():
            if p == os.fspath(path):
                _pending[t] = (p, now)
                return t
        if len(_pending) >= MAX_TOKENS:
            _pending.clear()
        t = secrets.token_urlsafe(12)
        _pending[t] = (os.fspath(path), now)
        return t


def waiting_response(ui: UI, request: Request, exc: StillDownloading) -> Response:
    """The page (or htmx fragment) shown while a file downloads; it retries by itself."""
    token = _token_for(exc.path)
    tries = _int(request.headers.get(WAIT_HEADER))
    fragment = bool(request.headers.get("hx-request"))
    gave_up = tries * RETRY_SECONDS >= GIVE_UP_SECONDS
    ctx = {
        "name": exc.path.name,
        "provider": PROVIDER,
        "token": token,
        "retry": RETRY_SECONDS,
        "gave_up": gave_up,
        "next_try": tries + 1,
        # Only a GET can be repeated safely; a form post waits for the user to send it again.
        "replay": request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if request.method == "GET"
        else None,
    }
    if request.url.path.startswith("/api/") or "application/json" in request.headers.get(
        "accept", ""
    ):
        return JSONResponse({"ok": False, "error": exc.detail, "downloading": True}, 503)
    if fragment:
        return ui.render(request, "_cloud_wait.html", **ctx)
    return ui.render(request, "cloud_wait.html", status=503, **ctx)


async def cloud_status(request: Request) -> Response:
    """Polled by the full "still downloading" page: reloads it once the file is here."""
    with _lock:
        hit = _pending.get(request.path_params["token"])
    if hit is None:
        return Response("Reload the page to try again.", media_type="text/plain")
    path, since = hit
    if not is_dataless(path):
        return Response("Downloaded.", headers={"HX-Refresh": "true"}, media_type="text/plain")
    request_download(path)
    if time.monotonic() - since > GIVE_UP_SECONDS:
        # 286 tells htmx to stop polling.
        return Response(
            f"Still not downloaded. Check that {PROVIDER} is syncing, then reload the page.",
            status_code=286,
            media_type="text/plain",
        )
    return Response(
        f"Waiting for {PROVIDER}… ({round(time.monotonic() - since)} s)",
        media_type="text/plain",
    )


def routes(ui: UI) -> list[Route]:
    return [Route("/cloud/status/{token}", cloud_status)]


def _int(v: str | None) -> int:
    try:
        return max(0, int(v or 0))
    except ValueError:
        return 0


FILE_TIMEOUT = 60.0


async def off_loop[T](fn: Callable[..., T], *args: Any, timeout: float = FILE_TIMEOUT) -> T:
    """Run blocking file or database work in a worker thread so the UI stays responsive,
    giving up (with a clear message) after `timeout` seconds."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout)
    except TimeoutError as e:
        raise HTTPException(
            504,
            f"Reading files took longer than {round(timeout)} s. If the folder is in "
            f"{PROVIDER}, it may still be downloading; try again in a moment.",
        ) from e
