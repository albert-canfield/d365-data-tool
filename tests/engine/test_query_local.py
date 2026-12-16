"""Query execution: local SQLite remainder, aggregate-limit fallback, DML, FetchXML input, TDS."""

from __future__ import annotations

import sys
import types
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from typer.testing import CliRunner

from d365tool import query_runner
from d365tool.cli import _common, app
from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile, save_profiles
from d365tool.query_runner import LocalRowLimitError, run_query, run_tds, token_struct

from .conftest import FakeTokens
from .fixtures import mock_contact_metadata

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
LIMIT_ERROR = {
    "error": {
        "code": "0x8004e023",
        "message": "AggregateQueryRecordLimit exceeded. The maximum record limit of 50000 "
        "is exceeded. Reduce the number of records.",
    }
}
GUIDS = [f"0000000{i}-0000-0000-0000-000000000000" for i in range(1, 6)]
runner = CliRunner()


def make(p: Profile) -> DataverseClient:
    return DataverseClient(p, token_provider=FakeTokens(), http2=False)


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    monkeypatch.setattr(_common, "make_client", make)
    monkeypatch.setattr("d365tool.cli.query.make_client", make)


def _profile(allow_writes: bool = False) -> Profile:
    return Profile(
        url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI, allow_writes=allow_writes
    )


@pytest.fixture
def dev():
    save_profiles({"dev": _profile()})


@pytest.fixture
def writable():
    save_profiles({"dev": _profile(allow_writes=True)})


def fetch_of(request: httpx.Request) -> str:
    return parse_qs(urlparse(str(request.url)).query)["fetchXml"][0]


def page(records: list[dict], more: bool = False) -> httpx.Response:
    body: dict = {"value": records}
    if more:
        body["@Microsoft.Dynamics.CRM.morerecords"] = True
        body["@Microsoft.Dynamics.CRM.fetchxmlpagingcookie"] = (
            '<cookie pagingcookie="%253ccookie%2520page%253d%25221%2522%253e%253c%252fcookie'
            '%253e" />'
        )
    return httpx.Response(200, json=body)


@respx.mock
async def test_aggregate_limit_falls_back_to_local_aggregation(dev):
    mock_contact_metadata(respx, BASE)
    route = respx.get(BASE + "contacts").mock(
        side_effect=[
            httpx.Response(400, json=LIMIT_ERROR),
            page([{"statecode": 0}, {"statecode": 1}], more=True),
            page([{"statecode": 0}]),
        ]
    )
    res = await run_query(
        "dev",
        _profile(),
        "SELECT statecode, COUNT(*) AS n FROM contact GROUP BY statecode ORDER BY statecode",
        client_factory=make,
    )
    assert res.rows == [[0, 2], [1, 1]]
    assert res.header == ["statecode", "n"]
    assert res.fallback and res.backend == "fetchxml+sqlite" and res.rows_fetched == 3
    assert any("aggregated them locally" in w for w in res.warnings)
    assert 'aggregate="true"' in fetch_of(route.calls[0].request)
    assert "aggregate" not in fetch_of(route.calls[1].request)
    assert 'page="2"' in fetch_of(route.calls[2].request)


@respx.mock
async def test_having_runs_aggregate_on_server_and_filters_locally(dev):
    mock_contact_metadata(respx, BASE)
    route = respx.get(BASE + "contacts").mock(
        return_value=page([{"g0": 0, "a0": 7}, {"g0": 1, "a0": 1}])
    )
    res = await run_query(
        "dev",
        _profile(),
        "SELECT statecode, COUNT(*) AS n FROM contact GROUP BY statecode HAVING COUNT(*) > 1",
        client_factory=make,
    )
    assert res.rows == [[0, 7]] and not res.fallback
    assert 'aggregate="true"' in fetch_of(route.calls[0].request)


@respx.mock
async def test_having_falls_back_too(dev):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(
        side_effect=[
            httpx.Response(400, json=LIMIT_ERROR),
            page([{"statecode": 0}, {"statecode": 0}, {"statecode": 1}]),
        ]
    )
    res = await run_query(
        "dev",
        _profile(),
        "SELECT statecode, COUNT(*) AS n FROM contact GROUP BY statecode HAVING COUNT(*) > 1",
        client_factory=make,
    )
    assert res.rows == [[0, 2]] and res.fallback


