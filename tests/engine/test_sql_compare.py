"""`d365 query --compare-tds`: the same SELECT through FetchXML and through the TDS endpoint,
compared row for row. Mocks only: respx for the Web API, a fake pyodbc for TDS."""

from __future__ import annotations

import sys
import types
from datetime import datetime
from decimal import Decimal

import httpx
import pytest
import respx
from typer.testing import CliRunner

from d365tool import query_runner, sqlcompare
from d365tool.cli import _common, app
from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile, save_profiles
from d365tool.metadata.models import UnknownEntityError
from d365tool.query_runner import QueryResult, TdsUnavailableError
from d365tool.sql import OutputColumn, SqlTranslationError
from d365tool.sqlcompare import (
    GOLDEN_QUERIES,
    compare_query,
    compare_results,
    compare_tds,
    is_ordered,
    normalize,
    require_select,
)

from .conftest import FakeTokens
from .fixtures import mock_contact_metadata

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
PROFILE = Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI)
ADA = "0000000A-0000-0000-0000-000000000001"
BOB = "0000000B-0000-0000-0000-000000000002"
runner = CliRunner()


def result(header: list[str], rows: list[list], **kw) -> QueryResult:
    cols = [OutputColumn(h, "", None, None, None, h) for h in header]
    return QueryResult(columns=cols, rows=rows, **kw)


def test_values_are_compared_in_one_form():
    assert normalize(ADA) == normalize(ADA.lower()) == ADA.lower()
    assert normalize("2024-03-01T10:15:00Z") == normalize(datetime(2024, 3, 1, 10, 15))
    assert normalize("2024-03-01") == normalize(datetime(2024, 3, 1))
    assert normalize(Decimal("1500.0000")) == normalize(1500) == normalize(1500.0)
    assert normalize(True) == normalize(1)
    assert normalize("Contoso") == "Contoso" and normalize(None) is None


def test_ordered_results_are_compared_row_by_row():
    left = result(["id", "n"], [[ADA, 1], [BOB, 2]])
    assert compare_results(left, result(["ID", "n"], [[ADA.lower(), 1], [BOB, 2]]), True) == []
    swapped = result(["id", "n"], [[BOB, 2], [ADA, 1]])
    diffs = compare_results(left, swapped, True)
    assert len(diffs) == 2 and diffs[0].startswith("row 1:")
    assert compare_results(left, swapped, False) == [], "order-insensitive without ORDER BY"


def test_unordered_differences_list_the_extra_rows():
    left = result(["name"], [["A"], ["A"], ["B"]])
    right = result(["label"], [["A"], ["C"]])
    diffs = compare_results(left, right, False)
    assert diffs[0].startswith("column names differ")
    assert "row count: FetchXML 3 vs TDS 2" in diffs
    assert "only in FetchXML: ('A')" in diffs and "only in FetchXML: ('B')" in diffs
    assert "only in TDS: ('C')" in diffs
    assert compare_results(left, result(["a", "b"], []), False)[0].startswith("columns differ")


def test_only_select_statements_are_compared():
    require_select("SELECT 1")
    for sql in (
        "DELETE FROM contact WHERE lastname = 'x'",
        "UPDATE contact SET lastname = 'x' WHERE contactid = 'y'",
        "SELECT fullname INTO copy FROM contact",
    ):
        with pytest.raises(SqlTranslationError):
            require_select(sql)


def test_golden_queries_are_read_only_and_deterministic():
    names = [n for n, _ in GOLDEN_QUERIES]
    assert len(names) == len(set(names)) >= 20
    for _, sql in GOLDEN_QUERIES:
        require_select(sql)
        if "TOP " in sql.split(" IN ")[0]:
            assert is_ordered(sql), sql


async def test_compare_query_statuses():
    same = result(["n"], [[1]])

    async def ok(sql):
        return same

    async def unknown(sql):
        raise UnknownEntityError("No entity 'lead'.")

    async def tds_refuses(sql):
        raise SqlTranslationError("TDS endpoint error: not supported")

    async def other(sql):
        return result(["n"], [[2]])

    assert (await compare_query("q", "SELECT 1 AS n", ok, ok)).status == "same"
    c = await compare_query("q", "SELECT COUNT(*) AS n FROM lead", unknown, ok)
    assert c.status == "skipped" and "lead" in c.detail
    c = await compare_query("q", "SELECT 1 AS n", ok, tds_refuses)
    assert c.status == "skipped" and c.fetch_rows == 1 and "not supported" in c.detail
    c = await compare_query("q", "SELECT 1 AS n", ok, other)
    assert c.status == "different" and c.differences == [
        "only in FetchXML: (1)",
        "only in TDS: (2)",
    ]
    c = await compare_query("q", "DELETE FROM contact WHERE lastname = 'x'", ok, ok)
    assert c.status == "failed" and "Only SELECT" in c.detail

    async def no_driver(sql):
        raise TdsUnavailableError("no driver")

    with pytest.raises(TdsUnavailableError):
        await compare_query("q", "SELECT 1 AS n", ok, no_driver)


class FakeCursor:
    def __init__(self, log: dict, rows: list[tuple]):
        self.log, self.rows = log, rows
        self.description = [("contactid",), ("fullname",), ("statecodename",)]

    def execute(self, sql: str) -> None:
        self.log.setdefault("sql", []).append(sql)

    def fetchall(self) -> list[tuple]:
        return self.rows

    def fetchmany(self, n: int) -> list[tuple]:
        return self.rows[:n]


