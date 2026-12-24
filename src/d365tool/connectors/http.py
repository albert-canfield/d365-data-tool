"""JSON-over-HTTP source (with pagination) and destination (rows or batches as JSON)."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, urlencode, urljoin

import httpx

from d365tool.config import get_data_connection
from d365tool.connectors import jsonpath
from d365tool.connectors.secrets import expand_all
from d365tool.pacing import (
    RateLimiter,
    connection_pacing,
    explicit,
    outage_delays,
    shared_limiter,
)

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
Sleep = Callable[[float], Awaitable[None]]


class HttpError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def _retry_after(resp: httpx.Response) -> float | None:
    from d365tool.connectors.odata import retry_after

    return retry_after(resp)


@dataclass
class HttpPace:
    """How an HTTP read or write retries and paces its requests: the step's own `retries`
    when it sets them, else its data connection's `pacing`, else the defaults (3 retries,
    429s counted with the others, waits up to 30 s, no outage wait, no rate cap)."""

    retries: int = 3
    # Retries of a 429 on their own; None: they count against `retries`.
    throttle_retries: int | None = None
    max_backoff: float = 30.0
    # Seconds to keep trying, after the retries, while the server is unavailable.
    outage_wait: float = 0.0
    limiter: RateLimiter | None = None

    @classmethod
    def of(cls, step: Any) -> HttpPace:
        name = getattr(step, "connection", None)
        url = str(getattr(step, "url", "") or "")
        if url.startswith(CONNECTION_PREFIX):
            name = url[len(CONNECTION_PREFIX) :].partition("/")[0]
        retries = int(getattr(step, "retries", 3))
        pacing = connection_pacing(name)
        if pacing is None:
            return cls(retries=retries)
        if pacing.max_retries is not None and not explicit(step, "retries"):
            retries = pacing.max_retries
        rpm = pacing.requests_per_minute
        return cls(
            retries=retries,
            throttle_retries=pacing.max_throttle_retries,
            max_backoff=pacing.max_backoff or 30.0,
            outage_wait=pacing.outage_wait or 0.0,
            limiter=shared_limiter(f"http:{name}", rpm) if rpm else None,
        )


async def send(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    retries: int,
    sleep: Sleep = asyncio.sleep,
    pace: HttpPace | None = None,
    **kw: Any,
) -> httpx.Response:
    """One request, retried with backoff on 429 / 5xx / network errors (`pace`: the limits
    and rate cap of the step's connection)."""
    pace = pace or HttpPace(retries=retries)
    retries = pace.retries
    waits = outage_delays(pace.outage_wait) if pace.outage_wait else []
    attempt = throttled = outage = 0
    while True:
        if pace.limiter is not None:
            await pace.limiter.wait(sleep)
        try:
            resp = await http.request(method, url, **kw)
        except (httpx.TransportError, httpx.TimeoutException) as e:
            if attempt < retries:
                await sleep(min(2.0**attempt, pace.max_backoff))
                attempt += 1
                continue
            if outage < len(waits):
                await sleep(waits[outage])
                outage += 1
                attempt = throttled = 0
                continue
            raise HttpError(f"{method} {url}: {e or type(e).__name__}") from e
        if resp.status_code < 400:
            return resp
        if resp.status_code in RETRY_STATUS:
            own = resp.status_code == 429 and pace.throttle_retries is not None
            if own and throttled < (pace.throttle_retries or 0):
                delay = _retry_after(resp)
                await sleep(min(2.0**throttled, pace.max_backoff) if delay is None else delay)
                throttled += 1
                continue
            if not own and attempt < retries:
                delay = _retry_after(resp)
                await sleep(min(2.0**attempt, pace.max_backoff) if delay is None else delay)
                attempt += 1
                continue
            if outage < len(waits):
                await sleep(waits[outage])
                outage += 1
                attempt = throttled = 0
                continue
        raise HttpError(
            f"{method} {url}: HTTP {resp.status_code} {resp.text.strip()[:300]}", resp.status_code
        )


CONNECTION_PREFIX = "connection:"


def connection_headers(dc: Any) -> dict[str, str]:
    """Headers a saved HTTP data connection adds, secrets resolved from the keyring."""
    import base64

    from d365tool.config import resolve_secret

    headers = expand_all(dict(dc.headers))
    if dc.auth == "bearer" and dc.password:
        headers.setdefault("Authorization", "Bearer " + resolve_secret(dc.password))
    elif dc.auth == "basic" and dc.password:
        raw = f"{dc.user}:{resolve_secret(dc.password)}".encode()
        headers.setdefault("Authorization", "Basic " + base64.b64encode(raw).decode("ascii"))
    elif dc.auth == "api_key_basic" and dc.password:
        raw = f"{resolve_secret(dc.password)}:".encode()
        headers.setdefault("Authorization", "Basic " + base64.b64encode(raw).decode("ascii"))
    return headers


ENV_VAR_PREFIX = "dataverse-env:"


def redact_url(rows: list[tuple[str, int | None, str | None]], url: str, ref: str) -> None:
    """Replace a resolved secret URL with its reference in send results' error text."""
    for i, (res, st, err) in enumerate(rows):
        if err and url in err:
            rows[i] = (res, st, err.replace(url, ref))


def resolve_target(
    url: str, headers: dict[str, str], connection: str | None = None
) -> tuple[str, dict[str, str]]:
    """URL and expanded headers, applying a saved data connection when the step names one
    (`connection: <name>`) or its URL reads `connection:<name>/path`."""
    name = connection
    if url.startswith(CONNECTION_PREFIX):
        name, _, path = url[len(CONNECTION_PREFIX) :].partition("/")
        url = path
    if not name:
        return url, expand_all(headers)
    dc = get_data_connection(name)
    if dc.kind not in ("http", "oauth"):
        raise HttpError(f"data connection '{name}' is not an HTTP connection")
    base = (dc.base_url or "").rstrip("/") + "/"
    full = urljoin(base, url.lstrip("/")) if not url.startswith(("http://", "https://")) else url
    return full, {**connection_headers(dc), **expand_all(headers)}


def connection_auth(name: str | None, url: str = "") -> Any:
    """The OAuth settings of an `oauth` data connection the step names (or None)."""
    if url.startswith(CONNECTION_PREFIX):
        name = url[len(CONNECTION_PREFIX) :].partition("/")[0]
    if not name:
        return None
    dc = get_data_connection(name)
    if dc.kind != "oauth":
        return None
    return oauth_of(dc)


def oauth_of(dc: Any) -> Any:
    return SimpleNamespace(
        type="oauth_client_credentials" if dc.auth == "client_credentials" else "oauth_refresh",
        token_url=dc.token_url,
        client_id=dc.client_id,
        secret_ref=dc.password,
        refresh_token_ref=dc.refresh_token,
        scope=dc.scope,
        params={},
        client_auth="body",
    )


class TokenCache:
    """OAuth access tokens for one run, per token endpoint, client and scope."""

    def __init__(self) -> None:
        self._tokens: dict[tuple[str, ...], tuple[str, float]] = {}
        self._lock = asyncio.Lock()
        self.fetched = 0

    async def get(
        self, http: httpx.AsyncClient, auth: Any, *, force: bool = False, retries: int = 2
    ) -> str:
        key = (auth.type, str(auth.token_url), str(auth.client_id), str(auth.scope or ""))
        async with self._lock:
            hit = self._tokens.get(key)
            if hit and not force and hit[1] > time.time():
                return hit[0]
            token, ttl = await fetch_token(http, auth, retries=retries)
            self.fetched += 1
            self._tokens[key] = (token, time.time() + max(ttl - 60, 30))
            return token


async def fetch_token(http: httpx.AsyncClient, auth: Any, *, retries: int = 2) -> tuple[str, float]:
    """(access token, lifetime in seconds) from an OAuth token endpoint."""
    from d365tool.config import resolve_secret

    form: dict[str, str] = dict(getattr(auth, "params", {}) or {})
    headers = {"Accept": "application/json"}
    secret = resolve_secret(auth.secret_ref) if auth.secret_ref else None
    if auth.type == "oauth_refresh":
        form.update(
            grant_type="refresh_token", refresh_token=resolve_secret(auth.refresh_token_ref)
        )
    else:
        form["grant_type"] = "client_credentials"
    if auth.scope:
        form["scope"] = auth.scope
    if getattr(auth, "client_auth", "body") == "basic" and secret is not None:
        raw = f"{auth.client_id}:{secret}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
    else:
        form["client_id"] = str(auth.client_id)
        if secret is not None:
            form["client_secret"] = secret
    try:
        resp = await send(
            http, "POST", str(auth.token_url), retries=retries, data=form, headers=headers
        )
    except HttpError as e:
        raise HttpError(f"OAuth token request failed: {e}", e.status) from None
    try:
        doc = resp.json()
        token = str(doc["access_token"])
    except (ValueError, KeyError, TypeError):
        raise HttpError(f"{auth.token_url}: the token response has no access_token") from None
    try:
        ttl = float(doc.get("expires_in") or 3600)
    except (TypeError, ValueError):
        ttl = 3600.0
    return token, ttl


async def apply_auth(
    http: httpx.AsyncClient,
    auth: Any,
    tokens: TokenCache,
    headers: dict[str, str],
    params: dict[str, Any],
    *,
    force: bool = False,
) -> None:
    """Add the credentials an `auth:` block describes to the request headers / params."""
    from d365tool.config import resolve_secret

    if auth is None:
        return
    if auth.type.startswith("oauth_"):
        headers["Authorization"] = "Bearer " + await tokens.get(http, auth, force=force)
    elif auth.type == "bearer":
        headers["Authorization"] = "Bearer " + resolve_secret(auth.secret_ref)
    elif auth.type == "basic":
        raw = f"{auth.user}:{resolve_secret(auth.secret_ref)}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
    elif auth.type == "api_key":
        key = resolve_secret(auth.secret_ref)
        if auth.query:
            params[auth.query] = key
        else:
            headers[auth.header] = key


async def _authed_send(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    auth: Any,
    tokens: TokenCache,
    headers: dict[str, str],
    *,
    retries: int,
    sleep: Sleep,
    pace: HttpPace | None = None,
    **kw: Any,
) -> httpx.Response:
    """`send`, with the auth applied; an OAuth 401 gets one fresh token and one retry."""
    params: dict[str, Any] = {}
    h = dict(headers)
    await apply_auth(http, auth, tokens, h, params)
    target = str(httpx.URL(url).copy_merge_params(params)) if params else url
    opts: dict[str, Any] = {"retries": retries, "sleep": sleep, "pace": pace, "headers": h}
    try:
        return await send(http, method, target, **opts, **kw)
    except HttpError as e:
        if e.status != 401 or auth is None or not auth.type.startswith("oauth_"):
            raise
    await apply_auth(http, auth, tokens, h, params, force=True)
    return await send(http, method, target, **opts, **kw)


async def test_connection(
    dc: Any, *, transport: httpx.AsyncBaseTransport | None = None, timeout: float = 20.0
) -> str:
    """GET the connection's test URL (or its base URL); returns status and content type."""
    target = dc.test_url or ""
    base = (dc.base_url or "").rstrip("/") + "/"
    url = (
        target if target.startswith(("http://", "https://")) else urljoin(base, target.lstrip("/"))
    )
    headers = connection_headers(dc)
    async with httpx.AsyncClient(timeout=timeout, transport=transport, follow_redirects=True) as h:
        if dc.kind == "oauth":
            await apply_auth(h, oauth_of(dc), TokenCache(), headers, {})
            if not dc.base_url:
                return "OAuth token received"
        try:
            resp = await h.get(url, headers=headers)
        except (httpx.TransportError, httpx.TimeoutException) as e:
            raise HttpError(f"GET {url}: {e or type(e).__name__}") from e
    if resp.status_code >= 400:
        raise HttpError(f"GET {url}: HTTP {resp.status_code}", resp.status_code)
    ctype = resp.headers.get("content-type", "").split(";")[0]
    return f"HTTP {resp.status_code}" + (f" ({ctype})" if ctype else "")


@dataclass
class ReadResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    pages: int = 0
    warnings: list[str] = field(default_factory=list)


async def read_http(
    src: Any,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep = asyncio.sleep,
    tokens: TokenCache | None = None,
) -> ReadResult:
    """Read an `HttpSource`: every page, records selected and flattened."""
    recs: list[dict[str, Any]] = []
    warnings: list[str] = []
    pages = 0
    async for page in iter_http(
        src, transport=transport, sleep=sleep, tokens=tokens, warnings=warnings
    ):
        pages += 1
        recs += page.records
    cols, rows = jsonpath.table(
        recs, flat=src.flatten, sep=src.separator, max_depth=src.max_depth, columns=src.columns
    )
    return ReadResult(cols, rows, pages, warnings)


@dataclass
class HttpPage:
    records: list[dict[str, Any]]
    # Where the next page comes from (None after the last page): pass it back as
    # `start` to continue a read.
    next: dict[str, Any] | None


async def iter_http(
    src: Any,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep = asyncio.sleep,
    tokens: TokenCache | None = None,
    warnings: list[str] | None = None,
    start: dict[str, Any] | None = None,
) -> AsyncIterator[HttpPage]:
    """An `HttpSource` page by page (one page in memory). `start`: a page's `next`, to
    continue an earlier read with the page after it."""
    first_url, expanded = resolve_target(src.url, src.headers, getattr(src, "connection", None))
    auth = getattr(src, "auth", None) or connection_auth(getattr(src, "connection", None), src.url)
    tokens = tokens or TokenCache()
    warnings = warnings if warnings is not None else []
    pace = HttpPace.of(src)
    headers = {"Accept": "application/json", **expanded}
    params: dict[str, Any] = dict(src.params)
    pg = src.pagination
    pages = 0
    url: str | None = first_url
    counter = pg.start if pg else 0
    if start:
        url = start.get("url") or first_url
        counter = int(start.get("counter", counter))
        pages = int(start.get("pages", 0))
        if start.get("link"):
            params = {}
    async with httpx.AsyncClient(
        timeout=src.timeout, transport=transport, follow_redirects=True
    ) as http:
        while url is not None:
            p = dict(params)
            if pg and pg.kind in ("page", "offset"):
                p[pg.param] = counter
            if pg and pg.size and pg.size_param:
                p[pg.size_param] = pg.size
            kw: dict[str, Any] = {"headers": headers}
            if src.method == "POST" and src.body is not None:
                kw["json"] = src.body
            # Merge, don't replace: a next link carries its own query string.
            target = str(httpx.URL(url).copy_merge_params(p))
            hdrs = kw.pop("headers")
            resp = await _authed_send(
                http,
                src.method,
                target,
                auth,
                tokens,
                hdrs,
                retries=pace.retries,
                sleep=sleep,
                pace=pace,
                **kw,
            )
            pages += 1
            try:
                doc = resp.json()
            except (json.JSONDecodeError, ValueError):
                raise HttpError(f"{url}: the response is not JSON") from None
            page = jsonpath.records(doc, src.records)
            nxt: dict[str, Any] | None = None
            if pg is None:
                url = None
            elif pages >= pg.max_pages:
                warnings.append(f"stopped after max_pages={pg.max_pages}; there may be more")
                url = None
            elif pg.kind == "next_link":
                link = jsonpath.select(doc, pg.next_link)
                if not link:
                    url = None
                else:
                    url = urljoin(str(resp.url), str(link))
                    params = {}
                    nxt = {"url": url, "link": True, "pages": pages, "counter": counter}
            elif not page or (pg.size and len(page) < pg.size):
                url = None
            else:
                counter += 1 if pg.kind == "page" else pg.size
                nxt = {"url": url, "counter": counter, "pages": pages}
            yield HttpPage(page, nxt)


RESPONSE_LIMIT = 4000


@dataclass
class SendOutcome:
    # Per input row: (result, http status, error).
    rows: list[tuple[str, int | None, str | None]]
    requests: int = 0
    sent: int = 0
    failed: int = 0
    # Per input row: the start of the service's reply to a sent request (RESPONSE_LIMIT chars).
    responses: list[str | None] = field(default_factory=list)


def payloads(dest: Any, rows: list[dict[str, Any]]) -> list[tuple[list[int], Any]]:
    """(row indexes, JSON body) per request."""
    objs = [jsonpath.nest(r) if dest.nest else r for r in rows]
    out: list[tuple[list[int], Any]] = []
    if dest.batch_size == 1:
        return [([i], o) for i, o in enumerate(objs)]
    for start in range(0, len(objs), dest.batch_size):
        chunk = objs[start : start + dest.batch_size]
        body: Any = {dest.wrap: chunk} if dest.wrap else chunk
        out.append((list(range(start, start + len(chunk))), body))
    return out


def row_url(url: str, row: dict[str, Any]) -> str:
    """`url` with each {column} replaced by the row's value, URL-encoded."""
    from d365tool.jobs.models import url_columns

    for name in url_columns(url):
        value = row.get(name)
        url = url.replace("{" + name + "}", quote("" if value is None else str(value), safe=""))
    return url


def form_body(obj: dict[str, Any]) -> bytes:
    """A row as form fields; empty values are left out."""
    return urlencode([(k, v) for k, v in obj.items() if v is not None and v != ""]).encode("utf-8")


async def send_http(
    dest: Any,
    rows: list[dict[str, Any]],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep = asyncio.sleep,
    tokens: TokenCache | None = None,
    url_rows: list[dict[str, Any]] | None = None,
) -> SendOutcome:
    """Send rows to an `HttpDestination`; stops at the first failure when errors: fail.
    `url_rows`: the full rows the URL's {column} placeholders are filled from. Refused
    before anything is sent when the data connection doesn't allow writes."""
    from d365tool.writeguard import connection_refusal, http_connection

    name = http_connection(getattr(dest, "connection", None), dest.url)
    why = connection_refusal(get_data_connection(name), name) if name else None
    if why:
        raise HttpError(why)
    dest_url, expanded = resolve_target(dest.url, dest.headers, getattr(dest, "connection", None))
    form = getattr(dest, "body", "json") == "form"
    auth = getattr(dest, "auth", None) or connection_auth(
        getattr(dest, "connection", None), dest.url
    )
    tokens = tokens or TokenCache()
    pace = HttpPace.of(dest)
    ctype = "application/x-www-form-urlencoded" if form else "application/json"
    headers = {"Content-Type": ctype, **expanded}
    result: list[tuple[str, int | None, str | None]] = [("not_sent", None, None)] * len(rows)
    out = SendOutcome(result, responses=[None] * len(rows))
    async with httpx.AsyncClient(timeout=dest.timeout, transport=transport) as http:
        for idx, body in payloads(dest, rows):
            out.requests += 1
            url = row_url(dest_url, (url_rows or rows)[idx[0]]) if len(idx) == 1 else dest_url
            try:
                resp = await _authed_send(
                    http,
                    dest.method,
                    url,
                    auth,
                    tokens,
                    headers,
                    retries=pace.retries,
                    sleep=sleep,
                    pace=pace,
                    content=form_body(body)
                    if form
                    else json.dumps(body, default=str).encode("utf-8"),
                )
            except HttpError as e:
                for i in idx:
                    result[i] = ("failed", e.status or None, str(e))
                out.failed += len(idx)
                if dest.errors == "fail":
                    break
                continue
            reply = resp.text[:RESPONSE_LIMIT] or None
            for i in idx:
                result[i] = ("sent", resp.status_code, None)
                out.responses[i] = reply
            out.sent += len(idx)
    return out