@respx.mock
async def test_other_errors_are_not_swallowed(dev):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").respond(400, json={"error": {"code": "0x1", "message": "bad"}})
    with pytest.raises(Exception, match="bad"):
        await run_query(
            "dev",
            _profile(),
            "SELECT statecode, COUNT(*) FROM contact GROUP BY statecode",
            client_factory=make,
        )


@respx.mock
async def test_local_functions_subqueries_and_case_insensitive_compare(dev):
    mock_contact_metadata(respx, BASE)
    rows = [
        {"fullname": "Ada Contoso", "lastname": "contoso", "statecode": 0},
        {"fullname": "Bob Fabrikam", "lastname": "Fabrikam", "statecode": 1},
        {"fullname": "Cy Contoso", "lastname": "CONTOSO", "statecode": 0},
    ]
    respx.get(BASE + "contacts").mock(return_value=page(rows))
    res = await run_query(
        "dev",
        _profile(),
        "SELECT UPPER(fullname) AS name, ROW_NUMBER() OVER (ORDER BY fullname DESC) AS rn "
        "FROM contact WHERE lastname = 'Contoso' OR LEN(fullname) > 100 ORDER BY rn",
        client_factory=make,
    )
    # The OR with a function runs locally, where text compares case-insensitively.
    assert res.rows == [["CY CONTOSO", 1], ["ADA CONTOSO", 2]]


@respx.mock
async def test_union_reads_each_branch(dev):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(
        side_effect=[page([{"lastname": "A"}, {"lastname": "B"}]), page([{"lastname": "B"}])]
    )
    res = await run_query(
        "dev",
        _profile(),
        "SELECT lastname FROM contact WHERE statecode = 0 "
        "EXCEPT SELECT lastname FROM contact WHERE statecode = 1",
        client_factory=make,
    )
    assert res.rows == [["A"]]


@respx.mock
async def test_max_local_rows_and_warning(dev, monkeypatch):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(return_value=page([{"lastname": "x"}] * 3))
    sql = "SELECT UPPER(lastname) FROM contact"
    with pytest.raises(LocalRowLimitError, match="--max-local-rows"):
        await run_query("dev", _profile(), sql, max_local_rows=2, client_factory=make)
    monkeypatch.setattr(query_runner, "LOCAL_WARN_ROWS", 2)
    res = await run_query("dev", _profile(), sql, max_rows=1, client_factory=make)
    assert res.rows == [["X"]] and res.truncated
    assert any("Read more than 2 rows" in w for w in res.warnings)


@respx.mock
async def test_pushed_top_stops_paging(dev):
    mock_contact_metadata(respx, BASE)
    route = respx.get(BASE + "contacts").mock(
        return_value=page([{"lastname": "a"}, {"lastname": "b"}])
    )
    res = await run_query(
        "dev",
        _profile(),
        "SELECT TOP 1 UPPER(lastname) AS l FROM contact ORDER BY lastname",
        client_factory=make,
    )
    assert res.rows == [["A"]]
    assert 'top="1"' in fetch_of(route.calls[0].request)


@respx.mock
def test_cli_query_local_and_explain(dev):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(return_value=page([{"lastname": "contoso"}]))
    r = runner.invoke(app, ["query", "SELECT LEN(lastname) AS n FROM contact"])
    assert r.exit_code == 0, r.output
    assert "1 rows" in r.output
    r = runner.invoke(app, ["query", "SELECT LEN(lastname) AS n FROM contact", "--explain"])
    assert r.exit_code == 0, r.output
    assert "FetchXML scans + local SQLite" in r.output and "T_LEN" in r.output


@respx.mock
def test_cli_max_local_rows(dev):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(return_value=page([{"lastname": "x"}] * 3))
    r = runner.invoke(
        app, ["query", "SELECT UPPER(lastname) FROM contact", "--max-local-rows", "2"]
    )
    assert r.exit_code == 1 and "max-local-rows" in r.output


