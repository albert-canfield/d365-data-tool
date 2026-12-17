"""Async Dataverse Web API client."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import httpx

from d365tool import runas, writeguard
from d365tool.auth import TokenProvider, build_token_provider
from d365tool.config import ConfigError, Profile, ProfileKind, RunAs
from d365tool.fetchpaging import PagingLimitError, page_size_of, stopped_at_legacy_limit

API_PATH = "/api/data/v9.2/"
RETRY_STATUS = {429, 503}
TRANSIENT_STATUS = {500, 502, 504}
PAGING_COOKIE_KEY = "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie"
MORE_RECORDS_KEY = "@Microsoft.Dynamics.CRM.morerecords"
FETCH_TOP_MAX = 5000
# Service protection asks for waits of up to five minutes.
MAX_RETRY_AFTER = 300.0


class DataverseError(Exception):
    def __init__(self, status: int, code: str | None, message: str, url: str = ""):
        self.status = status
        self.code = code
        self.message = message
        self.url = url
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
    return DataverseError(resp.status_code, code, message, str(resp.request.url))


class DataverseClient:
    def __init__(
        self,
        profile: Profile,
        *,
        token_provider: TokenProvider | Any | None = None,
        max_retries: int = 5,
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
        self._max_retries = max_retries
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

    async def _token(self) -> str:
        """A bearer token; a sign-in that fails (expired credentials, no network to the
        identity provider, a revoked secret) is retried once, then raised as TokenError."""
        for attempt in range(2):
            try:
                return str(await self._tokens.get_token())
            except (asyncio.CancelledError, ConfigError):
                raise
            except Exception as e:  # noqa: BLE001 - every credential library has its own
                if attempt == 0:
                    await self._sleep(1.0)
                    continue
                raise TokenError(_host(self.profile.url), e) from e
        raise AssertionError("unreachable")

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
        refreshed = False
        while True:
            hdrs = {
                "Authorization": f"Bearer {await self._token()}",
                "Prefer": self._prefer(),
                **acting,
                **(headers or {}),
            }
            try:
                resp = await self._http.request(
                    method, path, params=params, json=json, content=content, headers=hdrs
                )
            except (httpx.TransportError, httpx.TimeoutException) as e:
                if attempt >= self._max_retries:
                    raise DataverseError(0, "TransportError", str(e) or type(e).__name__) from e
                delay = min(2.0**attempt, 30.0)
                if self.on_retry:
                    self.on_retry(0, delay)
                await self._sleep(delay)
                attempt += 1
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
            if retryable and attempt < self._max_retries:
                delay = _retry_after(resp)
                if delay is None:
                    delay = min(2.0**attempt, 30.0)
                if self.on_retry:
                    self.on_retry(resp.status_code, delay)
                await self._sleep(delay)
                attempt += 1
                continue
            err = parse_error(resp)
            if caller is not None:
                err = _explained(err, caller)
            raise err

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
    return DataverseError(err.status, err.code, message, err.url)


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