def fake_pyodbc(log: dict, rows: list[tuple]) -> types.ModuleType:
    mod = types.ModuleType("pyodbc")

    class Connection:
        def cursor(self) -> FakeCursor:
            return FakeCursor(log, rows)

        def close(self) -> None:
            log["closed"] = log.get("closed", 0) + 1

    mod.connect = lambda cs, attrs_before: Connection()  # type: ignore[attr-defined]
    mod.drivers = lambda: ["ODBC Driver 18 for SQL Server"]  # type: ignore[attr-defined]
    mod.Error = RuntimeError  # type: ignore[attr-defined]
    return mod


SQL = "SELECT TOP 10 contactid, fullname, statecodename FROM contact ORDER BY contactid"
FMT = "@OData.Community.Display.V1.FormattedValue"
WEB_ROWS = [
    {"contactid": ADA.lower(), "fullname": "Ada", "statecode": 0, "statecode" + FMT: "Active"},
    {"contactid": BOB.lower(), "fullname": "Bob", "statecode": 1, "statecode" + FMT: "Inactive"},
]


@pytest.fixture
def web(tmp_path):
    save_profiles({"dev": PROFILE})
    with respx.mock(assert_all_called=False) as router:
        mock_contact_metadata(router, BASE)
        sent: list[httpx.Request] = []

        def contacts(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json={"value": WEB_ROWS})

        router.get(BASE + "contacts").mock(side_effect=contacts)
        yield sent


def client_factory(p: Profile) -> DataverseClient:
    return DataverseClient(p, token_provider=FakeTokens(), http2=False)


async def test_compare_through_fetchxml_and_tds(web, monkeypatch):
    log: dict = {}
    tds_rows = [(ADA, "Ada", "Active"), (BOB, "Bob", "Inactive")]
    monkeypatch.setitem(sys.modules, "pyodbc", fake_pyodbc(log, tds_rows))
    out = await compare_tds(
        "dev", PROFILE, [("q", SQL)], client_factory=client_factory, token_provider=FakeTokens()
    )
    assert [(c.status, c.fetch_rows, c.tds_rows, c.differences) for c in out] == [
        ("same", 2, 2, [])
    ]
    assert log["sql"] == [SQL], "TDS gets the SQL as written"
    assert all(r.method == "GET" for r in web), "nothing is written"
    assert "statecode" in web[0].url.params["fetchXml"]

    tds_rows[1] = (BOB, "Bob", "Active")
    out = await compare_tds(
        "dev", PROFILE, [("q", SQL)], client_factory=client_factory, token_provider=FakeTokens()
    )
    assert out[0].status == "different"
    bob = repr(BOB.lower())
    assert out[0].differences == [
        f"row 2: FetchXML ({bob}, 'Bob', 'Inactive') vs TDS ({bob}, 'Bob', 'Active')"
    ]


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.setattr(_common, "make_client", client_factory)
    monkeypatch.setattr("d365tool.cli.query.make_client", client_factory)
    monkeypatch.setattr(sqlcompare, "build_token_provider", lambda p: FakeTokens())
    monkeypatch.setattr(query_runner, "build_token_provider", lambda p: FakeTokens())


def test_cli_compare_one_query(web, cli, monkeypatch):
    log: dict = {}
    monkeypatch.setitem(
        sys.modules, "pyodbc", fake_pyodbc(log, [(ADA, "Ada", "Active"), (BOB, "Bob", "Inactive")])
    )
    r = runner.invoke(app, ["query", SQL, "--compare-tds"])
    assert r.exit_code == 0, r.output
    assert "same" in r.output and "FetchXML 2 / TDS 2 rows" in r.output
    monkeypatch.setitem(sys.modules, "pyodbc", fake_pyodbc(log, [(ADA, "Ada", "Active")]))
    r = runner.invoke(app, ["query", SQL, "--compare-tds"])
    assert r.exit_code == 1 and "different" in r.output and "row count" in r.output


def test_cli_compare_refuses_writes_and_other_modes(web, cli):
    r = runner.invoke(app, ["query", "DELETE FROM contact WHERE lastname = 'x'", "--compare-tds"])
    assert r.exit_code == 1 and "only runs SELECT" in r.output
    r = runner.invoke(app, ["query", SQL, "--compare-tds", "--execute"])
    assert r.exit_code == 1 and "can't be combined" in r.output


def test_cli_compare_golden_set_skips_what_it_cannot_run(cli, monkeypatch, tmp_path):
    save_profiles({"dev": PROFILE})
    calls: list[str] = []

    async def fake_run_query(name, profile, sql, **kw):
        calls.append(sql)
        if " lead " in sql or "FROM lead" in sql:
            raise UnknownEntityError("No entity 'lead'.")
        return result(["n"], [[1]])

    async def fake_run_tds(profile, sql, **kw):
        if "incident" in sql:
            raise SqlTranslationError("TDS endpoint error: no such table")
        return result(["n"], [[1]])

    monkeypatch.setattr(sqlcompare, "run_query", fake_run_query)
    monkeypatch.setattr(sqlcompare, "run_tds", fake_run_tds)
    r = runner.invoke(app, ["query", "--compare-tds"])
    assert r.exit_code == 0, r.output
    assert len(calls) == len(GOLDEN_QUERIES)
    assert f"{len(GOLDEN_QUERIES) - 2} same, 2 skipped" in r.output
