"""Business Central protocol contract tests.

Each fixture copies the shape of an example from Microsoft's Business Central documentation
(generic demo data) and checks that the client sends exactly the documented URL, headers and
body and reads the documented answer. No test talks to a real service (respx mocks).
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
import respx
from odatafixtures import BC_TENANT, FakeTokens, bc_client, json_body, nosleep

from d365tool.config import ConfigError, Profile, ProfileKind
from d365tool.connectors.bc.client import (
    MAX_PAGE_SIZE,
    BCClient,
    environment_root,
    pick_company,
    service_root,
)
from d365tool.connectors.bc.doctor import admin_environment_url, run_checks
from d365tool.connectors.bc.errors import fix_for
from d365tool.connectors.bc.metadata import parse_service
from d365tool.connectors.bc.read import expand_param, flatten
from d365tool.connectors.bc.webservice import (
    BCWebServiceClient,
    company_id_segment,
    company_segment,
    web_service_root,
)
from d365tool.connectors.odata import BatchRequest, ODataError, retry_after
from d365tool.connectors.odataquery import plan_query
from d365tool.connectors.odatawrite import write_rows
from d365tool.metadata.odata import parse_csdl

ENV = f"https://api.businesscentral.dynamics.com/v2.0/{BC_TENANT}/sandbox/"
API = ENV + "api/v2.0/"
ODATA = ENV + "ODataV4/"
# Company and record ids in the style of the documentation's examples.
CO = "a0a0a0a0-bbbb-cccc-dddd-e1e1e1e1e1e1"
CO_PATH = f"companies({CO})/"
ORDER = "b6f4017a-b749-ee11-ad0b-a1422c0f7f1f"
INVOICE = "5d115c9c-44e3-ea11-bb43-000d3a2feca1"
ITEM = "0ea6738a-44e3-ea11-bb43-000d3a2feca1"
CUSTOMER = "c04c550b-593f-ee11-be74-6045bdc8c285"

# A trimmed API v2.0 `$metadata` with the documented properties, enums, navigations and
# bound actions of salesOrder / salesOrderLine / salesInvoice / dimensionSetLine /
# documentAttachment.
# https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_salesorder
# https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_salesorderline
# https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_salesinvoice
API_METADATA = """<?xml version="1.0" encoding="utf-8"?>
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
   </EntityType>
   <EntityType Name="salesOrder">
    <Key><PropertyRef Name="id"/></Key>
    <Property Name="id" Type="Edm.Guid" Nullable="false"/>
    <Property Name="number" Type="Edm.String" MaxLength="20"/>
    <Property Name="orderDate" Type="Edm.Date"/>
    <Property Name="customerId" Type="Edm.Guid"/>
    <Property Name="customerNumber" Type="Edm.String" MaxLength="20"/>
    <Property Name="status" Type="Microsoft.NAV.salesOrderEntityBufferStatus"/>
    <Property Name="totalAmountExcludingTax" Type="Edm.Decimal"/>
    <Property Name="lastModifiedDateTime" Type="Edm.DateTimeOffset"/>
    <NavigationProperty Name="customer" Type="Microsoft.NAV.customer"/>
    <NavigationProperty Name="salesOrderLines"
     Type="Collection(Microsoft.NAV.salesOrderLine)" ContainsTarget="true"/>
    <NavigationProperty Name="dimensionSetLines"
     Type="Collection(Microsoft.NAV.dimensionSetLine)" ContainsTarget="true"/>
   </EntityType>
   <EntityType Name="salesOrderLine">
    <Key><PropertyRef Name="id"/></Key>
    <Property Name="id" Type="Edm.Guid" Nullable="false"/>
    <Property Name="documentId" Type="Edm.Guid"/>
    <Property Name="sequence" Type="Edm.Int32"/>
    <Property Name="itemId" Type="Edm.Guid"/>
    <Property Name="lineType" Type="Microsoft.NAV.invoiceLineAggLineType"/>
    <Property Name="lineObjectNumber" Type="Edm.String" MaxLength="20"/>
    <Property Name="quantity" Type="Edm.Decimal"/>
    <Property Name="unitPrice" Type="Edm.Decimal"/>
   </EntityType>
   <EntityType Name="salesQuote">
    <Key><PropertyRef Name="id"/></Key>
    <Property Name="id" Type="Edm.Guid" Nullable="false"/>
    <Property Name="customerId" Type="Edm.Guid"/>
    <NavigationProperty Name="salesQuoteLines"
     Type="Collection(Microsoft.NAV.salesQuoteLine)" ContainsTarget="true"/>
   </EntityType>
   <EntityType Name="salesQuoteLine">
    <Key><PropertyRef Name="id"/></Key>
    <Property Name="id" Type="Edm.Guid" Nullable="false"/>
    <Property Name="itemId" Type="Edm.Guid"/>
    <Property Name="quantity" Type="Edm.Decimal"/>
   </EntityType>
   <EntityType Name="salesInvoice">
    <Key><PropertyRef Name="id"/></Key>
    <Property Name="id" Type="Edm.Guid" Nullable="false"/>
    <Property Name="number" Type="Edm.String" MaxLength="20"/>
    <Property Name="status" Type="Microsoft.NAV.invoiceEntityAggregateStatus"/>
   </EntityType>
   <EntityType Name="dimensionSetLine">
    <Key><PropertyRef Name="id"/></Key>
    <Property Name="id" Type="Edm.Guid" Nullable="false"/>
    <Property Name="code" Type="Edm.String" MaxLength="20"/>
    <Property Name="parentId" Type="Edm.Guid"/>
    <Property Name="valueId" Type="Edm.Guid"/>
    <Property Name="valueCode" Type="Edm.String" MaxLength="20"/>
   </EntityType>
   <EntityType Name="documentAttachment">
    <Key><PropertyRef Name="id"/></Key>
    <Property Name="id" Type="Edm.Guid" Nullable="false"/>
    <Property Name="fileName" Type="Edm.String" MaxLength="250"/>
    <Property Name="byteSize" Type="Edm.Int32"/>
    <Property Name="attachmentContent" Type="Edm.Stream"/>
    <Property Name="parentType" Type="Microsoft.NAV.attachmentEntityBufferDocumentType"/>
    <Property Name="parentId" Type="Edm.Guid"/>
   </EntityType>
   <EnumType Name="salesOrderEntityBufferStatus">
    <Member Name="Draft" Value="0"/>
    <Member Name="In_x0020_Review" Value="1"/>
    <Member Name="Open" Value="2"/>
   </EnumType>
   <EnumType Name="invoiceEntityAggregateStatus">
    <Member Name="Draft" Value="0"/>
    <Member Name="Open" Value="2"/>
    <Member Name="Paid" Value="3"/>
   </EnumType>
   <EnumType Name="invoiceLineAggLineType">
    <Member Name="Comment" Value="0"/>
    <Member Name="Account" Value="1"/>
    <Member Name="Item" Value="2"/>
    <Member Name="Fixed_x0020_Asset" Value="4"/>
   </EnumType>
   <EnumType Name="attachmentEntityBufferDocumentType">
    <Member Name="_x0020_" Value="0"/>
    <Member Name="Sales_x0020_Order" Value="2"/>
    <Member Name="Purchase_x0020_Invoice" Value="6"/>
   </EnumType>
   <Action Name="shipAndInvoice" IsBound="true">
    <Parameter Name="bindingParameter" Type="Microsoft.NAV.salesOrder"/>
   </Action>
   <Action Name="post" IsBound="true">
    <Parameter Name="bindingParameter" Type="Microsoft.NAV.salesInvoice"/>
   </Action>
   <Action Name="cancel" IsBound="true">
    <Parameter Name="bindingParameter" Type="Microsoft.NAV.salesInvoice"/>
   </Action>
   <EntityContainer Name="NAV">
    <EntitySet Name="companies" EntityType="Microsoft.NAV.company"/>
    <EntitySet Name="customers" EntityType="Microsoft.NAV.customer"/>
    <EntitySet Name="salesOrders" EntityType="Microsoft.NAV.salesOrder"/>
    <EntitySet Name="salesOrderLines" EntityType="Microsoft.NAV.salesOrderLine"/>
    <EntitySet Name="salesQuotes" EntityType="Microsoft.NAV.salesQuote"/>
    <EntitySet Name="salesQuoteLines" EntityType="Microsoft.NAV.salesQuoteLine"/>
    <EntitySet Name="salesInvoices" EntityType="Microsoft.NAV.salesInvoice"/>
    <EntitySet Name="dimensionSetLines" EntityType="Microsoft.NAV.dimensionSetLine"/>
    <EntitySet Name="documentAttachments" EntityType="Microsoft.NAV.documentAttachment"/>
   </EntityContainer>
  </Schema>
 </edmx:DataServices>