@respx.mock
def test_cli_from_fetchxml(dev, tmp_path):
    mock_contact_metadata(respx, BASE)
    route = respx.get(BASE + "contacts").mock(return_value=page([{"fullname": "Ada"}]))
    f = tmp_path / "view.xml"
    f.write_text(
        "<fetch count='25'><entity name='contact'><attribute name='fullname'/>"
        "<filter><condition attribute='statecode' operator='eq' value='0'/></filter>"
        "</entity></fetch>"
    )
    r = runner.invoke(app, ["query", "--from-fetchxml", str(f)])
    assert r.exit_code == 0, r.output
    assert "SELECT fullname FROM contact WHERE statecode = 0" in r.output
    assert 'count="25"' in fetch_of(route.calls[0].request)
    assert runner.invoke(app, ["query", "SELECT 1", "--from-fetchxml", str(f)]).exit_code == 1


@respx.mock
def test_cli_update_is_a_dry_run_by_default(dev):
    mock_contact_metadata(respx, BASE)
    reads = respx.get(BASE + "contacts").mock(
        return_value=page([{"contactid": GUIDS[0], "lastname": "contoso"}])
    )
    writes = respx.post(url__startswith=BASE + "contacts").respond(204)
    r = runner.invoke(
        app, ["query", "UPDATE contact SET lastname = UPPER(lastname) WHERE statecode = 0"]
    )
    assert r.exit_code == 0, r.output
    assert "Dry run: nothing written" in r.output and "1 records" in r.output
    assert writes.call_count == 0
    fetch = fetch_of(reads.calls[0].request)
    assert "contactid" in fetch and "statecode" in fetch


@respx.mock
def test_cli_update_execute_writes_through_engine(writable, tmp_path):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(
        return_value=page([{"contactid": g, "lastname": "contoso"} for g in GUIDS[:2]])
    )
    sent: list[dict] = []

    def ok(request: httpx.Request) -> httpx.Response:
        import json

        sent.append(json.loads(request.content))
        return httpx.Response(204)

    route = respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.UpdateMultiple").mock(side_effect=ok)
    r = runner.invoke(
        app,
        [
            "query",
            "UPDATE contact SET lastname = UPPER(lastname) WHERE statecode = 0",
            "--execute",
            "--logs",
            str(tmp_path / "logs"),
        ],
    )
    assert r.exit_code == 0, r.output
    assert route.call_count == 1
    targets = sent[0]["Targets"]
    assert [t["lastname"] for t in targets] == ["CONTOSO", "CONTOSO"]
    assert {t["contactid"] for t in targets} == set(GUIDS[:2])


@respx.mock
def test_cli_delete_execute_needs_writes_and_confirmation(dev, tmp_path, monkeypatch):
    mock_contact_metadata(respx, BASE)
    sql = "DELETE FROM contact WHERE lastname = 'x'"
    r = runner.invoke(app, ["query", sql, "--execute"])
    assert r.exit_code == 1 and "read-only" in r.output

    save_profiles({"dev": _profile(allow_writes=True)})
    monkeypatch.setattr("d365tool.cli.query.DML_CONFIRM_ABOVE", 1)
    respx.get(BASE + "contacts").mock(return_value=page([{"contactid": g} for g in GUIDS[:3]]))
    deletes = respx.delete(url__startswith=BASE + "contacts(").respond(204)
    batch = respx.post(BASE + "$batch").respond(500)
    r = runner.invoke(app, ["query", sql, "--execute"], input="n\n")
    assert r.exit_code == 1 and deletes.call_count == 0 and batch.call_count == 0
    assert "Delete 3 records of contact" in r.output


@respx.mock
def test_cli_dml_guards(dev):
    mock_contact_metadata(respx, BASE)
    r = runner.invoke(app, ["query", "DELETE FROM contact"])
    assert r.exit_code == 1 and "blocked" in r.output
    r = runner.invoke(app, ["query", "SELECT fullname FROM contact", "--execute"])
    assert r.exit_code == 1 and "only applies" in r.output


