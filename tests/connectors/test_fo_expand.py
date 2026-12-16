"""Finance & Operations sources with `$expand` (child tables or one row per line)."""

from __future__ import annotations

import sqlite3

import pytest
import respx
from odatafixtures import FO_ROOT, FakeTokens, fo_client, fo_profile, query

from d365tool.client import DataverseClient
from d365tool.config import Profile
from d365tool.jobs import load_job
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.jobs.validate import check_structure
from d365tool.metadata.models import InMemoryMetadata
from d365tool.store import Store

DV = Profile(url="https://org.crm.dynamics.com")

ORDERS_METADATA = """<?xml version="1.0" encoding="utf-8"?>
<edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
 <edmx:DataServices>
  <Schema Namespace="Microsoft.Dynamics.DataEntities" xmlns="http://docs.oasis-open.org/odata/ns/edm">
   <EntityType Name="SalesOrderHeaderV2">
    <Key><PropertyRef Name="dataAreaId"/><PropertyRef Name="SalesOrderNumber"/></Key>
    <Property Name="dataAreaId" Type="Edm.String" Nullable="false"/>
    <Property Name="SalesOrderNumber" Type="Edm.String" Nullable="false"/>
    <Property Name="OrderingCustomerAccountNumber" Type="Edm.String"/>
    <NavigationProperty Name="SalesOrderLines"
      Type="Collection(Microsoft.Dynamics.DataEntities.SalesOrderLine)"/>
    <NavigationProperty Name="Customer" Type="Microsoft.Dynamics.DataEntities.CustomerV3"/>
   </EntityType>
   <EntityType Name="SalesOrderLine">
    <Key><PropertyRef Name="dataAreaId"/><PropertyRef Name="InventoryLotId"/></Key>
    <Property Name="dataAreaId" Type="Edm.String" Nullable="false"/>
    <Property Name="InventoryLotId" Type="Edm.String" Nullable="false"/>
    <Property Name="ItemNumber" Type="Edm.String"/>
    <Property Name="OrderedSalesQuantity" Type="Edm.Decimal"/>
   </EntityType>
   <EntityType Name="CustomerV3">
    <Key><PropertyRef Name="dataAreaId"/><PropertyRef Name="CustomerAccount"/></Key>
    <Property Name="dataAreaId" Type="Edm.String" Nullable="false"/>
    <Property Name="CustomerAccount" Type="Edm.String" Nullable="false"/>
    <Property Name="OrganizationName" Type="Edm.String"/>
   </EntityType>
   <EntityContainer Name="Resources">
    <EntitySet Name="SalesOrderHeadersV2"
      EntityType="Microsoft.Dynamics.DataEntities.SalesOrderHeaderV2"/>
    <EntitySet Name="SalesOrderLines" EntityType="Microsoft.Dynamics.DataEntities.SalesOrderLine"/>
    <EntitySet Name="CustomersV3" EntityType="Microsoft.Dynamics.DataEntities.CustomerV3"/>
   </EntityContainer>
  </Schema>
 </edmx:DataServices>
</edmx:Edmx>
"""

ORDERS = [
    {
        "dataAreaId": "usmf",
        "SalesOrderNumber": "SO-1",
        "OrderingCustomerAccountNumber": "C1",
        "SalesOrderLines": [
            {"ItemNumber": "A100", "OrderedSalesQuantity": 2},
            {"ItemNumber": "B200", "OrderedSalesQuantity": 1},
        ],
        "Customer": {"OrganizationName": "Contoso"},
    },
    {
        "dataAreaId": "usmf",
        "SalesOrderNumber": "SO-2",
        "OrderingCustomerAccountNumber": "C2",
        "SalesOrderLines": [],
        "Customer": {"OrganizationName": "Fabrikam"},
    },
]

JOB = """
job: fo-orders
sources:
  orders:
    type: fo
    profile: erp
    entity: SalesOrderHeadersV2
    select: [dataAreaId, SalesOrderNumber, OrderingCustomerAccountNumber]
    expand:
      salesorderlines: [ItemNumber, OrderedSalesQuantity]
      Customer: [OrganizationName]
steps:
  - name: lines
    sql: SELECT * FROM orders__SalesOrderLines
"""


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store.sqlite")
    yield s
    s.close()


def table(rep, name):
    con = sqlite3.connect(rep.database)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
    finally:
        con.close()


async def run(yaml_text, store, tmp_path, seen):
    def answer(request):
        seen.append(query(request))
        import httpx

        return httpx.Response(200, json={"value": ORDERS})

    client = DataverseClient(DV, token_provider=FakeTokens(), http2=False)

    def connect(name):
        return fo_profile(), fo_client(fo_profile()), store

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(FO_ROOT + "$metadata").respond(200, text=ORDERS_METADATA)
        router.get(FO_ROOT + "SalesOrderHeadersV2").mock(side_effect=answer)
        try:
            return await run_job(
                load_job(yaml_text),
                profile_name="dv",
                profile=DV,
                store=store,
                client=client,
                options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
                metadata=InMemoryMetadata([]),
                odata_connect=connect,
            )
        finally:
            await client.aclose()


async def test_fo_expand_child_table_and_single_navigation(store, tmp_path):
    seen: list[dict] = []
    rep = await run(JOB, store, tmp_path, seen)
    assert rep.status == "ok", rep.errors
    assert seen[0]["$expand"] == (
        "SalesOrderLines($select=ItemNumber,OrderedSalesQuantity),"
        "Customer($select=OrganizationName)"
    )
    parents = table(rep, "orders")
    assert parents[0]["Customer_OrganizationName"] == "Contoso"
    assert "_etag" not in parents[0]
    lines = table(rep, "lines")
    assert lines == [
        {"_parent_dataAreaId": "usmf", "_parent_SalesOrderNumber": "SO-1", "ItemNumber": "A100",
         "OrderedSalesQuantity": 2},
        {"_parent_dataAreaId": "usmf", "_parent_SalesOrderNumber": "SO-1", "ItemNumber": "B200",
         "OrderedSalesQuantity": 1},
    ]  # fmt: skip
    assert rep.sources["orders"]["children"] == {"SalesOrderLines": 2}


async def test_fo_expand_rows_mode(store, tmp_path):
    job = JOB.replace("      Customer: [OrganizationName]\n", "    expand_mode: rows\n").replace(
        "steps:\n  - name: lines\n    sql: SELECT * FROM orders__SalesOrderLines\n", ""
    )
    seen: list[dict] = []
    rep = await run(job, store, tmp_path, seen)
    assert rep.status == "ok", rep.errors
    rows = table(rep, "orders")
    assert [(r["SalesOrderNumber"], r["SalesOrderLines_ItemNumber"]) for r in rows] == [
        ("SO-1", "A100"),
        ("SO-1", "B200"),
        ("SO-2", None),
    ]


def test_fo_expand_child_tables_are_known_to_the_job():
    job = load_job(JOB)
    findings, st = check_structure(job)
    assert not [f for f in findings if f.level == "error"], findings
    assert "orders__salesorderlines" in {k.lower() for k in job._producers()}


async def test_fo_expand_unknown_navigation(store, tmp_path):
    seen: list[dict] = []
    job = JOB.replace("salesorderlines:", "Lines:").replace("orders__SalesOrderLines", "orders")
    rep = await run(job, store, tmp_path, seen)
    assert rep.status == "failed"
    assert any("no navigation 'Lines'" in e for e in rep.errors)
