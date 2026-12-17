"""Async Dataverse Web API client."""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import httpx

from d365tool import runas, trace, writeguard
from d365tool.auth import TokenProvider, build_token_provider
from d365tool.config import ConfigError, Pacing, Profile, ProfileKind, RunAs
from d365tool.fetchpaging import PagingLimitError, page_size_of, stopped_at_legacy_limit
from d365tool.pacing import RateLimiter, outage_delays

API_PATH = "/api/data/v9.2/"
RETRY_STATUS = {429, 503}
TRANSIENT_STATUS = {408, 500, 502, 504}
PAGING_COOKIE_KEY = "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie"
MORE_RECORDS_KEY = "@Microsoft.Dynamics.CRM.morerecords"
FETCH_TOP_MAX = 5000
# Service protection asks for waits of up to five minutes.
MAX_RETRY_AFTER = 300.0
# Words in a sign-in error that point at the network rather than at the credentials.
_NETWORK_WORDS = (
    "timed out",
    "timeout",
    "temporarily",
    "network",
    "connection",
    "name resolution",
    "nodename",
    "unreachable",
    "reset by peer",
)


@dataclass
class RetryPolicy:
    """How hard a client keeps trying.

    Per request: a 429 is retried up to `max_throttle_retries` times, waiting what its
    Retry-After says; 5xx, 408, timeouts and dropped connections up to `max_retries` times
    with exponential backoff (`base_delay` doubled per attempt, at most `max_delay`, each
    wait varied by +/- `jitter` so concurrent requests don't retry in step); a 401 gets a
    fresh token. `outage_wait` is for the job runner and the write engine: how long (in
    summed waits) a source page or a write batch is tried again while the service stays
    unreachable, before the run stops (resumable)."""

    max_retries: int = 5
    max_throttle_retries: int = 10
    base_delay: float = 1.0
    max_delay: float = 30.0
    jitter: float = 0.2
    outage_wait: float = 600.0

    def backoff(self, attempt: int) -> float:
        delay = min(self.base_delay * 2.0**attempt, self.max_delay)
        if self.jitter > 0:
            delay *= random.uniform(1.0 - self.jitter, 1.0 + self.jitter)
        return round(min(delay, self.max_delay), 3)

    def outage_delays(self) -> list[float]:
        """The waits between outage retries (15 s, doubling up to 2 min) within
        `outage_wait`."""
        return outage_delays(self.outage_wait)

    @classmethod
    def from_pacing(cls, pacing: Pacing | None) -> RetryPolicy:
        """The defaults, with what a connection's `pacing` sets."""
        policy = cls()
        if pacing is None:
            return policy
        for ours, theirs in RETRY_FIELDS.items():
            value = getattr(pacing, theirs)
            if value is not None:
                setattr(policy, ours, type(getattr(policy, ours))(value))
        return policy


# RetryPolicy field -> Pacing (and jobs.models.Resilience) field.
RETRY_FIELDS = {
    "max_retries": "max_retries",
    "max_throttle_retries": "max_throttle_retries",
    "max_delay": "max_backoff",
    "outage_wait": "outage_wait",
}


class DataverseError(Exception):
    def __init__(
        self,
        status: int,
        code: str | None,
        message: str,
        url: str = "",
        request_id: str | None = None,
    ):
        self.status = status
        self.code = code
        self.message = message
        self.url = url
        # The service's id of the request (x-ms-service-request-id), for support cases.
        self.request_id = request_id
        super().__init__(f"HTTP {status} {code or ''}: {message}".replace("  ", " "))


class TokenError(DataverseError):
    """No access token could be had for the environment (status 401, code TokenError)."""

    def __init__(self, env: str, cause: BaseException):
        why = str(cause).strip().splitlines()[0][:300] if str(cause).strip() else ""
        super().__init__(
            401,
            "TokenError",
            f"could not get an access token for {env}: {why or type(cause).__name__}. "
            "Sign in again (or fix the profile's credentials), then resume the run",
        )


def is_transient(e: BaseException) -> bool:
    """Whether a request failed for want of the service (worth trying again later)."""
    if isinstance(e, TokenError):
        return False
    if isinstance(e, DataverseError):
        return e.status == 0 or e.status in RETRY_STATUS or e.status in TRANSIENT_STATUS
    return isinstance(e, httpx.TransportError)


def _host(url: str) -> str:
    return url.split("://", 1)[-1].split("/", 1)[0] or url


