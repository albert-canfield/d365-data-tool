"""Small `$metadata` documents and fake servers for the F&O and Business Central tests."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import unquote

import httpx

from d365tool.config import AuthMode, Profile, ProfileKind

FO_URL = "https://contoso.operations.dynamics.com"
FO_ROOT = FO_URL + "/data/"
BC_TENANT = "contoso.onmicrosoft.com"
BC_ROOT = f"https://api.businesscentral.dynamics.com/v2.0/{BC_TENANT}/sandbox/api/v2.0/"
COMPANY_ID = "a0a0a0a0-bbbb-cccc-dddd-e1e1e1e1e1e1"
COMPANY = f"companies({COMPANY_ID})/"
CUST1 = "c0000000-0000-0000-0000-000000000001"
CUST2 = "c0000000-0000-0000-0000-000000000002"

FO_METADATA = """<?xml version="1.0" encoding="utf-8"?>
<edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
 <edmx:DataServices>
  <Schema Namespace="Microsoft.Dynamics.DataEntities" xmlns="http://docs.oasis-open.org/odata/ns/edm">
   <EntityType Name="CustomerV3">
    <Key><PropertyRef Name="dataAreaId"/><PropertyRef Name="CustomerAccount"/></Key>
    <Property Name="dataAreaId" Type="Edm.String" Nullable="false" MaxLength="4"/>
    <Property Name="CustomerAccount" Type="Edm.String" Nullable="false" MaxLength="20"/>
    <Property Name="OrganizationName" Type="Edm.String" MaxLength="100"/>
    <Property Name="CustomerGroupId" Type="Edm.String" MaxLength="10"/>
    <Property Name="CreditLimit" Type="Edm.Decimal"/>
    <Property Name="IsOneTimeCustomer" Type="Microsoft.Dynamics.DataEntities.NoYes"/>
    <Property Name="CreatedDateTime" Type="Edm.DateTimeOffset">
     <Annotation Term="Microsoft.Dynamics.OData.Core.V1.AllowEdit" Bool="false"/>
    </Property>
    <NavigationProperty Name="CustomerGroup" Type="Microsoft.Dynamics.DataEntities.CustomerGroup"/>
   </EntityType>
   <EntityType Name="CustomerGroup">
    <Key><PropertyRef Name="dataAreaId"/><PropertyRef Name="CustomerGroupId"/></Key>
    <Property Name="dataAreaId" Type="Edm.String" Nullable="false"/>
    <Property Name="CustomerGroupId" Type="Edm.String" Nullable="false"/>
    <Property Name="Description" Type="Edm.String"/>
    <Property Name="PaymentTermId" Type="Edm.String"/>
   </EntityType>
   <EnumType Name="NoYes">
    <Member Name="No" Value="0"/>
    <Member Name="Yes" Value="1"/>
   </EnumType>
   <EntityContainer Name="Resources">
    <EntitySet Name="CustomersV3" EntityType="Microsoft.Dynamics.DataEntities.CustomerV3"/>
    <EntitySet Name="CustomerGroups" EntityType="Microsoft.Dynamics.DataEntities.CustomerGroup"/>
   </EntityContainer>
  </Schema>
 </edmx:DataServices>
</edmx:Edmx>
"""

BC_METADATA = """<?xml version="1.0" encoding="utf-8"?>
<edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
 <edmx:DataServices>
  <Schema Namespace="Microsoft.NAV" xmlns="http://docs.oasis-open.org/odata/ns/edm">
   <EntityType Name="company">
    <Key><PropertyRef Name="id"/></Key>
    <Property Name="id" Type="Edm.Guid" Nullable="false"/>
    <Property Name="name" Type="Edm.String" MaxLength="30"/>
    <Property Name="displayName" Type="Edm.String" MaxLength="250"/>
   </EntityType>
   <EntityType Name="customer">
    <Key><PropertyRef Name="id"/></Key>
    <Property Name="id" Type="Edm.Guid" Nullable="false"/>
    <Property Name="number" Type="Edm.String" MaxLength="20"/>
    <Property Name="displayName" Type="Edm.String" MaxLength="100"/>
    <Property Name="type" Type="Microsoft.NAV.contactType"/>
    <Property Name="email" Type="Edm.String" MaxLength="80"/>
    <Property Name="blocked" Type="Edm.String"/>
    <Property Name="balanceDue" Type="Edm.Decimal">
     <Annotation Term="Org.OData.Core.V1.Computed" Bool="true"/>
    </Property>
    <Property Name="lastModifiedDateTime" Type="Edm.DateTimeOffset"/>
   </EntityType>
   <EntityType Name="item">
    <Key><PropertyRef Name="id"/></Key>
    <Property Name="id" Type="Edm.Guid" Nullable="false"/>
    <Property Name="number" Type="Edm.String" MaxLength="20"/>
    <Property Name="displayName" Type="Edm.String" MaxLength="100"/>
    <Property Name="unitPrice" Type="Edm.Decimal"/>
    <Property Name="inventory" Type="Edm.Decimal"/>
   </EntityType>
   <EnumType Name="contactType">
    <Member Name="Company" Value="0"/>
    <Member Name="Person" Value="1"/>
   </EnumType>
   <EntityContainer Name="NAV">
    <EntitySet Name="companies" EntityType="Microsoft.NAV.company"/>
    <EntitySet Name="customers" EntityType="Microsoft.NAV.customer"/>
    <EntitySet Name="items" EntityType="Microsoft.NAV.item"/>
   </EntityContainer>
  </Schema>
 </edmx:DataServices>
