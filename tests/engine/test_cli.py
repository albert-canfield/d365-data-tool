from __future__ import annotations

import csv
import json

import httpx
import pytest
import respx
from typer.testing import CliRunner

from d365tool.cli import _common, app
from d365tool.client import DataverseClient

from .conftest import FakeTokens
from .fixtures import ENTITY_LIST, mock_contact_metadata

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
runner = CliRunner()


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    monkeypatch.setattr(
        _common,
        "make_client",
        lambda p: DataverseClient(p, token_provider=FakeTokens(), http2=False),
    )
    for mod in ("auth", "meta", "export", "doctor", "query"):
        monkeypatch.setattr(f"d365tool.cli.{mod}.make_client", _common.make_client, raising=False)


@pytest.fixture
def with_profile():
    r = runner.invoke(app, ["profile", "add", "dev", "--url", "https://org.crm.dynamics.com"])
    assert r.exit_code == 0, r.output


def test_profile_commands():
    assert runner.invoke(app, ["profile", "list"]).exit_code == 0
    r = runner.invoke(app, ["profile", "add", "dev", "--url", "https://org.crm.dynamics.com/"])
    assert r.exit_code == 0
    assert (
        runner.invoke(
            app, ["profile", "add", "dev", "--url", "https://x.crm.dynamics.com"]
        ).exit_code
        == 1
    )
    assert "org.crm.dynamics.com" in runner.invoke(app, ["profile", "list"]).output
    assert "azcli" in runner.invoke(app, ["profile", "show", "dev"]).output
    assert runner.invoke(app, ["profile", "remove", "dev"]).exit_code == 0
    assert runner.invoke(app, ["profile", "show", "dev"]).exit_code == 1


@respx.mock
def test_auth_test(with_profile):
    respx.get(BASE + "WhoAmI").respond(
        json={"UserId": "u-1", "BusinessUnitId": "bu-1", "OrganizationId": "o-1"}
    )
    respx.get(BASE + "systemusers(u-1)").respond(json={"fullname": "Ada Lovelace"})
    respx.get(BASE + "businessunits(bu-1)").respond(json={"name": "Root BU"})
    respx.get(BASE + "organizations(o-1)").respond(json={"name": "Contoso"})
    r = runner.invoke(app, ["auth", "test"])
    assert r.exit_code == 0, r.output
    assert "Ada Lovelace" in r.output and "Root BU" in r.output and "u-1" in r.output


@respx.mock
def test_auth_test_error(with_profile):
    respx.get(BASE + "WhoAmI").respond(403, json={"error": {"code": "0x1", "message": "no role"}})
    r = runner.invoke(app, ["auth", "test"])
    assert r.exit_code == 1
    assert "no role" in r.output


@respx.mock
def test_meta_and_list(with_profile):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    r = runner.invoke(app, ["meta", "contact"])
    assert r.exit_code == 0, r.output
    assert "parentcustomerid" in r.output and "emailkey" in r.output
    r = runner.invoke(app, ["meta", "contact", "--json"])
    assert json.loads(r.output)["entity_set_name"] == "contacts"
    r = runner.invoke(app, ["meta", "--list"])
    assert "accounts" in r.output


@respx.mock
def test_meta_unknown_entity(with_profile):
    respx.route().respond(404, json={"error": {"code": "0x1", "message": "nf"}})
    assert runner.invoke(app, ["meta", "zzz"]).exit_code == 1


@respx.mock
def test_export_csv(with_profile, tmp_path):
    mock_contact_metadata(respx, BASE)
    fmt = "@OData.Community.Display.V1.FormattedValue"
    route = respx.get(BASE + "contacts").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "contactid": "1",
                            "lastname": "A",
                            "gendercode": 1,
                            f"gendercode{fmt}": "Male",
                        }
                    ],
                    "@odata.nextLink": BASE + "contacts?$skiptoken=2",
                },
            ),
            httpx.Response(
                200, json={"value": [{"contactid": "2", "lastname": "B", "gendercode": None}]}
            ),
        ]
    )
    out = tmp_path / "o.csv"
    r = runner.invoke(
        app,
        [
            "export",
            "contact",
            "-o",
            str(out),
            "--select",
            "contactid,lastname,gendercode",
            "--filter",
            "statecode eq 0",
            "--labels",
        ],
    )
    assert r.exit_code == 0, r.output
    req = route.calls[0].request
    assert req.url.params["$select"] == "contactid,lastname,gendercode"
    assert req.url.params["$filter"] == "statecode eq 0"
    rows = list(csv.DictReader(out.open()))
    assert [x["contactid"] for x in rows] == ["1", "2"]
    assert rows[0]["gendercode@label"] == "Male" and rows[1]["gendercode@label"] == ""