@respx.mock
def test_cli_insert_values_dry_run(dev):
    mock_contact_metadata(respx, BASE)
    r = runner.invoke(
        app,
        [
            "query",
            "INSERT INTO contact (lastname, gendercode) VALUES ('Contoso', 'Female'), "
            "('Fabrikam', 1)",
        ],
    )
    assert r.exit_code == 0, r.output
    assert "Dry run" in r.output and "2 records" in r.output


async def test_run_query_refuses_dml(dev):
    with pytest.raises(Exception, match="Only SELECT runs here"):
        await run_query("dev", _profile(), "DELETE FROM contact WHERE lastname = 'x'")


class FakeCursor:
    description = [("fullname",), ("n",)]

    def __init__(self, log: dict):
        self.log = log

    def execute(self, sql: str) -> None:
        self.log["sql"] = sql

    def fetchall(self) -> list[tuple]:
        return [("Ada", 1), ("Bob", 2)]

    def fetchmany(self, n: int) -> list[tuple]:
        return self.fetchall()[:n]


class FakeConnection:
    def __init__(self, log: dict):
        self.log = log

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.log)

    def close(self) -> None:
        self.log["closed"] = True


def fake_pyodbc(log: dict, drivers: list[str]) -> types.ModuleType:
    mod = types.ModuleType("pyodbc")

    def connect(cs: str, attrs_before: dict) -> FakeConnection:
        log["cs"], log["attrs"] = cs, attrs_before
        return FakeConnection(log)

    mod.connect = connect  # type: ignore[attr-defined]
    mod.drivers = lambda: drivers  # type: ignore[attr-defined]
    mod.Error = RuntimeError  # type: ignore[attr-defined]
    return mod


async def test_tds_passes_access_token(monkeypatch):
    log: dict = {}
    monkeypatch.setitem(sys.modules, "pyodbc", fake_pyodbc(log, ["ODBC Driver 18 for SQL Server"]))
    res = await run_tds(
        _profile(),
        "SELECT fullname, 1 AS n FROM contact",
        token_provider=FakeTokens(),
        max_rows=1,
    )
    assert res.header == ["fullname", "n"] and res.rows == [["Ada", 1]] and res.truncated
    assert res.backend == "tds" and log["closed"]
    assert "Driver={ODBC Driver 18 for SQL Server}" in log["cs"]
    assert "Server=tcp:org.crm.dynamics.com,5558" in log["cs"]
    assert log["attrs"] == {1256: token_struct("tok")}
    assert token_struct("tok") == b"\x06\x00\x00\x00t\x00o\x00k\x00"


async def test_tds_errors(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyodbc", None)
    with pytest.raises(query_runner.TdsUnavailableError, match="tds"):
        await run_tds(_profile(), "SELECT 1", token_provider=FakeTokens())
    monkeypatch.setitem(sys.modules, "pyodbc", fake_pyodbc({}, ["SQLite3"]))
    with pytest.raises(query_runner.TdsUnavailableError, match="ODBC Driver 18"):
        await run_tds(_profile(), "SELECT 1", token_provider=FakeTokens())
    with pytest.raises(Exception, match="read-only"):
        await run_tds(_profile(), "DELETE FROM contact", token_provider=FakeTokens())


def test_cli_tds(dev, monkeypatch):
    log: dict = {}
    monkeypatch.setitem(sys.modules, "pyodbc", fake_pyodbc(log, ["ODBC Driver 17 for SQL Server"]))
    monkeypatch.setattr(query_runner, "build_token_provider", lambda p: FakeTokens())
    r = runner.invoke(app, ["query", "--tds", "SELECT fullname FROM contact"])
    assert r.exit_code == 0, r.output
    assert "Ada" in r.output and log["sql"] == "SELECT fullname FROM contact"
    monkeypatch.setitem(sys.modules, "pyodbc", None)
    r = runner.invoke(app, ["query", "--tds", "SELECT fullname FROM contact"])
    assert r.exit_code == 1 and "ODBC" in r.output
