"""Classic OData V4 web services: pages and queries published on the Web Services page.

Service root `https://api.businesscentral.dynamics.com/v2.0/<tenant>/<environment>/ODataV4/`;
data lives under `Company('<name>')/<ServiceName>` with the exact company name, URL-encoded
and with `'` doubled as in any OData string literal. `$metadata` at the root lists every
published service.
https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/publish-web-service
https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/odata-web-services
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from d365tool.config import ConfigError, Profile
from d365tool.connectors.bc.client import GUID_RE, BCClient, environment_root, pick_company
from d365tool.connectors.odata import ODataError

ODATA_PATH = "ODataV4/"


def web_service_root(profile: Profile) -> str:
    return environment_root(profile) + ODATA_PATH


def company_segment(name: str) -> str:
    """`Company('CRONUS%20USA%2C%20Inc.')` for a company name."""
    return "Company('" + quote(name.replace("'", "''"), safe="") + "')"


def company_id_segment(company_id: str) -> str:
    """`Company(Id=<guid>)`: the id never changes, unlike the name."""
    return f"Company(Id={company_id.strip('{}').lower()})"


class BCWebServiceClient(BCClient):
    # Published pages bind actions in the `NAV` namespace (`.../NAV.Copy`).
    action_namespace = "NAV"

    def __init__(self, profile: Profile, **kw: Any):
        kw.setdefault("base_url", web_service_root(profile))
        super().__init__(profile, **kw)
        self._segment: str | None = None
        self._api: BCClient | None = None

    @classmethod
    def sharing(cls, api: BCClient) -> BCWebServiceClient:
        ws = cls(
            api.profile,
            token_provider=api._tokens,
            read_scale_out=api.read_scale_out,
            **api._init_kw,
        )
        ws._owns_tokens = False
        ws._company = api._company
        ws._api = api
        ws.on_retry = api.on_retry
        ws.read_only = api.read_only
        return ws

    async def companies(self) -> list[dict[str, Any]]:
        # The default `Company` web service lists the companies (Name, Id, Display_Name).
        # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/dynamics-error-codes
        data = await self.get("Company")
        return [
            {
                "id": c.get("Id") or c.get("id"),
                "name": c.get("Name") or c.get("name"),
                "displayName": c.get("Display_Name") or c.get("displayName"),
            }
            for c in data.get("value", [])
            if isinstance(c, dict)
        ]

    async def segment(self) -> str:
        if self._segment is None:
            if self._company is None and self._api is not None:
                try:
                    self._company = await self._api.company()
                except ODataError:
                    pass
            if (
                self._company is None
                and self.profile.company
                and not GUID_RE.match(self.profile.company)
            ):
                self._company = pick_company(await self.companies(), self.profile.company)
            if self._company is not None and self._company.get("name"):
                self._segment = company_segment(str(self._company["name"]))
            elif self.profile.company and GUID_RE.match(self.profile.company):
                self._segment = company_id_segment(self.profile.company)
            else:
                self._company = pick_company(await self.companies(), None)
                self._segment = company_segment(str(self._company["name"]))
        return self._segment

    async def company_id(self) -> str:
        await self.segment()
        if self._company is not None and self._company.get("id"):
            return str(self._company["id"]).lower()
        if self.profile.company and GUID_RE.match(self.profile.company):
            return self.profile.company.strip("{}").lower()
        raise ConfigError("the company of this profile isn't known")

    async def entity_path(self, entity_set: str) -> str:
        if entity_set == "Company":
            return entity_set
        return f"{await self.segment()}/{entity_set}"

    def path_now(self, entity_set: str) -> str:
        return f"{self._segment or company_segment('<company>')}/{entity_set}"

    async def services(self) -> list[tuple[str, str, str | None]]:
        """(entity type, service name, kind) of every published page / query, plus the
        codeunit actions."""
        from d365tool.connectors.bc.metadata import load_service

        meta = await load_service(self)
        rows: list[tuple[str, str, str | None]] = [
            (e.type_name, e.name, "page/query") for e in meta.entities.values()
        ]
        rows += [("", a, "codeunit action") for a in meta.unbound]
        return sorted(rows, key=lambda r: r[1].lower())
