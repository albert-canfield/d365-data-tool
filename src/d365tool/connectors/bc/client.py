"""Business Central API client.

Service root (direct tenant endpoint):
`https://api.businesscentral.dynamics.com/v2.0/<tenant>/<environment>/api/v2.0/`, or
`api/<publisher>/<group>/<version>/` for a custom API; every entity lives under
`companies(<id>)/`.
https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/endpoints-apis-for-dynamics
https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/developer/devenv-connect-apps-tips

The company may be given by name, display name or id; its id is looked up once with
`GET companies`. Published pages and queries (classic OData V4 web services) are read and
written through `BCWebServiceClient` (`connectors.bc.webservice`).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any
from urllib.parse import quote

import httpx

from d365tool.config import ConfigError, Profile, ProfileKind
from d365tool.connectors.bc.errors import with_fix
from d365tool.connectors.odata import (
    BatchRequest,
    BatchResponse,
    JsonBatchMixin,
    ODataClient,
    ODataError,
    key_predicate,
    parse_odata_error,
    quote_key,
)

GUID_RE = re.compile(r"^\{?[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\}?$")
# OData request limits for Business Central online: at most 100 operations per $batch and
# 20,000 entities per page (`Prefer: odata.maxpagesize` can't ask for more).
# https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/administration/operational-limits-online
# https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/server-driven-paging-in-odata-web-services
MAX_BATCH = 100
MAX_PAGE_SIZE = 20_000
# Requests the service processes at once per user (more wait in a queue, then 503).
MAX_CONCURRENT = 5
DEFAULT_API = "v2.0"


def environment_root(profile: Profile) -> str:
    """`https://api.businesscentral.dynamics.com/v2.0/<tenant>/<environment>/`."""
    tenant = quote(profile.tenant or "", safe="")
    env = quote(profile.environment or "", safe="")
    return f"{profile.url.rstrip('/')}/v2.0/{tenant}/{env}/"


def service_root(profile: Profile) -> str:
    api = (profile.api or DEFAULT_API).strip("/")
    return f"{environment_root(profile)}api/{api}/"


def norm(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def pick_company(companies: list[dict[str, Any]], wanted: str | None) -> dict[str, Any]:
    """The company a profile means: exact name, exact display name, then either ignoring
    case (Unicode-aware). Raises ConfigError listing the companies when none or several
    match."""
    names = ", ".join(sorted(str(c.get("name")) for c in companies)) or "none"
    if not wanted:
        if len(companies) == 1:
            return companies[0]
        raise ConfigError(f"set company on the bc profile; this environment has: {names}")
    if GUID_RE.match(wanted):
        gid = wanted.strip("{}").lower()
        for c in companies:
            if str(c.get("id", "")).lower() == gid:
                return c
    nf = unicodedata.normalize("NFC", wanted)
    for field in ("name", "displayName"):
        hits = [c for c in companies if unicodedata.normalize("NFC", str(c.get(field) or "")) == nf]
        if len(hits) == 1:
            return hits[0]
    for field in ("name", "displayName"):
        hits = [c for c in companies if norm(str(c.get(field) or "")) == norm(wanted)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise ConfigError(f"company '{wanted}' matches several companies; use its exact name")
    raise ConfigError(f"no company '{wanted}' in this environment; companies: {names}")


class BCClient(JsonBatchMixin, ODataClient):
    kind = ProfileKind.BC
    max_batch = MAX_BATCH
    action_namespace = "Microsoft.NAV"

    def __init__(
        self,
        profile: Profile,
        *,
        read_scale_out: bool = True,
        base_url: str | None = None,
        **kw: Any,
    ):
        kw["page_size"] = min(int(kw.get("page_size", 5000)), MAX_PAGE_SIZE)
        self._init_kw = {k: v for k, v in kw.items() if k != "token_provider"}
        super().__init__(profile, base_url or service_root(profile), **kw)
        self._owns_tokens = True
        self._ws: Any = None
        self.read_scale_out = read_scale_out
        self._company: dict[str, Any] | None = None
        self._company_id: str | None = None
        if profile.company and GUID_RE.match(profile.company):
            self._company_id = profile.company.strip("{}").lower()

    async def aclose(self) -> None:
        if self._ws is not None:
            await self._ws.aclose()
            self._ws = None
        if self._owns_tokens:
            await super().aclose()
        else:
            await self._http.aclose()

    def error_from(self, resp: httpx.Response) -> ODataError:
        e = parse_odata_error(resp)
        return ODataError(e.status, e.code, with_fix(e.status, e.code, e.message), e.url)

    async def batch(
        self, requests: list[BatchRequest], *, isolation: str | None = None
    ) -> list[BatchResponse]:
        out = await super().batch(requests, isolation=isolation)
        for r in out:
            if (
                r.status >= 400
                and isinstance(r.body, dict)
                and isinstance(r.body.get("error"), dict)
            ):
                err = r.body["error"]
                err["message"] = with_fix(r.status, err.get("code"), str(err.get("message") or ""))
        return out

    async def count(self, entity_set: str, odata_filter: str | None = None) -> int:
        """Number of records (`$count=true` with `$top=0`, read from `@odata.count`)."""
        params = {"$count": "true", "$top": "0"}
        if odata_filter:
            params["$filter"] = odata_filter
        data = await self.get(await self.entity_path(entity_set), params)
        return int(data.get("@odata.count", 0))

    def read_headers(self) -> dict[str, str]:
        # GETs may run against a read-only replica (read scale-out); writes must not send it.
        # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/developer/devenv-connect-apps-tips
        return {"Data-Access-Intent": "ReadOnly"} if self.read_scale_out else {}

    async def companies(self) -> list[dict[str, Any]]:
        data = await self.get("companies", {"$select": "id,name,displayName"})
        return [c for c in data.get("value", []) if isinstance(c, dict)]

    async def company(self) -> dict[str, Any]:
        """The profile's company (`id`, `name`, `displayName`)."""
        if self._company is None:
            self._company = pick_company(await self.companies(), self.profile.company)
            self._company_id = str(self._company["id"]).lower()
        return self._company

    async def company_id(self) -> str:
        if self._company_id:
            return self._company_id
        return str((await self.company())["id"]).lower()

    async def entity_path(self, entity_set: str) -> str:
        if entity_set.lower() != "companies":
            await self.company_id()
        return self.path_now(entity_set)

    def path_now(self, entity_set: str) -> str:
        if entity_set.lower() == "companies":
            return entity_set
        company = self._company_id or "<company>"
        return f"companies({quote_key(company, 'Edm.Guid')})/{entity_set}"

    async def record_path(
        self, entity_set: str, keys: dict[str, Any], types: dict[str, str] | None = None
    ) -> str:
        """`companies(<id>)/<set>(<key>)`."""
        return await self.entity_path(entity_set) + key_predicate(keys, types)

    def action_path(self, record_path: str, action: str, namespace: str | None = None) -> str:
        """Bound action address: `<record>/Microsoft.NAV.<action>` (API pages) or
        `<record>/NAV.<action>` (published pages), always called with POST.
        https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_salesinvoice
        https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/developer/devenv-creating-and-interacting-with-odatav4-bound-action
        """
        if "." in action:
            return f"{record_path}/{action}"
        return f"{record_path}/{namespace or self.action_namespace}.{action}"

    async def invoke(
        self,
        record_path: str,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        namespace: str | None = None,
    ) -> httpx.Response:
        """POST a bound action (204 No Content, or 201 with a Location header)."""
        path = self.action_path(record_path, action, namespace)
        if params:
            return await self.request("POST", path, json_body=params)
        return await self.request("POST", path, content=b"")

    async def upload_content(
        self, path: str, data: bytes, *, content_type: str = "application/octet-stream"
    ) -> httpx.Response:
        """PATCH a stream property (e.g. `documentAttachments(<id>)/attachmentContent`) with
        the raw bytes, `Content-Type: application/octet-stream` and `If-Match: *`.
        https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/api/dynamics_item_create_picture
        https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/api/dynamics_attachment_update
        """
        return await self.request(
            "PATCH",
            path,
            content=data,
            headers={"Content-Type": content_type, "If-Match": "*"},
        )

    def web_services(self) -> Any:
        """A client for this environment's OData V4 web services (published pages/queries),
        sharing this client's sign-in and company."""
        from d365tool.connectors.bc.webservice import BCWebServiceClient

        if self._ws is None:
            self._ws = BCWebServiceClient.sharing(self)
        return self._ws
