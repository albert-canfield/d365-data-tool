from __future__ import annotations

import csv
import json

import httpx
import pytest
import respx
from odatafixtures import BC_METADATA, FO_METADATA, FO_ROOT, fo_client, fo_profile, query
from typer.testing import CliRunner

from d365tool.config import ProfileKind, save_profiles
from d365tool.connectors.odataquery import plan_query
from d365tool.metadata.odata import parse_csdl
from d365tool.query_runner import explain_odata_query, run_odata_query
from d365tool.sql.errors import SqlTranslationError

FO = {e.name.lower(): e for e in parse_csdl(FO_METADATA)}
BC = {e.name.lower(): e for e in parse_csdl(BC_METADATA)}


def fo(sql: str) -> dict[str, str]:
    p = plan_query(sql, FO, ProfileKind.FO)
    assert not p.is_local, p.local_sql
    return p.scans[0].params()


def bc(sql: str) -> dict[str, str]:
    p = plan_query(sql, BC, ProfileKind.BC)
    assert not p.is_local, p.local_sql
    return p.scans[0].params()


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            "SELECT TOP 10 customeraccount, OrganizationName FROM customersv3 "
            "WHERE dataareaid = 'usmf' AND CreditLimit > 1000 ORDER BY OrganizationName DESC",
            {
                "$select": "CustomerAccount,OrganizationName",
                "$filter": "dataAreaId eq 'usmf' and CreditLimit gt 1000",
                "$orderby": "OrganizationName desc",
                "$top": "10",
            },
        ),
        (
            "SELECT CustomerAccount FROM CustomersV3 WHERE OrganizationName LIKE 'Contoso%'",
            {"$select": "CustomerAccount", "$filter": "OrganizationName eq 'Contoso*'"},
        ),
        (
            "SELECT CustomerAccount FROM CustomersV3 WHERE CustomerGroupId IN ('10', '20') "
            "OR IsOneTimeCustomer = 'yes'",
            {
                "$select": "CustomerAccount",
                "$filter": "(CustomerGroupId eq '10' or CustomerGroupId eq '20') or "
                "IsOneTimeCustomer eq Microsoft.Dynamics.DataEntities.NoYes'Yes'",
            },
        ),
        (
            "SELECT c.CustomerAccount AS acct FROM CustomersV3 c WHERE 500 <= c.CreditLimit "
            "AND c.CustomerGroupId <> '30' AND c.OrganizationName IS NOT NULL "
            "AND CreatedDateTime >= '2024-01-31'",
            {
                "$select": "CustomerAccount",
                "$filter": "CreditLimit ge 500 and CustomerGroupId ne '30' and "
                "OrganizationName ne null and CreatedDateTime ge 2024-01-31T00:00:00Z",
            },
        ),
        ("SELECT * FROM CustomerGroups", {}),
    ],
)
def test_fo_translation(sql, expected):
    assert fo(sql) == expected


def test_bc_translation_uses_functions_and_plain_enums():
    got = bc(
        "SELECT number, displayName FROM customers WHERE displayName LIKE 'Fab%' "
        "AND type = 'person' AND email LIKE '%@fabrikam.com%' AND id = "
        "'{c0000000-0000-0000-0000-000000000001}'"
    )
    assert got["$filter"] == (
        "startswith(displayName,'Fab') and type eq 'Person' and "
        "contains(email,'@fabrikam.com') and id eq c0000000-0000-0000-0000-000000000001"
    )


def test_local_fallback_pushes_what_it_can():
    p = plan_query(
        "SELECT CustomerGroupId, COUNT(*) AS n FROM CustomersV3 "
        "WHERE dataAreaId = 'usmf' AND UPPER(OrganizationName) = 'X' GROUP BY CustomerGroupId",
        FO,
        ProfileKind.FO,
    )
    assert p.is_local
    s = p.scans[0]
    assert s.filter == "dataAreaId eq 'usmf'"
    assert set(s.select) == {"dataAreaId", "OrganizationName", "CustomerGroupId"}
    assert "GROUP BY" in p.local_sql


def test_join_scans_both_entities():
    p = plan_query(
        "SELECT c.CustomerAccount, g.Description FROM CustomersV3 c "
        "JOIN CustomerGroups g ON g.CustomerGroupId = c.CustomerGroupId",
        FO,
        ProfileKind.FO,
    )
    assert [s.entity.name for s in p.scans] == ["CustomersV3", "CustomerGroups"]
    assert all(s.filter is None for s in p.scans)


@pytest.mark.parametrize(
    ("sql", "match"),
    [
        ("SELECT Nope FROM CustomersV3", "no field 'Nope'"),
        ("SELECT * FROM VendorsV2", "No entity"),
        ("DELETE FROM CustomersV3", "Only SELECT"),
        ("SELECT * FROM CustomersV3 WHERE IsOneTimeCustomer = 'maybe'", "not one of"),
    ],
)
def test_translation_errors(sql, match):
    with pytest.raises(SqlTranslationError, match=match):
        plan_query(sql, FO, ProfileKind.FO)


@pytest.fixture
def router():
    with respx.mock(assert_all_mocked=True) as r:
        r.get(FO_ROOT + "$metadata").respond(200, text=FO_METADATA)
        yield r


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))


CUSTOMERS = [
    {"dataAreaId": "usmf", "CustomerAccount": "C1", "OrganizationName": "Contoso",
     "CustomerGroupId": "10", "CreditLimit": 100, "IsOneTimeCustomer": "No"},
    {"dataAreaId": "usmf", "CustomerAccount": "C2", "OrganizationName": "Fabrikam",
     "CustomerGroupId": "10", "CreditLimit": 300, "IsOneTimeCustomer": "Yes"},
    {"dataAreaId": "usmf", "CustomerAccount": "C3", "OrganizationName": "Contoso East",
     "CustomerGroupId": "20", "CreditLimit": 50, "IsOneTimeCustomer": "No"},
]  # fmt: skip


