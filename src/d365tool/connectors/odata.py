"""Generic async OData v4 client shared by the Finance & Operations and Business Central
connectors: bearer auth, retries (Retry-After on 429 / 503), `@odata.nextLink` paging,
query options, `$batch` and readable errors."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import httpx

from d365tool import trace, writeguard
from d365tool.client import DataverseError, RetryPolicy
from d365tool.config import ConfigError, Profile, ProfileKind
from d365tool.pacing import RateLimiter
from d365tool.write.multipart import parse_batch

RETRY_STATUS = {429, 503}
TRANSIENT_STATUS = {408, 500, 502, 504}
MAX_RETRY_AFTER = 300.0
Sleep = Callable[[float], Awaitable[None]]


class ODataError(DataverseError):
    """An HTTP error from an F&O or Business Central OData endpoint."""


def parse_odata_error(resp: httpx.Response) -> ODataError:
    """The most useful message in an OData error body.

    F&O puts the real reason (the infolog) in `error.innererror.message` and answers
    "An error has occurred." at the top level; Business Central uses `error.message`.
    """
    code: str | None = None
    message = resp.text.strip()[:500] or resp.reason_phrase
    try:
        err = resp.json().get("error", {})
        code = err.get("code") or None
        message = err.get("message") or message
        inner = err.get("innererror") or {}
        inner_msg = inner.get("message") if isinstance(inner, dict) else None
        if inner_msg and inner_msg not in message:
            message = f"{message} {inner_msg}".strip()
    except (ValueError, AttributeError):
        pass
    return ODataError(resp.status_code, code, message, str(resp.request.url))


def retry_after(resp: httpx.Response) -> float | None:
    """Seconds to wait from `Retry-After` (delta-seconds or an HTTP date, RFC 9110 10.2.3),
    at most MAX_RETRY_AFTER."""
    val = resp.headers.get("Retry-After")
    if val is None:
        return None
    try:
        secs = float(val)
    except ValueError:
        try:
            when = parsedate_to_datetime(val)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        secs = (when - datetime.now(UTC)).total_seconds()
    if secs != secs:  # NaN
        return None
    return min(max(0.0, secs), MAX_RETRY_AFTER)


@dataclass
class BatchRequest:
    method: str
    url: str  # relative to the service root
    body: dict[str, Any] | None = None
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class BatchResponse:
    status: int
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)

    def error(self) -> str:
        if isinstance(self.body, dict) and "error" in self.body:
            err = self.body["error"] or {}
            msg = err.get("message") or ""
            inner = err.get("innererror") or {}
            if isinstance(inner, dict) and inner.get("message") and inner["message"] not in msg:
                msg = f"{msg} {inner['message']}".strip()
            code = err.get("code")
            return f"{code}: {msg}" if code else msg
        return str(self.body or f"HTTP {self.status}")[:500]


def quote_key(value: Any, edm_type: str | None = None) -> str:
    """One key value as it appears in `Set(...)`, URL-encoded."""
    if value is None:
        raise ValueError("a key value is empty")
    if isinstance(value, bool):
        return "true" if value else "false"
    if edm_type in ("Edm.Guid",):
        return str(value).strip("{}")
    if edm_type in ("Edm.Int16", "Edm.Int32", "Edm.Int64", "Edm.Byte", "Edm.Decimal"):
        return str(int(value)) if edm_type != "Edm.Decimal" else str(value)
    if isinstance(value, int | float) and edm_type is None:
        return str(value)
    text = str(value).replace("'", "''")
    return "'" + quote(text, safe="") + "'"


def key_predicate(keys: dict[str, Any], types: dict[str, str] | None = None) -> str:
    """`(value)` for a single key, `(a='x',b='y')` for a composite one."""
    types = types or {}
    if len(keys) == 1:
        ((k, v),) = keys.items()
        return f"({quote_key(v, types.get(k))})"
    return "(" + ",".join(f"{k}={quote_key(v, types.get(k))}" for k, v in keys.items()) + ")"


class ODataClient:
    """Async client for one OData service root (`base_url` ends with `/`)."""

    kind: ProfileKind = ProfileKind.FO
    max_batch = 100

    def __init__(
        self,
        profile: Profile,
        base_url: str,
        *,
        token_provider: Any | None = None,
        max_retries: int | None = None,
        page_size: int = 5000,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
        timeout: float = 120.0,
        default_params: dict[str, str] | None = None,
    ):
        from d365tool.auth import build_token_provider

        self.profile = profile
        # Refuse writes whatever the profile allows (local-only job runs).
        self.read_only = False
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"
        self._tokens = token_provider or build_token_provider(profile)
        # Retry limits: max_retries given here, else the profile's pacing, else the defaults.
        self.retry = RetryPolicy.from_pacing(profile.pacing)
        if max_retries is not None:
            self.retry.max_retries = max_retries
        self._no_retry = max_retries == 0
        self._max_retries = self.retry.max_retries
        rpm = profile.pacing.requests_per_minute if profile.pacing else None
        self.limiter: RateLimiter | None = RateLimiter(rpm) if rpm else None
        self.page_size = page_size
        self._sleep = sleep
        self.default_params = default_params or {}
        self.on_retry: Callable[[int, float], None] | None = None
        self.retries = 0
        self.requests = 0
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            transport=transport,
            timeout=timeout,
            headers={
                "OData-MaxVersion": "4.0",
                "OData-Version": "4.0",
                "Accept": "application/json",
            },
        )

    async def __aenter__(self) -> ODataClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()
        close = getattr(self._tokens, "close", None)
        if close:
            await close()

    def set_retry(self, policy: RetryPolicy) -> None:
        self.retry = policy
        self._max_retries = policy.max_retries

    def _max_throttle_retries(self) -> int:
        return 0 if self._no_retry else self.retry.max_throttle_retries

    # addressing

    async def entity_path(self, entity_set: str) -> str:
        """Path of an entity set relative to the service root."""
        return entity_set

    def path_now(self, entity_set: str) -> str:
        """`entity_path` without I/O (for display)."""
        return entity_set

    def set_url(self, entity_set: str, params: dict[str, Any] | None = None) -> str:
        return self.url_of(self.path_now(entity_set), params)

    def url_of(self, path: str, params: dict[str, Any] | None = None) -> str:
        url = httpx.URL(self.base_url).join(path)
        merged = {**self.default_params, **(params or {})}
        return str(url.copy_merge_params(merged)) if merged else str(url)

    # requests

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        with_defaults: bool = True,
    ) -> httpx.Response:
        """One request with retries; raises `ODataError` for an error status."""
        if with_defaults:
            params = {**self.default_params, **(params or {})}
        why = writeguard.refusal(
            allow_writes=self.profile.allow_writes and not self.read_only,
            env=self.profile.url.split("://", 1)[-1].split("/", 1)[0] or self.profile.url,
            method=method,
            path=path,
            content=content,
        )
        if why:
            raise ODataError(403, writeguard.CODE, why, path)
        attempt = 0
        throttled = 0
        refreshed = False
        what = f"{method} {trace.short_path(path)}"
        while True:
            hdrs = {"Authorization": f"Bearer {await self._tokens.get_token()}", **(headers or {})}
            if json_body is not None:
                hdrs.setdefault("Content-Type", "application/json")
                content = json.dumps(json_body, default=str).encode("utf-8")
            if self.limiter is not None:
                with trace.waiting(f"{what}: pacing ({self.limiter.per_minute} a minute)"):
                    await self.limiter.wait(self._sleep)
            self.requests += 1
            try:
                with trace.waiting(what):
                    resp = await self._http.request(
                        method, path, params=params or None, content=content, headers=hdrs
                    )
            except (httpx.TransportError, httpx.TimeoutException) as e:
                why = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                if attempt >= self._max_retries:
                    trace.record(
                        "request_failed", what=what, attempts=attempt + 1, status=0, message=why
                    )
                    raise ODataError(0, "TransportError", str(e) or type(e).__name__) from e
                attempt += 1
                trace.record(
                    "retry",
                    what=what,
                    status=0,
                    attempt=attempt,
                    max=self._max_retries,
                    message=why[:300],
                )
                await self._wait(0, self.retry.backoff(attempt - 1 + throttled))
                continue
            if resp.status_code < 400:
                return resp
            if resp.status_code == 401 and not refreshed:
                refreshed = True
                invalidate = getattr(self._tokens, "invalidate", None)
                if invalidate:
                    invalidate()
                continue
            retryable = resp.status_code in RETRY_STATUS or resp.status_code in TRANSIENT_STATUS
            throttle = resp.status_code == 429
            limit = self._max_throttle_retries() if throttle else self._max_retries
            done = throttled if throttle else attempt
            if retryable and done < limit:
                delay = retry_after(resp)
                if delay is None:
                    delay = self.retry.backoff(attempt + throttled)
                if throttle:
                    throttled += 1
                else:
                    attempt += 1
                trace.record(
                    "retry",
                    what=what,
                    status=resp.status_code,
                    attempt=done + 1,
                    max=limit,
                    delay_s=delay,
                    request_id=trace.request_id(resp),
                )
                await self._wait(resp.status_code, delay)
                continue
            err = self.error_from(resp)
            if attempt or throttled or err.status >= 500 or err.status in (401, 403):
                trace.record(
                    "request_failed",
                    what=what,
                    attempts=attempt + throttled + 1,
                    status=err.status,
                    code=err.code,
                    message=err.message[:500],
                    request_id=trace.request_id(resp),
                )
            raise err

    def error_from(self, resp: httpx.Response) -> ODataError:
        """The exception for an error response (Business Central adds a fix hint)."""
        return parse_odata_error(resp)

    def read_headers(self) -> dict[str, str]:
        """Extra headers for GETs that only read (`iter_pages`)."""
        return {}

    async def _wait(self, status: int, delay: float) -> None:
        self.retries += 1
        if self.on_retry:
            self.on_retry(status, delay)
        await self._sleep(delay)

    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        resp = await self.request("GET", path, params=params)
        return resp.json() if resp.content else {}

    async def metadata_xml(self) -> str:
        resp = await self.request(
            "GET", "$metadata", headers={"Accept": "application/xml"}, with_defaults=False
        )
        return resp.text

    async def iter_pages(
        self, entity_set: str, params: dict[str, Any] | None = None
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Each page's `value`, following `@odata.nextLink`."""
        async for page, _ in self.iter_pages_from(entity_set, params):
            yield page

    async def iter_pages_from(
        self, entity_set: str, params: dict[str, Any] | None = None, next_link: str | None = None
    ) -> AsyncIterator[tuple[list[dict[str, Any]], str | None]]:
        """(page, next link) pairs; `next_link` continues an earlier read from that link."""
        headers = {"Prefer": f"odata.maxpagesize={self.page_size}", **self.read_headers()}
        if next_link:
            resp = await self.request("GET", next_link, headers=headers, with_defaults=False)
        else:
            path = await self.entity_path(entity_set)
            resp = await self.request("GET", path, params=params, headers=headers)
        while True:
            data = resp.json() if resp.content else {}
            nxt = data.get("@odata.nextLink")
            yield data.get("value", []), nxt
            if not nxt:
                return
            # The next link carries every query option already.
            resp = await self.request("GET", nxt, headers=headers, with_defaults=False)

    async def iter_records(
        self, entity_set: str, params: dict[str, Any] | None = None, top: int | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        n = 0
        async for page in self.iter_pages(entity_set, params):
            for rec in page:
                if top is not None and n >= top:
                    return
                n += 1
                yield rec
            if top is not None and n >= top:
                return

    # batches

    async def batch(self, requests: list[BatchRequest]) -> list[BatchResponse]:
        """Send requests as one `$batch`; each succeeds or fails on its own."""
        raise NotImplementedError


class MultipartBatchMixin:
    """OData multipart `$batch` with one change set per request (F&O)."""

    async def batch(self: Any, requests: list[BatchRequest]) -> list[BatchResponse]:
        boundary = f"batch_{uuid.uuid4()}"
        lines: list[str] = []
        for i, r in enumerate(requests):
            cs = f"changeset_{uuid.uuid4()}"
            lines += [f"--{boundary}", f"Content-Type: multipart/mixed; boundary={cs}", ""]
            lines += [
                f"--{cs}",
                "Content-Type: application/http",
                "Content-Transfer-Encoding: binary",
                f"Content-ID: {i + 1}",
                "",
                f"{r.method} {self.url_of(r.url)} HTTP/1.1",
                "Accept: application/json",
            ]
            lines += [f"{k}: {v}" for k, v in r.headers.items()]
            if r.body is not None:
                lines += ["Content-Type: application/json", "", json.dumps(r.body, default=str)]
            else:
                lines += [""]
            lines += [f"--{cs}--"]
        lines += [f"--{boundary}--", ""]
        body = "\r\n".join(lines).encode("utf-8")
        resp = await self.request(
            "POST",
            "$batch",
            content=body,
            headers={"Content-Type": f"multipart/mixed; boundary={boundary}"},
            with_defaults=False,
        )
        parts = parse_batch(resp.headers.get("content-type", ""), resp.text)
        out = []
        for p in parts:
            try:
                parsed = p.json()
            except ValueError:
                parsed = p.body
            out.append(BatchResponse(p.status, parsed, p.headers))
        if len(out) != len(requests):
            raise ODataError(
                resp.status_code,
                "BatchMismatch",
                f"$batch answered {len(out)} parts for {len(requests)} requests",
            )
        return out


class JsonBatchMixin:
    """OData JSON `$batch` (Business Central).

    Without an `Isolation` header each request succeeds or fails on its own. With
    `Isolation: snapshot` the whole batch runs in one transaction and every change is
    reverted when any request fails, although the other parts still answer 2xx; those parts
    come back as 424 "rolled back" here.
    https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/use-odata-batch
    """

    isolation: str | None = None

    async def batch(
        self: Any, requests: list[BatchRequest], *, isolation: str | None = None
    ) -> list[BatchResponse]:
        isolation = isolation if isolation is not None else self.isolation
        body = {
            "requests": [
                {
                    "id": str(i + 1),
                    "method": r.method,
                    "url": r.url,
                    "headers": {
                        **({"Content-Type": "application/json"} if r.body is not None else {}),
                        **r.headers,
                    },
                    **({"body": r.body} if r.body is not None else {}),
                }
                for i, r in enumerate(requests)
            ]
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if isolation and isolation != "none":
            headers["Isolation"] = isolation
        resp = await self.request(
            "POST", "$batch", json_body=body, headers=headers, with_defaults=False
        )
        data = resp.json() if resp.content else {}
        listed = [r for r in data.get("responses", []) if isinstance(r, dict)]
        # The documented example answers `"id": null`; match by id when given, else by order.
        by_id = {str(r["id"]): r for r in listed if r.get("id") is not None}
        out = []
        for i in range(len(requests)):
            r = by_id.get(str(i + 1)) if by_id else (listed[i] if i < len(listed) else None)
            if r is None:
                out.append(BatchResponse(0, {"error": {"message": "no response in $batch"}}))
                continue
            out.append(
                BatchResponse(int(r.get("status") or 0), r.get("body"), r.get("headers") or {})
            )
        if isolation == "snapshot" and any(not 200 <= r.status < 300 for r in out):
            bad = next(r for r in out if not 200 <= r.status < 300)
            why = f"rolled back: another request in this $batch transaction failed ({bad.error()})"
            out = [
                BatchResponse(424, {"error": {"code": "RolledBack", "message": why}}, r.headers)
                if 200 <= r.status < 300
                else r
                for r in out
            ]
        return out


def open_client(profile: Profile, **kw: Any) -> ODataClient:
    """The F&O or Business Central client for a profile."""
    if profile.kind == ProfileKind.FO:
        from d365tool.connectors.fo.client import FOClient

        return FOClient(profile, **kw)
    if profile.kind == ProfileKind.BC:
        from d365tool.connectors.bc.client import BCClient

        return BCClient(profile, **kw)
    raise ConfigError("this is a Dataverse profile; it has no OData connector")
