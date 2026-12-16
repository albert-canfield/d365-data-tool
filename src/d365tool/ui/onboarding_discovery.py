"""Find the environments a signed-in user can reach (Dataverse Global Discovery Service,
Business Central admin and companies APIs)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from d365tool.auth import CLOUDS, discovery_scope
from d365tool.config import BC_API_HOST

TokenGetter = Callable[[str], Awaitable[str]]
DISCOVERY_PATH = "/api/discovery/v2.0/Instances"
BC_ADMIN_ENVIRONMENTS = f"{BC_API_HOST}/admin/v2.29/applications/environments"
BC_SCOPE = f"{BC_API_HOST}/.default"
# OrganizationType values (Dataverse Web API reference); the rest show as "Other".
# Observed from the live discovery service: production environments report 4, sandboxes 5.
ORG_TYPES = {
    0: "Production",
    4: "Production",
    5: "Sandbox",
    6: "Trial",
    7: "Preview",
    9: "Trial",
    11: "Trial",
    12: "Default",
    13: "Developer",
    14: "Trial",
    15: "Teams",
}


class DiscoveryError(Exception):
    pass


@dataclass
class Environment:
    name: str
    url: str
    region: str
    type: str
    enabled: bool
    unique_name: str
    tenant_id: str | None
    version: str
    is_admin: bool


def _org_type(v: Any) -> str:
    if v is None:
        return ""
    try:
        return ORG_TYPES.get(int(v), "Other")
    except (TypeError, ValueError):
        return "Other"


def _instance(row: dict[str, Any]) -> Environment:
    return Environment(
        name=str(row.get("FriendlyName") or row.get("UniqueName") or row.get("Url") or ""),
        url=str(row.get("Url") or "").rstrip("/"),
        region=str(row.get("Region") or ""),
        type=_org_type(row.get("OrganizationType")),
        enabled=int(row.get("State") or 0) == 0,
        unique_name=str(row.get("UniqueName") or ""),
        tenant_id=row.get("TenantId"),
        version=str(row.get("Version") or ""),
        is_admin=bool(row.get("IsUserSysAdmin")),
    )


async def _get(url: str, token: str, transport: httpx.AsyncBaseTransport | None, what: str) -> Any:
    async with httpx.AsyncClient(timeout=30, transport=transport) as http:
        try:
            resp = await http.get(
                url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}
            )
        except httpx.HTTPError as e:
            raise DiscoveryError(f"Couldn't reach {what}: {e or type(e).__name__}") from e
    if resp.status_code in (401, 403):
        raise DiscoveryError(
            f"{what} refused the request (HTTP {resp.status_code}): this account may not "
            "have access."
        )
    if resp.status_code >= 400:
        raise DiscoveryError(f"{what} answered HTTP {resp.status_code}: {resp.text[:300]}")
    try:
        return resp.json()
    except ValueError:
        raise DiscoveryError(f"{what} did not answer with JSON") from None


async def discover_environments(
    get_token: TokenGetter,
    cloud: str = "public",
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[Environment]:
    """Dataverse environments the user can access, sorted by name."""
    token = await get_token(discovery_scope(cloud))
    doc = await _get(
        CLOUDS[cloud]["discovery"] + DISCOVERY_PATH, token, transport, "the discovery service"
    )
    rows = doc.get("value", []) if isinstance(doc, dict) else []
    envs = [_instance(r) for r in rows if isinstance(r, dict) and r.get("Url")]
    return sorted(envs, key=lambda e: (not e.enabled, e.name.lower()))


async def bc_environments(
    get_token: TokenGetter, *, transport: httpx.AsyncBaseTransport | None = None
) -> list[dict[str, str]]:
    """Business Central environments (needs the admin API permission; may be refused)."""
    token = await get_token(BC_SCOPE)
    doc = await _get(BC_ADMIN_ENVIRONMENTS, token, transport, "the Business Central admin API")
    out = []
    for r in doc.get("value", []) if isinstance(doc, dict) else []:
        if r.get("applicationFamily", "BusinessCentral") != "BusinessCentral":
            continue
        out.append(
            {
                "name": str(r.get("name", "")),
                "type": str(r.get("type", "")),
                "country": str(r.get("countryCode", "")),
                "status": str(r.get("status", "")),
            }
        )
    return out


async def bc_companies(
    get_token: TokenGetter,
    tenant: str,
    environment: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, str]]:
    token = await get_token(BC_SCOPE)
    url = (
        f"{BC_API_HOST}/v2.0/{quote(tenant, safe='')}/{quote(environment, safe='')}"
        "/api/v2.0/companies"
    )
    doc = await _get(url, token, transport, "the Business Central API")
    return [
        {
            "id": str(r.get("id", "")),
            "name": str(r.get("name", "")),
            "display": str(r.get("displayName") or r.get("name") or ""),
        }
        for r in (doc.get("value", []) if isinstance(doc, dict) else [])
    ]
