"""App-wide error handling for the web UI.

`ErrorMiddleware` wraps the whole app. An unhandled exception is logged with its full
traceback under a short error id, and the browser gets a friendly page (or, for an htmx
request, a toast) with that id; never a traceback. Data-file problems the user can act on
(`StoreError`: saved by a newer version, busy, disk full, read-only) get their own wording
and no id. HTTPException keeps its status and message (Starlette's handler sees it first).

The middleware also shows pending store notices (a damaged file moved aside, a store last
used by a newer version) as a toast on the next full page.
"""

from __future__ import annotations

import html
import logging
import os
import re
import secrets
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from d365tool.store import notices
from d365tool.store.errors import RELEASES_URL, NewerDataError, StoreError

log = logging.getLogger("d365tool.ui")
TOAST_TARGET = "#toasts"
ERROR_ID_HEADER = "X-Error-Id"
_BODY_END = re.compile(rb"</body\s*>", re.I)


def new_error_id() -> str:
    return secrets.token_hex(4).upper()


def log_file() -> str | None:
    """The file the app logs to, when logging goes to one (the desktop app's log)."""
    for h in logging.getLogger().handlers:
        name = getattr(h, "baseFilename", None)
        if name and name != os.devnull:
            return str(name)
    return None


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request", "").lower() == "true"


def toast_fragment(text: str, kind: str = "err") -> str:
    return f'<span hidden data-toast data-toast-kind="{kind}">{html.escape(text)}</span>'


def toast_response(text: str, kind: str = "err", headers: dict[str, str] | None = None) -> Response:
    """An htmx response that leaves the page as it is and adds a toast."""
    return HTMLResponse(
        toast_fragment(text, kind),
        status_code=200,
        headers={
            "HX-Retarget": TOAST_TARGET,
            "HX-Reswap": "beforeend",
            **(headers or {}),
        },
    )


_STYLE = """
:root { color-scheme: light dark; }
body { margin: 0; min-height: 100vh; display: grid; place-items: center;
  background: var(--bg, #f5f6f8); color: var(--fg, #1b1d22);
  font: 14px/1.5 var(--font, system-ui, -apple-system, "Segoe UI", sans-serif); }
@media (prefers-color-scheme: dark) {
  body { background: var(--bg, #131417); color: var(--fg, #e7e8ec); } }
.err-card { max-width: 560px; margin: 24px; padding: 28px 32px; border-radius: 10px;
  background: var(--surface, Canvas); border: 1px solid var(--line, rgba(127,127,127,.25)); }
.err-card h1 { font-size: 19px; margin: 0 0 10px; }
.err-card p { margin: 8px 0; color: var(--fg-2, inherit); }
.err-card code { padding: 1px 5px; border-radius: 4px;
  background: var(--surface-2, rgba(127,127,127,.12));
  border: 1px solid var(--line, rgba(127,127,127,.25)); font-size: 13px; word-break: break-all; }
.err-card .muted { color: var(--muted, #687080); font-size: 13px; }
.err-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 18px; }
.err-actions a { padding: 6px 12px; border-radius: 6px; text-decoration: none; color: inherit;
  border: 1px solid var(--line-strong, rgba(127,127,127,.4));
  background: var(--surface-2, transparent); }
.err-actions a.primary { font-weight: 600; }
"""

_THEME = (
    '<script>(function(){try{var t=localStorage.getItem("d365.theme");'
    'if(t==="light"||t==="dark")document.documentElement.setAttribute("data-theme",t);'
    "}catch(e){}})();</script>"
)


def page(title: str, paragraphs: list[str], actions: list[tuple[str, str, bool]], status: int,
         headers: dict[str, str] | None = None) -> HTMLResponse:  # fmt: skip
    """A standalone page (no template, so it renders even when the app's state is broken).
    `paragraphs` are HTML; `actions` are (label, href, primary)."""
    body = "".join(f"<p>{p}</p>" for p in paragraphs)
    links = "".join(
        f'<a href="{html.escape(href)}"{" class=primary" if primary else ""}>'
        f"{html.escape(label)}</a>"
        for label, href, primary in actions
    )
    doc = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{html.escape(title)} · D365 Data Tools</title>{_THEME}"
        '<link rel="stylesheet" href="/static/app.css">'
        f"<style>{_STYLE}</style></head><body>"
        f'<main class="err-card" role="alert"><h1>{html.escape(title)}</h1>{body}'
        f'<div class="err-actions">{links}</div></main></body></html>'
    )
    return HTMLResponse(doc, status_code=status, headers=headers)