@respx.mock
def test_export_top_and_lookup_select(with_profile, tmp_path):
    mock_contact_metadata(respx, BASE)
    route = respx.get(BASE + "contacts").respond(
        json={"value": [{"_parentcustomerid_value": "g1"}, {"_parentcustomerid_value": "g2"}]}
    )
    out = tmp_path / "o.csv"
    r = runner.invoke(
        app, ["export", "contact", "-o", str(out), "--select", "parentcustomerid", "--top", "1"]
    )
    assert r.exit_code == 0, r.output
    assert route.calls[0].request.url.params["$select"] == "_parentcustomerid_value"
    assert len(list(csv.DictReader(out.open()))) == 1


def test_doctor_non_az(tmp_path):
    runner.invoke(
        app,
        [
            "profile",
            "add",
            "sp",
            "--url",
            "https://o.crm.dynamics.com",
            "--auth",
            "managed-identity",
        ],
    )
    r = runner.invoke(app, ["doctor", "--rebuild-cache"])
    assert r.exit_code == 0, r.output
    assert "integrity ok" in r.output and "metadata cache cleared" in r.output


@respx.mock
def test_query_explain(with_profile):
    mock_contact_metadata(respx, BASE)
    r = runner.invoke(app, ["query", "SELECT TOP 5 fullname FROM contact", "--explain"])
    assert r.exit_code == 0, r.output
    assert "<fetch" in r.output and "contacts?" in r.output


@respx.mock
def test_query_pages_to_csv(with_profile, tmp_path):
    mock_contact_metadata(respx, BASE)
    cookie = (
        '<cookie pagingcookie="%253ccookie%2520page%253d%25221%2522%253e%253c%252fcookie%253e" />'
    )
    route = respx.get(BASE + "contacts").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "value": [{"fullname": "Ada", "lastname": "L"}],
                    "@Microsoft.Dynamics.CRM.morerecords": True,
                    "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": cookie,
                },
            ),
            httpx.Response(200, json={"value": [{"fullname": "Bob", "lastname": None}]}),
        ]
    )
    out = tmp_path / "q.csv"
    sql = "SELECT fullname, lastname AS surname FROM contact WHERE statecode = 'Active'"
    r = runner.invoke(app, ["query", sql, "-o", str(out)])
    assert r.exit_code == 0, r.output
    assert route.call_count == 2
    assert 'page="2"' in route.calls[1].request.url.params["fetchXml"]
    rows = list(csv.DictReader(out.open()))
    assert [row["surname"] for row in rows] == ["L", ""]
    assert rows[1]["fullname"] == "Bob"


@respx.mock
def test_query_bad_column(with_profile):
    mock_contact_metadata(respx, BASE)
    r = runner.invoke(app, ["query", "SELECT fulname FROM contact"])
    assert r.exit_code == 1
    assert "fullname" in r.output


def test_profile_set_toggles_writes(with_profile):
    assert runner.invoke(app, ["profile", "set", "dev"]).exit_code == 1
    r = runner.invoke(app, ["profile", "set", "dev", "--allow-writes"])
    assert r.exit_code == 0 and "writes on" in r.output
    assert "yes" in runner.invoke(app, ["profile", "list"]).output
    r = runner.invoke(app, ["profile", "set", "dev", "--read-only"])
    assert "writes off" in r.output
    assert runner.invoke(app, ["profile", "set", "nope", "--read-only"]).exit_code == 1