def _json_bytes(value: Any) -> bytes | None:
    if value is None:
        return None
    return json.dumps(value, default=str).encode("utf-8")


def parse_error(resp: httpx.Response) -> DataverseError:
    code: str | None = None
    message = resp.text.strip()[:500] or resp.reason_phrase
    try:
        err = resp.json().get("error", {})
        code = err.get("code") or None
        message = err.get("message") or message
    except (ValueError, AttributeError):
        pass
    return DataverseError(
        resp.status_code, code, message, str(resp.request.url), trace.request_id(resp)
    )


class DataverseClient:
    def __init__(
        self,
        profile: Profile,
        *,
        token_provider: TokenProvider | Any | None = None,
        max_retries: int | None = None,
        page_size: int = 5000,
        http2: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        timeout: float = 120.0,
    ):
        self.profile = profile
        # Refuse writes whatever the profile allows (local-only job runs).
        self.read_only = False
        self.base_url = profile.url.rstrip("/") + API_PATH
        self._tokens = token_provider or build_token_provider(profile)
        # Retry limits: max_retries given here, else the profile's pacing, else the defaults.
        self.retry = RetryPolicy.from_pacing(profile.pacing)
        # A client made not to retry (max_retries=0) retries nothing, outages included.
        self._no_retry = max_retries == 0
        if max_retries is not None:
            self.retry.max_retries = max_retries
        if self._no_retry:
            self.retry.outage_wait = 0.0
        self._max_retries = self.retry.max_retries
        rpm = profile.pacing.requests_per_minute if profile.pacing else None
        # The profile's requests-per-minute cap, shared by every request of this client.
        self.limiter: RateLimiter | None = RateLimiter(rpm) if rpm else None
        # The parallelism Dataverse last recommended (x-ms-dop-hint), and who wants to know.
        self.dop_hint: int | None = None
        self.on_dop_hint: Callable[[int], None] | None = None
        self._page_size = page_size
        self._sleep = sleep
        # Called as on_retry(status, delay_seconds) before each retry sleep; status 0 means
        # a transport error. Used by the write engine for throttle accounting.
        self.on_retry: Callable[[int, float], None] | None = None
        # Run as (profile.impersonate), resolved on the first request.
        self._caller: runas.Caller | None = None
        self._caller_lock = asyncio.Lock()
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            http2=http2,
            transport=transport,
            timeout=timeout,
            headers={
                "OData-MaxVersion": "4.0",
                "OData-Version": "4.0",
                "Accept": "application/json",
                "Content-Type": "application/json; charset=utf-8",
            },
        )

    async def __aenter__(self) -> DataverseClient:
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

    async def _token(self) -> str:
        """A bearer token. A sign-in that fails (expired credentials, a revoked secret) is
        retried once; one that fails for the network (no route to the identity provider, a
        timeout) up to `max_retries` times with backoff. Then it is raised as TokenError."""
        attempt = 0
        while True:
            try:
                with trace.waiting(f"access token for {_host(self.profile.url)}"):
                    return str(await self._tokens.get_token())
            except (asyncio.CancelledError, ConfigError):
                raise
            except Exception as e:  # noqa: BLE001 - every credential library has its own
                limit = max(1, self._max_retries) if _network_error(e) else 1
                if attempt >= limit:
                    raise TokenError(_host(self.profile.url), e) from e
                delay = 1.0 if attempt == 0 else self.retry.backoff(attempt)
                attempt += 1
                trace.record(
                    "retry",
                    what="access token",
                    attempt=attempt,
                    max=limit,
                    delay_s=delay,
                    error=type(e).__name__,
                    message=_first_line(e),
                )
                await self._sleep(delay)

    async def run_as(self) -> runas.Caller | None:
        """The user this client's requests act on behalf of (the profile's Run as), with
        the Microsoft Entra object id looked up once when the profile has none cached."""
        ra = self.profile.impersonate
        if ra is None or self.profile.kind != ProfileKind.DATAVERSE:
            return None
        if self._caller is not None:
            return self._caller
        async with self._caller_lock:
            if self._caller is None:
                oid = ra.object_id
                if not oid:
                    oid = await self._run_as_object_id(ra)
                self._caller = runas.caller_of(ra, oid)
        return self._caller

    async def _run_as_object_id(self, ra: RunAs) -> str | None:
        try:
            u = await self.get(
                f"systemusers({ra.id})",
                {"$select": "fullname,isdisabled,azureactivedirectoryobjectid"},
                act_as=False,
            )
        except DataverseError as e:
            if e.status == 404:
                raise DataverseError(
                    404,
                    "RunAsUserMissing",
                    f"this connection acts as {ra.label} ({ra.id}), but that user no longer "
                    "exists in the environment; change or clear Run as on the Environments page",
                    e.url,
                ) from None
            raise
        if u.get("isdisabled"):
            raise DataverseError(
                403,
                "RunAsUserDisabled",
                f"this connection acts as {ra.label} ({ra.id}), but that user is disabled; "
                "enable it or change Run as on the Environments page",
            )
        oid = u.get("azureactivedirectoryobjectid")
        return str(oid).lower() if oid else None

    def _prefer(self) -> str:
        return f'odata.include-annotations="*",odata.maxpagesize={self._page_size}'

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        act_as: bool = True,
    ) -> httpx.Response:
        """`act_as=False` sends the request as the signed-in user even when the profile has
        Run as set."""
        return await self._send(
            method, path, params=params, json=json, headers=headers, act_as=act_as
        )

    async def request_raw(
        self,
        method: str,
        path: str,
        *,
        content: bytes,
        headers: dict[str, str],
        params: dict[str, Any] | None = None,
        act_as: bool = True,
    ) -> httpx.Response:
        """Like `request`, with a pre-encoded body (e.g. multipart `$batch`)."""
        return await self._send(
            method, path, params=params, content=content, headers=headers, act_as=act_as
        )

    async def post_batch(
        self, body: bytes, boundary: str, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        """POST a multipart/mixed `$batch` body; per-part results are in the response body."""
        hdrs = {
            "Content-Type": f'multipart/mixed; boundary="{boundary}"',
            "Prefer": "odata.continue-on-error",
            **(headers or {}),
        }
        # Parts that name their own caller aren't overridden by the profile's Run as.
        low = body.lower()
        own = b"\ncallerobjectid:" in low or b"\nmscrmcallerid:" in low
        return await self.request_raw("POST", "$batch", content=body, headers=hdrs, act_as=not own)

    async def invoke_bound_action(
        self,
        entity_set_name: str,
        action: str,
        body: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """POST `<entityset>/Microsoft.Dynamics.CRM.<action>` (e.g. CreateMultiple)."""
        hdrs = {"Prefer": 'odata.include-annotations="*"', **(headers or {})}
        resp = await self.request(
            "POST", f"{entity_set_name}/Microsoft.Dynamics.CRM.{action}", json=body, headers=hdrs
        )
        return resp.json() if resp.content else {}

    async def invoke_action(
        self, name: str, body: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """POST an unbound action (e.g. InitializeFileBlocksUpload); returns its JSON result."""
        resp = await self.request("POST", name, json=body, headers=headers)
        return resp.json() if resp.content else {}

    async def call_function(self, path: str) -> dict[str, Any]:
        """GET a function call such as `FetchXmlToQueryExpression(FetchXml=@p)?@p=...`."""
        return await self.get(path)

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        act_as: bool = True,
    ) -> httpx.Response:
        body = content if content is not None else _json_bytes(json)
        why = writeguard.refusal(
            allow_writes=self.profile.allow_writes and not self.read_only,
            env=_host(self.profile.url),
            method=method,
            path=path,
            content=body,
        )
        if why:
            raise DataverseError(403, writeguard.CODE, why, path)
        # A request that names its own caller (a destination's options.impersonate) wins.
        caller = await self.run_as() if act_as and not runas.has_caller_header(headers) else None
        acting = caller.headers() if caller else {}
        attempt = 0
        throttled = 0
        refreshes = 0
        what = f"{method} {trace.short_path(path)}"
        while True:
            hdrs = {
                "Authorization": f"Bearer {await self._token()}",
                "Prefer": self._prefer(),
                **acting,
                **(headers or {}),
            }
            if self.limiter is not None:
                with trace.waiting(f"{what}: pacing ({self.limiter.per_minute} a minute)"):
                    await self.limiter.wait(self._sleep)
            try:
                with trace.waiting(what):
                    resp = await self._http.request(
                        method, path, params=params, json=json, content=content, headers=hdrs
                    )
            except (httpx.TransportError, httpx.TimeoutException) as e:
                why = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                if attempt >= self._max_retries:
                    trace.record(
                        "request_failed",
                        what=what,
                        attempts=attempt + throttled + 1,
                        status=0,
                        error=type(e).__name__,
                        message=why[:500],
                    )
                    raise DataverseError(0, "TransportError", str(e) or type(e).__name__) from e
                delay = self.retry.backoff(attempt + throttled)
                attempt += 1
                await self._retry_wait(what, 0, delay, attempt, self._max_retries, why, None)
                continue
            self._note_dop_hint(resp)
            if resp.status_code < 400:
                return resp
            if resp.status_code == 401 and refreshes < 2:
                # The token expired mid-run (or was revoked): get a new one and try again.
                refreshes += 1
                invalidate = getattr(self._tokens, "invalidate", None)
                if invalidate:
                    invalidate()
                trace.record(
                    "token_refresh", what=what, status=401, request_id=trace.request_id(resp)
                )
                continue
            throttle = resp.status_code == 429
            limit = self._max_throttle_retries() if throttle else self._max_retries
            done = throttled if throttle else attempt
            retryable = resp.status_code in RETRY_STATUS or resp.status_code in TRANSIENT_STATUS
            err = parse_error(resp)
            if retryable and done < limit:
                delay = _retry_after(resp)
                if delay is None:
                    delay = self.retry.backoff(attempt + throttled)
                if throttle:
                    throttled += 1
                else:
                    attempt += 1
                await self._retry_wait(
                    what, resp.status_code, delay, done + 1, limit, err.message, err
                )
                continue
            if caller is not None:
                err = _explained(err, caller)
            if attempt or throttled or err.status >= 500 or err.status in (401, 403):
                # Answers such as 404 or 400 are the caller's to judge (an expected miss,
                # a row error); a run that fails on one records it as its error.
                trace.record(
                    "request_failed",
                    what=what,
                    attempts=attempt + throttled + 1,
                    status=err.status,
                    code=err.code,
                    message=err.message[:500],
                    request_id=err.request_id,
                )
            raise err

    def _max_throttle_retries(self) -> int:
        if self._no_retry:
            return 0
        return self.retry.max_throttle_retries

    def _note_dop_hint(self, resp: httpx.Response) -> None:
        raw = resp.headers.get("x-ms-dop-hint")
        if not raw:
            return
        try:
            hint = int(raw)
        except ValueError:
            return
        if hint < 1:
            return
        self.dop_hint = hint
        if self.on_dop_hint is not None:
            self.on_dop_hint(hint)

    async def _retry_wait(
        self,
        what: str,
        status: int,
        delay: float,
        attempt: int,
        limit: int,
        message: str,
        err: DataverseError | None,
    ) -> None:
        if self.on_retry:
            self.on_retry(status, delay)
        trace.record(
            "retry",
            what=what,
            status=status,
            attempt=attempt,
            max=limit,
            delay_s=delay,
            code=err.code if err else None,
            message=message[:300],
            request_id=err.request_id if err else None,
        )
        with trace.waiting(f"{what}: waiting {delay:.1f}s before retry {attempt}/{limit}"):
            await self._sleep(delay)

    async def pause(self, seconds: float) -> None:
        """Sleep with the client's sleep (the outage waits of the runner and the engine)."""
        await self._sleep(seconds)

    async def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        *,
        act_as: bool = True,
    ) -> dict[str, Any]:
        resp = await self.request("GET", path, params=params, headers=headers, act_as=act_as)
        return resp.json() if resp.content else {}

    async def whoami(self, *, act_as: bool = True) -> dict[str, Any]:
        """WhoAmI: the user requests act as; `act_as=False` for the signed-in user."""
        return await self.get("WhoAmI", act_as=act_as)

    async def iter_pages(
        self, path: str, params: dict[str, Any] | None = None
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Yield each page's `value` list, following `@odata.nextLink`."""
        data = await self.get(path, params)
        while True:
            yield data.get("value", [])
            nxt = data.get("@odata.nextLink")
            if not nxt:
                return
            data = await self.get(nxt)

    async def iter_records(
        self, path: str, params: dict[str, Any] | None = None, top: int | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        n = 0
        async for page in self.iter_pages(path, params):
            for rec in page:
                if top is not None and n >= top:
                    return
                n += 1
                yield rec

    async def iter_tracked_pages(
        self, path: str, params: dict[str, Any] | None = None
    ) -> AsyncIterator[tuple[list[dict[str, Any]], str | None]]:
        """Read with change tracking: yield (records, delta link) per page.

        `path` is an entity set (first read; `params` may hold `$select`) or a delta link
        from an earlier read. The delta link comes with the last page; deleted records
        appear as `{"@odata.context": ".../$deletedEntity", "id": ..., "reason": ...}`.
        """
        headers = {"Prefer": "odata.track-changes," + self._prefer()}
        data = await self.get(path, params, headers)
        while True:
            nxt = data.get("@odata.nextLink")
            yield data.get("value", []), None if nxt else data.get("@odata.deltaLink")
            if not nxt:
                return
            data = await self.get(nxt, None, headers)

    async def fetchxml(
        self, entity_set_name: str, fetchxml: str
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Run FetchXML, yielding pages and following the paging cookie."""
        root = ET.fromstring(fetchxml)
        # odata.maxpagesize makes Dataverse ignore FetchXML count/page/paging-cookie.
        headers = {"Prefer": 'odata.include-annotations="*"'}
        limit: int | None = None
        top = root.get("top", "")
        if top.isdigit() and int(top) > FETCH_TOP_MAX:
            # FetchXML top can't exceed 5,000; page instead and stop at the requested count.
            # https://learn.microsoft.com/power-apps/developer/data-platform/fetchxml/reference/fetch
            limit = int(top)
            del root.attrib["top"]
            count = root.get("count", "")
            if not count.isdigit() or int(count) > FETCH_TOP_MAX:
                root.set("count", str(FETCH_TOP_MAX))
        if "top" in root.attrib:
            # Dataverse rejects top together with page; top <= 5000 is a single request.
            data = await self.get(
                entity_set_name, {"fetchXml": ET.tostring(root, encoding="unicode")}, headers
            )
            yield data.get("value", [])
            return
        page = int(root.get("page", "1"))
        cookie: str | None = None
        total = 0
        while True:
            root.set("page", str(page))
            if cookie:
                root.set("paging-cookie", cookie)
            elif "paging-cookie" in root.attrib:
                del root.attrib["paging-cookie"]
            data = await self.get(
                entity_set_name, {"fetchXml": ET.tostring(root, encoding="unicode")}, headers
            )
            rows = data.get("value", [])
            got = len(rows)
            if limit is not None:
                rows = rows[:limit]
                limit -= len(rows)
            total += got
            yield rows
            if limit == 0:
                return
            if not data.get(MORE_RECORDS_KEY):
                if stopped_at_legacy_limit(
                    # A cookie on any page means cookie paging, which has no limit.
                    total,
                    got,
                    page_size_of(root),
                    False,
                    data.get(PAGING_COOKIE_KEY) or cookie,
                ):
                    raise PagingLimitError(
                        f"Dataverse stopped returning rows at {total:,} (its 50,000-record limit "
                        "for queries sorted on a linked table); the result is incomplete. Sort on "
                        "the main table, or remove the linked-table sort."
                    )
                return
            cookie = _extract_cookie(data.get(PAGING_COOKIE_KEY))
            page += 1


def _explained(err: DataverseError, caller: runas.Caller) -> DataverseError:
    message = runas.explain(err.status, err.code, err.message, caller)
    if message is None:
        return err
    return DataverseError(err.status, err.code, message, err.url, err.request_id)


def _network_error(e: BaseException) -> bool:
    if isinstance(e, OSError | httpx.TransportError | TimeoutError):
        return True
    if type(e).__name__ in ("ServiceRequestError", "ServiceRequestTimeoutError"):
        return True
    text = str(e).lower()
    return any(w in text for w in _NETWORK_WORDS)


def _first_line(e: BaseException) -> str:
    text = str(e).strip()
    return (text.splitlines()[0][:300] if text else "") or type(e).__name__


def _extract_cookie(raw: str | None) -> str | None:
    """The annotation holds an XML-escaped cookie element; the attribute needs the inner value."""
    if not raw:
        return None
    try:
        value = ET.fromstring(raw).get("pagingcookie")
    except ET.ParseError:
        m = re.search(r'pagingcookie="([^"]*)"', raw)
        value = m.group(1) if m else None
    # Dataverse URL-encodes the cookie twice.
    return unquote(unquote(value)) if value else None


def _retry_after(resp: httpx.Response) -> float | None:
    """The response's Retry-After in seconds (a number or an HTTP date), at most
    MAX_RETRY_AFTER so a bad value can't hold a run for hours."""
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
            return None
        secs = when.timestamp() - time.time()
    if secs != secs:  # NaN
        return None
    return min(max(0.0, secs), MAX_RETRY_AFTER)