</edmx:Edmx>
"""

# OData V4 web services: published pages in the `NAV` namespace, keyed on their
# ODataKeyFields; `Copy` is a [ServiceEnabled] page procedure.
# https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/developer/devenv-creating-and-interacting-with-odatav4-bound-action
WS_METADATA = """<?xml version="1.0" encoding="utf-8"?>
<edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
 <edmx:DataServices>
  <Schema Namespace="NAV" xmlns="http://docs.oasis-open.org/odata/ns/edm">
   <EntityType Name="Customer">
    <Key><PropertyRef Name="No"/></Key>
    <Property Name="No" Type="Edm.String" Nullable="false" MaxLength="20"/>
    <Property Name="Name" Type="Edm.String" MaxLength="100"/>
    <Property Name="City" Type="Edm.String" MaxLength="30"/>
    <Property Name="Balance_LCY" Type="Edm.Decimal"/>
   </EntityType>
   <EntityType Name="SalesInvoiceCopy">
    <Key><PropertyRef Name="Id"/></Key>
    <Property Name="Id" Type="Edm.Guid" Nullable="false"/>
    <Property Name="No" Type="Edm.String" MaxLength="20"/>
   </EntityType>
   <Action Name="Copy" IsBound="true">
    <Parameter Name="salesInvoiceCopy" Type="NAV.SalesInvoiceCopy"/>
   </Action>
   <Action Name="Tools_Ping">
    <Parameter Name="text" Type="Edm.String"/>
   </Action>
   <EntityContainer Name="NAV">
    <EntitySet Name="Customer" EntityType="NAV.Customer"/>
    <EntitySet Name="SalesInvoiceCopy" EntityType="NAV.SalesInvoiceCopy"/>
    <ActionImport Name="Tools_Ping" Action="NAV.Tools_Ping"/>
   </EntityContainer>
  </Schema>
 </edmx:DataServices>