</edmx:Edmx>
"""


class FakeTokens:
    def __init__(self) -> None:
        self.calls = 0

    async def get_token(self) -> str:
        self.calls += 1
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


async def nosleep(s: float) -> None:
    pass


def fo_profile(**kw: Any) -> Profile:
    return Profile(kind=ProfileKind.FO, url=FO_URL, auth=AuthMode.AZCLI, **kw)


def bc_profile(**kw: Any) -> Profile:
    kw.setdefault("company", "CONTOSO")
    return Profile(
        kind=ProfileKind.BC, tenant=BC_TENANT, environment="sandbox", auth=AuthMode.AZCLI, **kw
    )


def fo_client(profile: Profile | None = None, **kw: Any) -> Any:
    from d365tool.connectors.fo.client import FOClient

    kw.setdefault("sleep", nosleep)
    return FOClient(profile or fo_profile(), token_provider=FakeTokens(), **kw)


def bc_client(profile: Profile | None = None, **kw: Any) -> Any:
    from d365tool.connectors.bc.client import BCClient

    kw.setdefault("sleep", nosleep)
    return BCClient(profile or bc_profile(), token_provider=FakeTokens(), **kw)


def query(request: httpx.Request) -> dict[str, str]:
    return {k: v for k, v in request.url.params.items()}


def json_body(request: httpx.Request) -> Any:
    return json.loads(request.content) if request.content else None


def parse_key(text: str) -> dict[str, str]:
    """`(a='x',b='y')` or `(guid)` -> dict (single unnamed key under '')."""
    inner = unquote(text)[1:-1]
    if "=" not in inner:
        return {"": inner.strip("'")}
    out = {}
    for part in re.findall(r"(\w+)=('(?:[^']|'')*'|[^,]+)", inner):
        out[part[0]] = part[1].strip("'").replace("''", "'")
    return out


def multipart_requests(request: httpx.Request) -> list[tuple[str, str, Any]]:
    """(method, url, json body) of each request in a multipart `$batch` body."""
    text = request.content.decode()
    out = []
    for m in re.finditer(
        r"\r\n\r\n(GET|POST|PATCH|DELETE) (\S+) HTTP/1\.1\r\n(.*?)(?=\r\n--changeset)", text, re.S
    ):
        method, url, rest = m.groups()
        body = None
        if "\r\n\r\n" in rest:
            raw = rest.split("\r\n\r\n", 1)[1].strip()
            body = json.loads(raw) if raw else None
        out.append((method, url, body))
    return out


def multipart_response(parts: list[tuple[int, Any]]) -> httpx.Response:
    """A multipart `$batch` response with one change set per part."""
    b = "batchresponse_1"
    lines = []
    for i, (status, body) in enumerate(parts):
        cs = f"changesetresponse_{i}"
        lines += [f"--{b}", f"Content-Type: multipart/mixed; boundary={cs}", ""]
        lines += [f"--{cs}", "Content-Type: application/http", "Content-Transfer-Encoding: binary"]
        lines += ["", f"HTTP/1.1 {status} X", "Content-Type: application/json", ""]
        lines += [json.dumps(body) if body is not None else "", f"--{cs}--"]
    lines += [f"--{b}--", ""]
    return httpx.Response(
        200,
        content="\r\n".join(lines).encode(),
        headers={"Content-Type": f"multipart/mixed; boundary={b}"},
    )
