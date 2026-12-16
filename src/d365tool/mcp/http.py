"""Streamable HTTP mode: a bearer token, Host and Origin checks around the SDK's ASGI app."""

from __future__ import annotations

import hmac
import json
import secrets
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from d365tool.config import MCP_TOKEN_REF, ConfigError, resolve_secret, store_secret

LOCAL_NAMES = ("127.0.0.1", "localhost", "[::1]")
HTTP_PATH = "/mcp"


def new_token() -> str:
    """Generate a token, store it in the OS keyring (replacing any earlier one) and return it."""
    token = secrets.token_urlsafe(32)
    store_secret(MCP_TOKEN_REF, token)
    return token


def load_token() -> str | None:
    try:
        return resolve_secret(MCP_TOKEN_REF)
    except ConfigError:
        return None
    except Exception:
        return None


def has_token() -> bool:
    return load_token() is not None


def http_url(port: int, host: str = "127.0.0.1") -> str:
    return f"http://{host}:{port}{HTTP_PATH}"


class GuardMiddleware:
    """401 without the right bearer token; 403 for a non-local Origin or Host."""

    def __init__(
        self,
        app: Any,
        *,
        port: int,
        token: Callable[[], str | None],
        extra_hosts: tuple[str, ...] = (),
    ) -> None:
        self.app = app
        self.port = port
        self.token = token
        self.hosts = {f"{h}:{port}" for h in (*LOCAL_NAMES, *extra_hosts)}
        self.origin_hosts = {*LOCAL_NAMES, *extra_hosts}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if headers.get("host", "").lower() not in self.hosts:
            return await _reply(send, 403, "Host not allowed.")
        origin = headers.get("origin")
        if origin is not None:
            host = urlsplit(origin).hostname or ""
            host = f"[{host}]" if ":" in host else host
            if host.lower() not in self.origin_hosts:
                return await _reply(send, 403, "Origin not allowed.")
        expected = self.token()
        auth = headers.get("authorization", "")
        scheme, _, given = auth.partition(" ")
        if (
            not expected
            or scheme.lower() != "bearer"
            or not hmac.compare_digest(given.strip().encode(), expected.encode())
        ):
            return await _reply(send, 401, "Missing or wrong bearer token.", www=True)
        await self.app(scope, receive, send)


async def _reply(send: Any, status: int, message: str, *, www: bool = False) -> None:
    body = json.dumps({"error": message}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    if www:
        headers.append((b"www-authenticate", b"Bearer"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def build_http_app(
    server: Any, *, host: str, port: int, token: Callable[[], str | None] = load_token
) -> Any:
    extra = () if host in ("127.0.0.1", "localhost") else (host,)
    return GuardMiddleware(
        server.streamable_http_app(host=host), port=port, token=token, extra_hosts=extra
    )


def serve_http(server: Any, *, host: str, port: int) -> None:
    import uvicorn

    app = build_http_app(server, host=host, port=port)
    uvicorn.run(app, host=host, port=port, log_level="warning")