</edmx:Edmx>
"""

ENTITIES = {e.name.lower(): e for e in parse_csdl(API_METADATA)}

# GET companies, as in "Tips for working with the APIs".
# https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/developer/devenv-connect-apps-tips
COMPANIES = {
    "@odata.context": API + "$metadata#companies",
    "value": [
        {
            "id": CO,
            "systemVersion": "18453",
            "name": "CRONUS USA, Inc.",
            "displayName": "CRONUS USA, Inc.",
            "businessProfileId": "",
        },
        {
            "id": "b0b0b0b0-0000-0000-0000-000000000002",
            "name": "Bjørn Café AS",
            "displayName": "Bjørn Café AS",
            "businessProfileId": "",
        },
    ],
}


def profile(**kw: Any) -> Profile:
    kw.setdefault("company", "CRONUS USA, Inc.")
    kw.setdefault("auth", "azcli")
    kw.setdefault("allow_writes", True)
    return Profile(kind="bc", tenant=BC_TENANT, environment="sandbox", **kw)


def client(**kw: Any) -> BCClient:
    prof = kw.pop("prof", None) or profile()
    return bc_client(prof, **kw)


@pytest.fixture
def router():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as r:
        r.get(API + "companies").respond(200, json=COMPANIES)
        r.get(API + "$metadata").respond(200, text=API_METADATA)
        r.get(ODATA + "$metadata").respond(200, text=WS_METADATA)
        yield r


def raw_path(request: httpx.Request) -> str:
    return request.url.raw_path.decode("ascii")


# --- endpoints ---------------------------------------------------------------------------


def test_documented_roots():
    # Direct tenant endpoint: .../v2.0/<user domain name>/<environment name>/api/v2.0
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/endpoints-apis-for-dynamics
    p = profile()
    assert environment_root(p) == ENV
    assert service_root(p) == API
    # Custom APIs: /api/<publisher>/<group>/<version>/
    assert service_root(profile(api="contoso/app1/v1.0")) == ENV + "api/contoso/app1/v1.0/"
    # OData V4 service root: .../v2.0/<TenantId>/<EnvironmentName>/ODataV4
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/publish-web-service
    assert web_service_root(p) == ODATA


@pytest.mark.parametrize(
    ("name", "segment"),
    [
        # The documentation's own examples.
        ("CRONUS USA, Inc.", "Company('CRONUS%20USA%2C%20Inc.')"),
        ("CRONUS International Ltd.", "Company('CRONUS%20International%20Ltd.')"),
        # An apostrophe is doubled (OData string literal), then URL-encoded.
        ("O'Neil & Sons", "Company('O%27%27Neil%20%26%20Sons')"),
        ("A/B #1 50%", "Company('A%2FB%20%231%2050%25')"),
        ("Bjørn Café AS", "Company('Bj%C3%B8rn%20Caf%C3%A9%20AS')"),
    ],
)
def test_company_segment_escaping(name, segment):
    assert company_segment(name) == segment
    assert unquote(segment[9:-2]).replace("''", "'") == name


def test_company_id_segment():
    assert company_id_segment("{A0A0A0A0-BBBB-CCCC-DDDD-E1E1E1E1E1E1}") == f"Company(Id={CO})"


# --- companies -----------------------------------------------------------------------------


async def test_company_resolution_from_documented_list(router):
    async with client() as c:
        assert await c.entity_path("customers") == CO_PATH + "customers"
        assert (await c.company())["name"] == "CRONUS USA, Inc."
    sent = router.calls[0].request
    assert sent.url.params["$select"] == "id,name,displayName"


def test_pick_company_non_ascii_and_case():
    rows = COMPANIES["value"]
    # NFD input (o + combining stroke is not decomposable, e + combining acute is).
    assert pick_company(rows, "Bjørn Café AS")["id"].endswith("0002")
    assert pick_company(rows, "BJØRN CAFÉ AS")["id"].endswith("0002")
    assert pick_company(rows, CO.upper())["id"] == CO
    with pytest.raises(ConfigError, match="CRONUS USA, Inc."):
        pick_company(rows, "Fabrikam")
    with pytest.raises(ConfigError, match="set company"):
        pick_company(rows, None)


# --- reads ---------------------------------------------------------------------------------


async def test_list_paging_headers_and_nextlink(router):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if "$skiptoken" in str(request.url):
            return httpx.Response(200, json={"value": [{"number": "10000"}]})
        return httpx.Response(
            200,
            json={
                "value": [{"number": "20000"}],
                "@odata.nextLink": API + CO_PATH + "customers?$skiptoken='20000'",
            },
        )

    router.get(url__startswith=API + CO_PATH + "customers").mock(side_effect=handler)
    async with client(page_size=50_000) as c:
        assert c.page_size == MAX_PAGE_SIZE
        pages = [p async for p in c.iter_pages("customers", {"$select": "number"})]
    assert pages == [[{"number": "20000"}], [{"number": "10000"}]]
    for r in calls:
        # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/server-driven-paging-in-odata-web-services
        assert r.headers["Prefer"] == "odata.maxpagesize=20000"
        # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/developer/devenv-connect-apps-tips
        assert r.headers["Data-Access-Intent"] == "ReadOnly"
    # The next link is followed as given, with every query option it carries.
    assert str(calls[1].url) == API + CO_PATH + "customers?$skiptoken='20000'"


async def test_writes_never_send_read_only_intent(router):
    post = router.post(API + CO_PATH + "customers").respond(201, json={"id": CUSTOMER})
    async with client() as c:
        await write_rows(c, ENTITIES["customers"], [{"displayName": "Adatum"}], action="create")
        assert c.read_headers() == {"Data-Access-Intent": "ReadOnly"}
    assert "Data-Access-Intent" not in post.calls[0].request.headers


async def test_read_scale_out_can_be_off(router):
    get = router.get(url__startswith=API + CO_PATH + "items").respond(200, json={"value": []})
    async with client(read_scale_out=False) as c:
        _ = [p async for p in c.iter_pages("items")]
    assert "Data-Access-Intent" not in get.calls[0].request.headers


def bc_filter(sql: str) -> str | None:
    p = plan_query(sql, ENTITIES, ProfileKind.BC)
    assert not p.is_local, p.local_sql
    return p.scans[0].filter


@pytest.mark.parametrize(
    ("where", "expected"),
    [
        # Strings in single quotes, numbers bare; enums by member name in quotes:
        # `status eq 'Open' and totalAmountExcludingTax gt 1000.00`
        # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/developer/devenv-connect-apps-filtering
        (
            "status = 'Open' AND totalAmountExcludingTax > 1000.00",
            "status eq 'Open' and totalAmountExcludingTax gt 1000.0",
        ),
        # Edm.Date bare: `orderDate ge 2019-05-01`; datetimes in UTC:
        # `lastModifiedDateTime gt 2019-08-18T20:05:51.603Z`
        # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/dynamics-rate-limits
        ("orderDate >= '2019-05-01'", "orderDate ge 2019-05-01"),
        (
            "lastModifiedDateTime > '2019-08-18T20:05:51.603Z'",
            "lastModifiedDateTime gt 2019-08-18T20:05:51.603Z",
        ),
        ("lastModifiedDateTime > '2019-08-18'", "lastModifiedDateTime gt 2019-08-18T00:00:00Z"),
        # GUIDs bare, braces dropped.
        (f"customerId = '{{{CUSTOMER.upper()}}}'", f"customerId eq {CUSTOMER.upper()}"),
        # Enum members with spaces are `_x0020_`-escaped in metadata; the caption matches.
        ("status = 'In Review'", "status eq 'In_x0020_Review'"),
        ("status = 1", "status eq 'In_x0020_Review'"),
        # startswith / endswith / contains are supported functions.
        # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/use-filter-expressions-in-odata-uris
        ("number LIKE '10%'", "startswith(number,'10')"),
        ("customerNumber LIKE '%00'", "endswith(customerNumber,'00')"),
        ("number IN ('1', '2')", "(number eq '1' or number eq '2')"),
        ("customerNumber = 'O''Neil'", "customerNumber eq 'O''Neil'"),
    ],
)
def test_filter_literals(where, expected):
    assert bc_filter(f"SELECT number FROM salesOrders WHERE {where}") == expected


def test_or_across_fields_and_not_run_locally():
    # "you can't use OR operators to apply filters on two different fields" (same page).
    p = plan_query(
        "SELECT number FROM salesOrders WHERE number = '1' OR customerNumber = '2'",
        ENTITIES,
        ProfileKind.BC,
    )
    assert p.is_local and p.scans[0].filter is None
    p = plan_query(
        "SELECT number FROM salesOrders WHERE NOT (number = '1') AND status = 'Open'",
        ENTITIES,
        ProfileKind.BC,
    )
    assert p.is_local and p.scans[0].filter == "status eq 'Open'"


def test_expand_param_and_flatten():
    # `salesOrders?$expand=salesOrderLines` (and nested $select inside $expand).
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/odata-client-performance
    assert expand_param({"salesOrderLines": []}) == "salesOrderLines"
    assert (
        expand_param({"salesOrderLines": ["sequence", "quantity"], "customer": ["number"]})
        == "salesOrderLines($select=sequence,quantity),customer($select=number)"
    )
    records = [
        {
            "@odata.etag": 'W/"1"',
            "id": ORDER,
            "number": "101005",
            "customer": {"number": "10000"},
            "salesOrderLines": [
                {"@odata.etag": 'W/"2"', "sequence": 10000, "quantity": 12},
                {"sequence": 20000, "quantity": 1},
            ],
        },
        {"id": INVOICE, "number": "101006", "customer": None, "salesOrderLines": []},
    ]
    cols, rows, children = flatten(
        records, ["id", "number"], {"salesOrderLines": [], "customer": []}, ["id"]
    )
    assert cols == ["id", "number", "customer_number"]
    assert rows[0] == {"id": ORDER, "number": "101005", "customer_number": "10000"}
    assert rows[1]["customer_number"] is None
    ccols, crows = children["salesOrderLines"]
    assert ccols == ["_parent_id", "sequence", "quantity"]
    assert crows == [
        {"_parent_id": ORDER, "sequence": 10000, "quantity": 12},
        {"_parent_id": ORDER, "sequence": 20000, "quantity": 1},
    ]
    cols, rows, children = flatten(
        records, ["id", "number"], {"salesOrderLines": ["sequence"]}, ["id"], "rows"
    )
    assert children == {} and cols == ["id", "number", "salesOrderLines_sequence"]
    assert [r["salesOrderLines_sequence"] for r in rows] == [10000, 20000, None]


# --- writes --------------------------------------------------------------------------------


async def test_patch_sends_if_match_etag(router):
    # PATCH .../salesOrders({id}) with If-Match (required) and only the changed fields.
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/api/dynamics_salesorder_update
    patch = router.patch(API + CO_PATH + f"salesOrders({ORDER})").respond(
        200,
        json={"id": ORDER, "number": "101005", "lastModifiedDateTime": "2023-09-02T17:49:38.5Z"},
    )
    async with client() as c:
        out = await write_rows(
            c,
            ENTITIES["salesorders"],
            [{"id": ORDER, "status": "In Review"}],
            action="update",
            etags=['W/"JzQ0O0VnQUFBQUo3QlRFQU1BQXdBREFBTUFBQUFBQT09MTswMDsn"'],
        )
    req = patch.calls[0].request
    assert req.headers["If-Match"] == 'W/"JzQ0O0VnQUFBQUo3QlRFQU1BQXdBREFBTUFBQUFBQT09MTswMDsn"'
    assert req.headers["Content-Type"] == "application/json"
    assert json_body(req) == {"status": "In_x0020_Review"}
    assert out.rows[0].result == "updated"


async def test_patch_without_etag_reads_it_first(router):
    get = router.get(API + CO_PATH + f"salesOrders({ORDER})").respond(
        200, json={"@odata.etag": 'W/"fresh"', "id": ORDER}
    )
    patch = router.patch(API + CO_PATH + f"salesOrders({ORDER})").respond(200, json={})
    async with client() as c:
        await write_rows(
            c, ENTITIES["salesorders"], [{"id": ORDER, "number": "S-1"}], action="update"
        )
    assert get.call_count == 1
    assert patch.calls[0].request.headers["If-Match"] == 'W/"fresh"'


async def test_if_match_star_only_when_allowed(router):
    patch = router.patch(API + CO_PATH + f"salesOrders({ORDER})").respond(200, json={})
    async with client() as c:
        await write_rows(
            c,
            ENTITIES["salesorders"],
            [{"id": ORDER, "number": "S-1"}],
            action="update",
            if_match="any",
        )
    assert patch.calls[0].request.headers["If-Match"] == "*"


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (
            412,
            {
                "error": {
                    "code": "BadRequest_InvalidToken",
                    "message": "Could not validate the client concurrency token required by "
                    "the service. Please provide a valid token in the client request.",
                }
            },
        ),
        (
            409,
            {
                "error": {
                    "code": "Request_EntityChanged",
                    "message": "Another user has already changed the record.",
                }
            },
        ),
    ],
)
async def test_etag_conflict_is_explained(router, status, body):
    router.patch(API + CO_PATH + f"salesOrders({ORDER})").respond(status, json=body)
    async with client() as c:
        out = await write_rows(
            c,
            ENTITIES["salesorders"],
            [{"id": ORDER, "number": "S-1"}],
            action="update",
            etags=['W/"stale"'],
        )
    r = out.rows[0]
    assert r.result == "failed" and r.status == status
    assert body["error"]["code"] in r.error
    assert ("etag" in r.error.lower()) or ("If-Match" in r.error)


async def test_json_batch_request_and_documented_response(router):
    # JSON $batch posted to the service root; the documented answer has `"id": null`.
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/use-odata-batch
    response = {
        "responses": [
            {
                "id": None,
                "status": 200,
                "headers": {
                    "content-type": "application/json; odata.metadata=minimal",
                    "odata-version": "4.0",
                },
                "body": {"displayName": "Touring Bicycle v2"},
            },
            {"id": None, "status": 204, "headers": {}},
            {
                "id": None,
                "status": 400,
                "headers": {"content-type": "application/json; odata.metadata=minimal"},
                "body": {
                    "error": {
                        "code": "Unknown",
                        "message": "'Invalid Type' is not an option. The existing options are: "
                        "Inventory,Service,Non-Inventory  CorrelationId:  x.",
                    }
                },
            },
        ]
    }
    route = router.post(API + "$batch").respond(200, json=response)
    star = {"If-Match": "*"}
    reqs = [
        BatchRequest("PATCH", "items(1)", {"displayName": "Touring Bicycle v2"}, star),
        BatchRequest("PATCH", "items(1)/picture(1)/contentValue", {"value": "x"}, star),
        BatchRequest("PATCH", "items(1)", {"type": "Invalid Type"}, star),
    ]
    async with client() as c:
        plain = await c.batch(reqs)
        atomic = await c.batch(reqs, isolation="snapshot")
    first, second = route.calls[0].request, route.calls[1].request
    assert first.headers["Content-Type"] == "application/json"
    assert first.headers["Accept"] == "application/json"
    assert "Isolation" not in first.headers
    assert second.headers["Isolation"] == "snapshot"
    body = json_body(first)
    assert body["requests"][0] == {
        "id": "1",
        "method": "PATCH",
        "url": "items(1)",
        "headers": {"Content-Type": "application/json", "If-Match": "*"},
        "body": {"displayName": "Touring Bicycle v2"},
    }
    assert [r.status for r in plain] == [200, 204, 400]
    assert "not an option" in plain[2].error()
    # With Isolation: snapshot nothing of the batch was kept.
    assert [r.status for r in atomic] == [424, 424, 400]
    assert "rolled back" in atomic[0].error()


async def test_batch_answers_matched_by_id_when_given(router):
    router.post(API + "$batch").respond(
        200,
        json={
            "responses": [
                {"id": "2", "status": 204},
                {"id": "1", "status": 201, "body": {"id": CUSTOMER}},
            ]
        },
    )
    async with client() as c:
        got = await c.batch([BatchRequest("POST", "a", {}), BatchRequest("DELETE", "b")])
    assert [r.status for r in got] == [201, 204]


async def test_deep_insert_body_from_documented_example(router):
    # POST /companies({id})/salesQuotes {"customerId": ..., "salesQuoteLines": [...]}
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/dynamics-rate-limits
    from d365tool.connectors.bc.jobspec import BcLines
    from d365tool.connectors.bc.write import write_rows as bc_write

    post = router.post(API + CO_PATH + "salesQuotes").respond(201, json={"id": INVOICE})

    class Dest:
        type = "bc"
        action = "create"
        lines = BcLines.model_validate(
            {"from": "quote_lines", "nav": "salesquotelines", "link": {"ref": "quote_ref"}}
        )

    lines = [
        {"quote_ref": "Q1", "itemId": ITEM, "quantity": 10},
        {"quote_ref": "Q2", "itemId": ITEM, "quantity": 1},
    ]
    source = [{"ref": "Q1", "customerId": CUSTOMER}]
    async with client() as c:
        out = await bc_write(
            c,
            ENTITIES["salesquotes"],
            [{"customerId": CUSTOMER}],
            dest=Dest(),
            source_rows=source,
            select=lambda t: (["quote_ref", "itemId", "quantity"], lines),
            cache=_Cache(),
        )
    assert json_body(post.calls[0].request) == {
        "customerId": CUSTOMER,
        "salesQuoteLines": [{"itemId": ITEM, "quantity": 10.0}],
    }
    assert out.rows[0].result == "created"


class _Cache:
    async def get(self, name: str):
        return ENTITIES[name.lower()]


async def test_deep_insert_lines_sorted_by_sequence(router):
    from d365tool.connectors.bc.jobspec import BcLines
    from d365tool.connectors.bc.write import write_rows as bc_write

    post = router.post(API + CO_PATH + "salesOrders").respond(201, json={"id": ORDER})

    class Dest:
        type = "bc"
        action = "create"
        lines = BcLines.model_validate(
            {
                "from": "l",
                "nav": "salesOrderLines",
                "link": {"no": "order_no"},
                "columns": {"sequence": "line_no", "lineType": "kind", "itemId": "item"},
            }
        )

    lines = [
        {"order_no": "S1", "line_no": 20000, "kind": "Item", "item": ITEM},
        {"order_no": "S1", "line_no": 10000, "kind": "Fixed Asset", "item": ITEM},
    ]
    async with client() as c:
        await bc_write(
            c,
            ENTITIES["salesorders"],
            [{"customerId": CUSTOMER}],
            dest=Dest(),
            source_rows=[{"no": "S1"}],
            select=lambda t: (["order_no", "line_no", "kind", "item"], lines),
            cache=_Cache(),
        )
    body = json_body(post.calls[0].request)
    assert [x["sequence"] for x in body["salesOrderLines"]] == [10000, 20000]
    assert body["salesOrderLines"][0]["lineType"] == "Fixed_x0020_Asset"


async def test_bound_action_post_on_sales_invoice(router):
    # POST .../companies({id})/salesInvoices({id})/Microsoft.NAV.post -> 204 No Content
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_salesinvoice
    from d365tool.connectors.bc.jobspec import BcInvoke
    from d365tool.connectors.bc.write import write_rows as bc_write

    act = router.post(API + CO_PATH + f"salesInvoices({INVOICE})/Microsoft.NAV.post").respond(204)
    lookup = router.get(url__startswith=API + CO_PATH + "salesInvoices?").respond(
        200, json={"value": [{"id": INVOICE, "@odata.etag": 'W/"1"'}]}
    )

    class Dest:
        type = "bc"
        action = "invoke"
        invoke = BcInvoke(name="post")

    async with client() as c:
        out = await bc_write(
            c,
            ENTITIES["salesinvoices"],
            [{"id": INVOICE}, {"number": "103001"}],
            dest=Dest(),
            source_rows=[{"id": INVOICE}, {"number": "103001"}],
            cache=_Cache(),
            batch_size=1,
            errors="redirect",
        )
    assert [r.result for r in out.rows] == ["invoked", "invalid"]  # row 2 lacks the key
    req = act.calls[0].request
    assert req.method == "POST" and req.content == b""
    assert lookup.call_count == 0
    async with client() as c:
        out = await bc_write(
            c,
            ENTITIES["salesinvoices"],
            [{"number": "103001"}],
            dest=Dest(),
            source_rows=[{"number": "103001"}],
            cache=_Cache(),
            keys=["number"],
        )
    assert out.rows[0].result == "invoked" and lookup.call_count == 1
    assert unquote(str(lookup.calls[0].request.url.params["$filter"])) == "number eq '103001'"


async def test_bound_action_with_parameters(router):
    from d365tool.connectors.bc.jobspec import BcInvoke
    from d365tool.connectors.bc.write import write_rows as bc_write

    act = router.post(API + CO_PATH + f"salesOrders({ORDER})/Microsoft.NAV.shipAndInvoice")
    act.respond(204)

    class Dest:
        type = "bc"
        action = "invoke"
        invoke = BcInvoke(name="shipAndInvoice", params={"a": 1}, param_columns={"b": "B"})

    async with client() as c:
        await bc_write(
            c,
            ENTITIES["salesorders"],
            [{"id": ORDER}],
            dest=Dest(),
            source_rows=[{"id": ORDER, "b": "x"}],
            cache=_Cache(),
        )
    assert json_body(act.calls[0].request) == {"a": 1, "b": "x"}


async def test_dimension_set_line_under_parent(router):
    # POST .../companies({id})/salesOrders({id})/dimensionSetLines
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/api/dynamics_dimensionsetline_create
    from d365tool.connectors.bc.jobspec import BcParent
    from d365tool.connectors.bc.write import write_rows as bc_write

    post = router.post(API + CO_PATH + f"salesOrders({ORDER})/dimensionSetLines").respond(
        201, json={"id": "55c99ea7-bde4-ea11-bbf2-00155df3a615", "code": "BUSINESSGROUP"}
    )

    class Dest:
        type = "bc"
        action = "create"
        parent = BcParent(entity="salesOrders", key_column="order_id")

    async with client() as c:
        out = await bc_write(
            c,
            ENTITIES["dimensionsetlines"],
            [{"code": "BUSINESSGROUP", "valueCode": "HOME"}],
            dest=Dest(),
            source_rows=[{"order_id": ORDER, "code": "BUSINESSGROUP", "valueCode": "HOME"}],
            cache=_Cache(),
        )
    assert json_body(post.calls[0].request) == {"code": "BUSINESSGROUP", "valueCode": "HOME"}
    assert out.rows[0].result == "created"


async def test_document_attachment_then_content_upload(router):
    # 1) POST documentAttachments (fileName, parentType, parentId)
    # 2) PATCH documentAttachments({id})/attachmentContent with the bytes,
    #    Content-Type: application/octet-stream, If-Match: *
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_documentattachment
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/api/dynamics_item_create_picture
    from d365tool.connectors.bc.jobspec import BcContent
    from d365tool.connectors.bc.write import write_rows as bc_write

    att = "d1d1d1d1-0000-0000-0000-000000000001"
    post = router.post(API + CO_PATH + "documentAttachments").respond(
        201, json={"id": att, "fileName": "Invoice_10542.pdf", "byteSize": 0}
    )
    patch = router.patch(API + CO_PATH + f"documentAttachments({att})/attachmentContent")
    patch.respond(204)
    pdf = b"%PDF-1.5 demo"

    class Dest:
        type = "bc"
        action = "create"
        content = BcContent(column="file")

    async with client() as c:
        out = await bc_write(
            c,
            ENTITIES["documentattachments"],
            [{"fileName": "Invoice_10542.pdf", "parentType": "Sales Order", "parentId": ORDER}],
            dest=Dest(),
            source_rows=[{"file": base64.b64encode(pdf).decode()}],
            cache=_Cache(),
        )
    assert json_body(post.calls[0].request) == {
        "fileName": "Invoice_10542.pdf",
        "parentType": "Sales_x0020_Order",
        "parentId": ORDER,
    }
    up = patch.calls[0].request
    assert up.content == pdf
    assert up.headers["Content-Type"] == "application/octet-stream"
    assert up.headers["If-Match"] == "*"
    assert out.rows[0].result == "created"


async def test_attachment_upload_failure_marks_row(router):
    from d365tool.connectors.bc.jobspec import BcContent
    from d365tool.connectors.bc.write import write_rows as bc_write

    att = "d1d1d1d1-0000-0000-0000-000000000002"
    router.post(API + CO_PATH + "documentAttachments").respond(
        201,
        json={
            "id": att,
            "attachmentContent@odata.mediaEditLink": API
            + CO_PATH
            + f"documentAttachments({att})/attachmentContent",
        },
    )
    router.patch(API + CO_PATH + f"documentAttachments({att})/attachmentContent").respond(
        413, json={"error": {"code": "BadRequest", "message": "Request Entity Too Large"}}
    )

    class Dest:
        type = "bc"
        action = "create"
        content = BcContent(column="file")

    async with client() as c:
        out = await bc_write(
            c,
            ENTITIES["documentattachments"],
            [{"fileName": "a.pdf"}],
            dest=Dest(),
            source_rows=[{"file": b"x"}],
            cache=_Cache(),
            errors="redirect",
        )
    assert out.rows[0].result == "failed" and "content not uploaded" in out.rows[0].error


# --- limits and errors -----------------------------------------------------------------------


async def test_429_retry_after_seconds_and_http_date(router):
    # 429 Too Many Requests must be retried after a cool-off; 503 / 502 carry Retry-After.
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/dynamics-rate-limits
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/web-service-troubleshooting
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    when = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    router.get(url__startswith=API + CO_PATH + "items").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(503, headers={"Retry-After": when}),
            httpx.Response(504),
            httpx.Response(200, json={"value": [{"number": "1"}]}),
        ]
    )
    async with client(sleep=sleep) as c:
        pages = [p async for p in c.iter_pages("items")]
        assert c.retries == 3
    assert pages == [[{"number": "1"}]]
    assert waits[0] == 7 and 25 <= waits[1] <= 30 and 3.2 <= waits[2] <= 4.8  # +/- 20 % jitter


def test_retry_after_parsing():
    req = httpx.Request("GET", API)
    assert retry_after(httpx.Response(429, headers={"Retry-After": "2.5"}, request=req)) == 2.5
    assert retry_after(httpx.Response(429, headers={"Retry-After": "soon"}, request=req)) is None
    past = format_datetime(datetime(2001, 1, 1, tzinfo=UTC), usegmt=True)
    assert retry_after(httpx.Response(429, headers={"Retry-After": past}, request=req)) == 0.0


async def test_429_exhausted_explains_limits(router):
    router.get(url__startswith=API + CO_PATH + "items").respond(
        429, json={"error": {"code": "Application_TooManyRequests", "message": "Too many."}}
    )
    async with client(max_retries=1) as c:
        with pytest.raises(ODataError) as e:
            _ = [p async for p in c.iter_pages("items")]
    assert e.value.status == 429 and "6,000 requests per 5 minutes" in e.value.message


@pytest.mark.parametrize(
    ("status", "code", "message", "fix"),
    [
        # Codes and messages from the documented table.
        # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/dynamics-error-codes
        (
            404,
            "BadRequest_ResourceNotFound",
            "Resource not found for the segment 'custs'.",
            "entity set name",
        ),
        (404, "Internal_RecordNotFound", "The Customer does not exist.", "doesn't exist"),
        (
            400,
            "Internal_CompanyNotFound",
            "Can't process the request because the default company can't be found.",
            "company",
        ),
        (400, "Internal_TenantUnavailable", "The tenant 'x' is not accessible", "environment"),
        (409, "Request_EntityChanged", "Another user has already changed the record.", "ETag"),
        (
            400,
            "BadRequest_InvalidToken",
            "Could not validate the client concurrency token.",
            "If-Match",
        ),
        (
            400,
            "BadRequest_MethodNotImplemented",
            "Entity does not support bound actions.",
            "bound action",
        ),
        (
            401,
            "Authentication_InvalidCredentials",
            "The server has rejected the client credentials",
            "Microsoft Entra Applications",
        ),
        (401, None, "", "API.ReadWrite.All"),
        (
            403,
            "Authorization_InsufficientPermissions",
            "You do not have permission.",
            "permission sets",
        ),
        (404, "NoEnvironment", "Environment 'sandbox2' does not exist.", "environment name"),
        (408, None, "Request Timeout", "8 minutes"),
        (504, None, "Gateway Timeout", "smaller"),
        (413, None, "Request Entity Too Large", "20,000"),
    ],
)
def test_error_mapping(status, code, message, fix):
    assert fix in (fix_for(status, code, message) or "")


async def test_error_body_parsed_with_fix(router):
    router.get(url__startswith=API + CO_PATH + "custs").respond(
        404,
        json={
            "error": {
                "code": "BadRequest_ResourceNotFound",
                "message": "Resource not found for the segment 'custs'.  CorrelationId:  x.",
            }
        },
    )
    async with client() as c:
        with pytest.raises(ODataError) as e:
            await c.get(await c.entity_path("custs"))
    assert e.value.code == "BadRequest_ResourceNotFound"
    assert "Resource not found" in e.value.message and "Fix:" in e.value.message


async def test_401_after_token_refresh_explains_s2s_setup(router):
    router.get(url__startswith=API + CO_PATH + "items").respond(401, text="")
    tokens = FakeTokens()
    async with BCClient(profile(), token_provider=tokens, sleep=nosleep) as c:
        with pytest.raises(ODataError) as e:
            await c.get(await c.entity_path("items"))
    assert tokens.calls >= 2  # one refresh before giving up
    assert "Microsoft Entra Applications" in e.value.message


# --- OData V4 web services -----------------------------------------------------------------


async def test_web_service_read_uses_company_name_segment(router):
    get = router.get(url__startswith=ODATA + "Company(").respond(
        200, json={"value": [{"No": "10000", "Name": "Adatum Corporation", "City": "Miami"}]}
    )
    async with client() as c:
        ws = c.web_services()
        assert ws is c.web_services()
        pages = [p async for p in ws.iter_pages("Customer", {"$filter": "City eq 'Miami'"})]
    assert pages[0][0]["No"] == "10000"
    req = get.calls[0].request
    # .../ODataV4/Company('CRONUS%20USA%2C%20Inc.')/Customer?$filter=City eq 'Miami'
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/use-filter-expressions-in-odata-uris
    assert raw_path(req).startswith(
        f"/v2.0/{BC_TENANT}/sandbox/ODataV4/Company('CRONUS%20USA%2C%20Inc.')/Customer?"
    )
    assert req.url.params["$filter"] == "City eq 'Miami'"
    assert req.headers["Data-Access-Intent"] == "ReadOnly"


async def test_web_service_company_from_company_service(router):
    # Without the API, the default `Company` web service lists the companies.
    router.get(ODATA + "Company").respond(
        200, json={"value": [{"Name": "Bjørn Café AS", "Display_Name": "Bjørn Café AS"}]}
    )
    get = router.get(url__startswith=ODATA + "Company('").respond(200, json={"value": []})
    async with BCWebServiceClient(
        profile(company="bjørn café as"), token_provider=FakeTokens(), sleep=nosleep
    ) as ws:
        _ = [p async for p in ws.iter_pages("Customer")]
    assert raw_path(get.calls[0].request).endswith(
        "/ODataV4/Company('Bj%C3%B8rn%20Caf%C3%A9%20AS')/Customer"
    )


async def test_web_service_by_company_id(router):
    get = router.get(url__startswith=ODATA + "Company(Id=").respond(200, json={"value": []})
    async with BCWebServiceClient(
        profile(company=CO), token_provider=FakeTokens(), sleep=nosleep
    ) as ws:
        _ = [p async for p in ws.iter_pages("Customer")]
    assert raw_path(get.calls[0].request).endswith(f"/ODataV4/Company(Id={CO})/Customer")


async def test_web_service_bound_action_and_listing(router):
    # POST <BaseUrl>/ODataV4/Company('<CompanyName>')/SalesInvoiceCopy(<guid>)/NAV.Copy
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/developer/devenv-creating-and-interacting-with-odatav4-bound-action
    act = router.post(url__startswith=ODATA + "Company(").respond(
        201, headers={"Location": ODATA + f"Company('x')/SalesInvoiceCopy({ORDER})"}
    )
    async with client() as c:
        ws = c.web_services()
        rec = await ws.record_path("SalesInvoiceCopy", {"Id": INVOICE}, {"Id": "Edm.Guid"})
        resp = await ws.invoke(rec, "Copy")
        services = await ws.services()
    assert resp.status_code == 201
    assert raw_path(act.calls[0].request).endswith(
        f"/ODataV4/Company('CRONUS%20USA%2C%20Inc.')/SalesInvoiceCopy({INVOICE})/NAV.Copy"
    )
    assert ("Customer", "Customer", "page/query") in services
    assert ("", "Tools_Ping", "codeunit action") in services


def test_metadata_actions_and_navigation():
    meta = parse_service(API_METADATA)
    assert meta.actions_of(meta.entity("salesInvoices")) == ["post", "cancel"]
    assert meta.actions_of(meta.entity("salesOrders")) == ["shipAndInvoice"]
    nav = meta.nav(meta.entity("salesOrders"), "SALESORDERLINES")
    assert nav and nav.collection and nav.target_type == "Microsoft.NAV.salesOrderLine"
    ws = parse_service(WS_METADATA)
    assert ws.actions_of(ws.entity("SalesInvoiceCopy")) == ["Copy"]
    assert ws.unbound == ["Tools_Ping"]


def test_api_bound_action_path():
    c = client()
    assert (
        c.action_path(f"{CO_PATH}salesOrders({ORDER})", "shipAndInvoice")
        == f"{CO_PATH}salesOrders({ORDER})/Microsoft.NAV.shipAndInvoice"
    )


# --- doctor --------------------------------------------------------------------------------


def jwt(claims: dict[str, Any]) -> str:
    def enc(d: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")

    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


class JwtTokens(FakeTokens):
    def __init__(self, claims: dict[str, Any]):
        super().__init__()
        self.token = jwt(claims)

    async def get_token(self) -> str:
        self.calls += 1
        return self.token


async def test_doctor_happy_path(router):
    # Admin center API: GET /admin/{apiVersion}/applications/{applicationFamily}/environments/{name}
    # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/administration/administration-center-api_environments
    p = profile(auth="service-principal", client_id="app", secret_ref="keychain:x/y")
    assert admin_environment_url(p) == (
        "https://api.businesscentral.dynamics.com/admin/v2.29/applications/BusinessCentral/"
        "environments/sandbox"
    )
    router.get(admin_environment_url(p)).respond(
        200,
        json={
            "value": [
                {
                    "name": "sandbox",
                    "type": "Sandbox",
                    "status": "Active",
                    "applicationFamily": "BusinessCentral",
                    "versionDetails": {"version": "26.0"},
                }
            ]
        },
    )
    router.get(url__startswith=API + CO_PATH + "customers").respond(
        200, json={"value": [{"number": "10000"}]}
    )
    router.get(API + f"companies({CO})").respond(200, json={"id": CO})
    router.get(ODATA + "Company('CRONUS%20USA%2C%20Inc.')/Customer?%24top=1").respond(
        200, json={"value": []}
    )
    tokens = JwtTokens(
        {"aud": "https://api.businesscentral.dynamics.com", "roles": ["API.ReadWrite.All"]}
    )
    async with BCClient(p, token_provider=tokens, sleep=nosleep) as c:
        checks = await run_checks(p, c, service="Customer")
    by = {c.title: c for c in checks}
    assert all(c.status in ("ok", "skip") for c in checks), [(c.title, c.status) for c in checks]
    assert "Active" in by["environment"].detail and "26.0" in by["environment"].detail
    assert by["company"].detail.startswith("CRONUS USA, Inc.")
    assert "3 published" in by["web services (ODataV4)"].detail
    assert by["web service Customer"].status == "ok"


async def test_doctor_reports_missing_role_and_refused_api():
    p = profile(auth="service-principal", client_id="app", secret_ref="keychain:x/y")
    tokens = JwtTokens({"aud": "https://api.businesscentral.dynamics.com", "roles": []})
    with respx.mock(assert_all_mocked=True) as r:
        r.get(admin_environment_url(p)).respond(403, json={"error": {"code": "Forbidden"}})
        r.get(API + "companies").respond(
            401, json={"error": {"code": "Authentication_InvalidCredentials", "message": "No."}}
        )
        async with BCClient(p, token_provider=tokens, sleep=nosleep) as c:
            checks = await run_checks(p, c)
    by = {c.title: c for c in checks}
    assert by["token permissions"].status == "warn"
    assert "API.ReadWrite.All" in by["token permissions"].fix
    assert by["environment (admin center API)"].status == "warn"
    assert by["companies"].status == "fail"
    assert "Microsoft Entra Applications" in by["companies"].fix


async def test_doctor_wrong_audience():
    p = profile()
    tokens = JwtTokens({"aud": "https://org.crm.dynamics.com"})
    with respx.mock(assert_all_called=False) as r:
        r.get(url__startswith="https://api.businesscentral.dynamics.com/").respond(
            404, json={"error": {"code": "x", "message": "nope"}}
        )
        async with BCClient(p, token_provider=tokens, sleep=nosleep) as c:
            checks = await run_checks(p, c)
    assert checks[1].title == "token audience" and checks[1].status == "fail"


async def test_count(router):
    get = router.get(url__startswith=API + CO_PATH + "customers").respond(
        200, json={"@odata.count": 42, "value": []}
    )
    async with client() as c:
        assert await c.count("customers", "blocked eq ' '") == 42
    params = get.calls[0].request.url.params
    assert params["$count"] == "true" and params["$top"] == "0"
    assert params["$filter"] == "blocked eq ' '"


async def test_batch_row_errors_carry_the_fix(router):
    router.post(API + "$batch").respond(
        200,
        json={
            "responses": [
                {
                    "id": "1",
                    "status": 409,
                    "body": {
                        "error": {
                            "code": "Request_EntityChanged",
                            "message": "Another user has already changed the record.",
                        }
                    },
                },
                {"id": "2", "status": 204},
            ]
        },
    )
    async with client() as c:
        got = await c.batch([BatchRequest("PATCH", "a", {}), BatchRequest("DELETE", "b")])
    assert "Request_EntityChanged" in got[0].error() and "ETag" in got[0].error()