def serve_customers(router) -> list[dict[str, str]]:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q = query(request)
        seen.append(q)
        cols = q.get("$select", "").split(",") if "$select" in q else None
        rows = [{k: v for k, v in r.items() if cols is None or k in cols} for r in CUSTOMERS]
        return httpx.Response(200, json={"value": rows})

    router.get(url__startswith=FO_ROOT + "CustomersV3").mock(side_effect=handler)
    return seen


async def test_run_server_query(router):
    seen = serve_customers(router)
    async with fo_client() as c:
        res = await run_odata_query(
            "fo", fo_profile(), "SELECT TOP 2 CustomerAccount AS acct FROM CustomersV3", client=c
        )
    assert res.header == ["acct"] and res.rows == [["C1"], ["C2"]]
    assert res.backend == "fo" and seen[0]["$top"] == "2"
    assert "CustomersV3?%24select=CustomerAccount" in res.odata


async def test_run_local_query(router):
    seen = serve_customers(router)
    async with fo_client() as c:
        res = await run_odata_query(
            "fo",
            fo_profile(),
            "SELECT CustomerGroupId, COUNT(*) AS n, SUM(CreditLimit) AS total FROM CustomersV3 "
            "GROUP BY CustomerGroupId ORDER BY CustomerGroupId",
            client=c,
        )
    assert res.header == ["CustomerGroupId", "n", "total"]
    assert res.rows == [["10", 2, 400], ["20", 1, 50]]
    assert res.warnings and "$filter" not in seen[0]


async def test_local_row_cap(router):
    serve_customers(router)
    async with fo_client() as c:
        with pytest.raises(SqlTranslationError, match="More than 2 rows"):
            await run_odata_query(
                "fo",
                fo_profile(),
                "SELECT DISTINCT CustomerGroupId FROM CustomersV3",
                client=c,
                max_local_rows=2,
            )


async def test_explain_shows_url(router):
    async with fo_client(fo_profile(cross_company=True)) as c:
        text = await explain_odata_query(
            "fo",
            fo_profile(),
            "SELECT CustomerAccount FROM CustomersV3 WHERE dataAreaId='usmf'",
            client=c,
        )
    assert "GET https://contoso.operations.dynamics.com/data/CustomersV3?" in text
    assert "cross-company=true" in text and "%24filter=dataAreaId+eq+%27usmf%27" in text
    assert "Runs entirely on the server." in text


@pytest.fixture
def cli_profile(monkeypatch):
    from d365tool.connectors import odata

    save_profiles({"fo": fo_profile(company="usmf")})
    monkeypatch.setattr(odata, "open_client", lambda prof, **kw: fo_client(prof))


def test_cli_meta_query_export(router, cli_profile, tmp_path):
    from d365tool.cli import app

    serve_customers(router)
    runner = CliRunner()
    r = runner.invoke(app, ["meta", "CustomersV3", "-p", "fo"])
    assert r.exit_code == 0, r.output
    assert "IsOneTimeCustomer" in r.output and "0=No" in r.output
    r = runner.invoke(app, ["meta", "--list", "--json", "-p", "fo"])
    assert json.loads(r.output) == [
        ["CustomerGroup", "CustomerGroups", None],
        ["CustomerV3", "CustomersV3", None],
    ]
    r = runner.invoke(app, ["meta", "Nope", "-p", "fo"])
    assert r.exit_code == 1 and "No entity" in r.output
    r = runner.invoke(
        app, ["query", "SELECT CustomerAccount FROM CustomersV3 WHERE CreditLimit > 60", "-p", "fo"]
    )
    assert r.exit_code == 0, r.output
    r = runner.invoke(
        app, ["query", "SELECT CustomerAccount FROM CustomersV3", "--explain", "-p", "fo"]
    )
    assert "GEThttps://contoso.operations.dynamics.com/data/CustomersV3" in "".join(
        r.output.split()
    )
    r = runner.invoke(app, ["query", "DELETE FROM CustomersV3", "-p", "fo"])
    assert r.exit_code == 1 and "job destination" in r.output
    out = tmp_path / "c.csv"
    r = runner.invoke(
        app,
        ["export", "customersv3", "-o", str(out), "--select", "customeraccount,creditlimit",
         "-p", "fo"],
    )  # fmt: skip
    assert r.exit_code == 0, r.output
    rows = list(csv.reader(out.open()))
    assert rows[0] == ["CustomerAccount", "CreditLimit"] and rows[1] == ["C1", "100"]


def test_profile_cli_add_and_list(tmp_path):
    from d365tool.cli import app

    runner = CliRunner()
    r = runner.invoke(
        app,
        ["profile", "add", "erp", "--kind", "fo", "--url", "https://contoso.operations.dynamics.com",
         "--cross-company", "--company", "usmf"],
    )  # fmt: skip
    assert r.exit_code == 0, r.output
    r = runner.invoke(
        app,
        ["profile", "add", "fin", "--kind", "bc", "--tenant", "contoso.onmicrosoft.com",
         "--environment", "production", "--company", "CONTOSO"],
    )  # fmt: skip
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["profile", "add", "dv", "--kind", "dataverse"])
    assert r.exit_code == 1 and "--url is required" in r.output
    r = runner.invoke(app, ["profile", "list"])
    assert "fo" in r.output and "bc" in r.output and "production" in r.output