def newer_data_response(request: Request, exc: NewerDataError) -> Response:
    if is_htmx(request):
        return toast_response(exc.detail)
    by = f" (version {html.escape(exc.saved_by)})" if exc.saved_by else ""
    where = f" <code>{html.escape(str(exc.path))}</code>" if exc.path else ""
    return page(
        exc.title,
        [
            f"This data was saved by a newer version of D365 Data Tools{by} "
            f"({html.escape(exc.what)} v{exc.found}). This is version "
            f"{html.escape(exc.app_version)}, which reads up to v{exc.supported}.",
            f'Install the latest version from <a href="{RELEASES_URL}">{RELEASES_URL}</a>; '
            "your data is untouched.",
            f'<span class="muted">File:{where}</span>',
        ],
        [("Download the latest version", RELEASES_URL, True), ("Try again", "", False)],
        status=409,
    )


def store_error_response(request: Request, exc: StoreError) -> Response:
    if isinstance(exc, NewerDataError):
        return newer_data_response(request, exc)
    if is_htmx(request):
        return toast_response(exc.detail)
    return page(
        exc.title,
        [html.escape(exc.detail)],
        [("Try again", "", True), ("Home", "/", False)],
        status=503,
    )


def unexpected_response(request: Request, error_id: str) -> Response:
    where = log_file()
    hint = f"Details are in the log ({where})." if where else "Details are in the log."
    headers = {ERROR_ID_HEADER: error_id}
    if is_htmx(request):
        return toast_response(f"Something went wrong (error {error_id}). {hint}", headers=headers)
    return page(
        "Something went wrong",
        [
            "The app ran into an unexpected problem and could not show this page.",
            f"Error id <code>{error_id}</code>. {html.escape(hint)} Mention the id if you "
            "report the problem.",
        ],
        [("Try again", "", True), ("Home", "/", False)],
        status=500,
        headers=headers,
    )


def http_exception_response(request: Request, exc: HTTPException) -> Response:
    return HTMLResponse(
        f"<!doctype html><title>Error</title><p>{exc.status_code}: "
        f"{html.escape(str(exc.detail))}</p>",
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


def handle(request: Request, exc: BaseException) -> Response:
    """The response for an exception that reached the top of the app (and log it)."""
    if isinstance(exc, HTTPException):
        return http_exception_response(request, exc)
    if isinstance(exc, StoreError):
        log.warning("%s %s: %s", request.method, request.url.path, exc)
        return store_error_response(request, exc)
    error_id = new_error_id()
    log.error("error %s on %s %s", error_id, request.method, request.url.path, exc_info=exc)
    return unexpected_response(request, error_id)


def _notice_html() -> bytes:
    return "".join(toast_fragment(n.text, n.level) for n in notices.take()).encode("utf-8")


class ErrorMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        htmx = is_htmx(request)
        started = False
        held: dict[str, Any] = {}

        async def wrapped(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                if not htmx and notices.pending() and _is_html(message):
                    held["start"], held["body"] = message, []
                    return
            elif message["type"] == "http.response.body" and "start" in held:
                held["body"].append(message.get("body", b""))
                if message.get("more_body"):
                    return
                await _send_with_notices(send, held["start"], b"".join(held["body"]))
                return
            await send(message)

        try:
            await self.app(scope, receive, wrapped)
        except Exception as exc:
            if started:
                # Too late for an error page: the response is on its way.
                log.error("error after the response started on %s", request.url.path,
                          exc_info=exc)  # fmt: skip
                return
            response = handle(request, exc)
            await response(scope, receive, send)


def _is_html(message: Message) -> bool:
    for k, v in message.get("headers", []):
        if k.lower() == b"content-type":
            return v.lower().startswith(b"text/html")
    return False


async def _send_with_notices(send: Send, start: Message, body: bytes) -> None:
    extra = _notice_html()
    if extra:
        ends = list(_BODY_END.finditer(body))
        m = ends[-1] if ends else None
        body = body[: m.start()] + extra + body[m.start() :] if m else body + extra
    headers = [(k, v) for k, v in start.get("headers", []) if k.lower() != b"content-length"]
    headers.append((b"content-length", str(len(body)).encode()))
    await send({**start, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


def install(app: Any) -> None:
    """Register the error handling on a Starlette app (before it starts)."""
    app.add_middleware(ErrorMiddleware)
