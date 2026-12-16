"""FetchXML builder: page, checks, conversions, preview runs, lookup search, job sources."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urlparse

import httpx
import respx
from conftest import BASE, TOKEN
from engine.fixtures import ENTITY_LIST, mock_contact_metadata
from test_query_editor import account_meta, seed_account

from d365tool.jobs.io import load_job
from d365tool.metadata.models import EntityMeta
from d365tool.store import open_store
from d365tool.ui.fetchcheck import check_fetch, type_group
from d365tool.ui.querytools import flatten_records, operator_specs

H = {"X-CSRF-Token": TOKEN}
FORMATTED = "@OData.Community.Display.V1.FormattedValue"
CONTACTS = """<fetch top="10">
  <entity name="contact">
    <attribute name="fullname" />
    <attribute name="gendercode" />
    <order attribute="fullname" />
    <filter type="and">
      <condition attribute="statecode" operator="eq" value="0" />
      <condition attribute="lastname" operator="like" value="Mc%" />
    </filter>
  </entity>
</fetch>"""


def mock_world(mock) -> None:
    mock.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    mock_contact_metadata(mock, BASE)


def post(client, path: str, **data) -> httpx.Response:
    return client.post(path, data={"profile": "dev", **data}, headers=H)


def sent_fetch(route) -> ET.Element:
    q = parse_qs(urlparse(str(route.calls.last.request.url)).query)
    return ET.fromstring(q["fetchXml"][0])


def test_fetch_page_renders(client, jobs_dir):
    (jobs_dir / "load.yaml").write_text("job: load contacts\nprofile: dev\n")
    r = client.get("/fetch?profile=dev")
    assert r.status_code == 200
    t = r.text
    assert "FetchXML builder" in t and 'href="/fetch?profile=dev"' in t and "active" in t
    assert f'"X-CSRF-Token": "{TOKEN}"' in t
    assert "/static/fetchbuilder.js" in t and "/static/vendor/codemirror/xml.min.js" in t
    assert 'role="tablist"' in t and 'id="fb-tree"' in t and 'id="help"' in t
    assert '<option value="load.yaml">load contacts (load.yaml)</option>' in t
    ops = json.loads(t.split('id="fb-operators">', 1)[1].split("</script>", 1)[0])
    assert {"eq", "between", "last-x-days", "eq-userid"} <= {o["op"] for o in ops}
    init = json.loads(t.split('id="fb-init">', 1)[1].split("</script>", 1)[0])
    assert init == {"xml": "", "sql": ""}


def test_fetch_page_escapes_initial_xml(client):
    r = client.get("/fetch", params={"profile": "dev", "xml": "<fetch></script><b>"})
    assert "</script><b>" not in r.text.split('id="fb-init">', 1)[1].split("</script>", 1)[0]
    init = json.loads(r.text.split('id="fb-init">', 1)[1].split("</script>", 1)[0])
    assert init["xml"] == "<fetch></script><b>"


def test_fetch_page_without_profiles(home):
    from starlette.testclient import TestClient

    from d365tool.ui.app import create_app

    c = TestClient(create_app(token=TOKEN))
    r = c.get("/fetch", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "msg err" in r.text


# checks


@respx.mock
def test_validate_ok_and_csrf(client):
    mock_world(respx)
    assert client.post("/api/fetch/validate", data={"fetchxml": CONTACTS}).status_code == 403
    j = post(client, "/api/fetch/validate", fetchxml=CONTACTS).json()
    assert j == {"ok": True, "errors": [], "warnings": [], "findings": []}


@respx.mock
def test_validate_problems(client):
    mock_world(respx)
    bad = """<fetch top="10" page="2">
      <entity name="contact">
        <attribute name="nosuch" />
        <filter>
          <condition attribute="gendercode" operator="sideways" value="1" />
          <condition attribute="lastname" operator="in" />
          <condition attribute="birthdate" operator="last-x-days" value="soon" />
          <condition attribute="gendercode" operator="eq" value="7" />
          <condition attribute="parentcustomerid" operator="eq" value="not-a-guid" />
          <condition entityname="zz" attribute="name" operator="null" />
        </filter>
        <weird />
      </entity>
    </fetch>"""
    j = post(client, "/api/fetch/validate", fetchxml=bad).json()
    errors = "\n".join(j["errors"])
    warnings = "\n".join(j["warnings"])
    assert j["ok"] is False
    assert "top cannot be combined" in errors
    assert "no column 'nosuch'" in errors
    assert "unknown operator 'sideways'" in errors
    assert "'in' needs at least one <value>" in errors
    assert "needs a whole number" in errors
    assert "not a GUID" in errors
    assert "alias 'zz'" in errors
    assert "7 is not one of the column's choices" in warnings
    assert "<weird>" in warnings


@respx.mock
def test_validate_unknown_entity_and_bad_xml(client):
    mock_world(respx)
    j = post(
        client, "/api/fetch/validate", fetchxml='<fetch><entity name="nosuch" /></fetch>'
    ).json()
    assert j["errors"] == ["Unknown table 'nosuch'"]
    j = post(client, "/api/fetch/validate", fetchxml="<fetch><entity").json()
    assert j["ok"] is False and "parse" in j["errors"][0].lower()
    j = post(client, "/api/fetch/validate", fetchxml="<query />").json()
    assert "<fetch>" in j["errors"][0]


def test_check_fetch_aggregates_and_links():
    contact = _contact()
    account = account_meta()
    metas = {"contact": contact, "account": account}
    ops = operator_specs()
    xml = """<fetch aggregate="true">
      <entity name="account">
        <attribute name="name" groupby="true" />
        <attribute name="revenue" alias="total" aggregate="sum" />
        <attribute name="name" alias="total" aggregate="median" />
        <attribute name="createdon" alias="m" groupby="true" dategrouping="month" />
        <attribute name="name" alias="n2" aggregate="avg" />
        <order attribute="name" />
        <link-entity name="contact" from="parentcustomerid" to="nosuch" alias="c"
          link-type="sideways" />
      </entity>
    </fetch>"""
    res = check_fetch(xml, metas, ops)
    errors = "\n".join(res.errors)
    assert "needs an alias" in errors  # first column
    assert "used more than once" in errors
    assert "unknown aggregate 'median'" in errors
    assert "avg needs a number column" in errors
    assert "sorts by a column alias" in errors
    assert "unknown link-type 'sideways'" in errors
    assert "'account' has no column 'nosuch'" in errors
    assert "dategrouping" not in errors
    good = """<fetch aggregate="true"><entity name="account">
      <attribute name="name" alias="n" groupby="true" />
      <attribute name="accountid" alias="cnt" aggregate="count" />
      <order alias="cnt" descending="true" />
      <link-entity name="contact" from="parentcustomerid" to="accountid" alias="c"
        link-type="outer" />
    </entity></fetch>"""
    assert check_fetch(good, metas, ops).errors == []
    plain = (
        '<fetch><entity name="account"><attribute name="name" aggregate="sum" /></entity></fetch>'
    )
    assert "need aggregate=" in "\n".join(check_fetch(plain, metas, ops).errors)
    between = """<fetch><entity name="account"><filter>
      <condition attribute="revenue" operator="between"><value>1</value></condition>
      <condition attribute="createdon" operator="between">
        <value>2025-01-01</value><value>2025-12-31</value>
      </condition>
      <condition attribute="createdon" operator="today" />
      <condition attribute="name" operator="last-x-days" value="3" />
    </filter></entity></fetch>"""
    res = check_fetch(between, metas, ops)
    assert res.errors == ["condition revenue: 'between' needs two <value> elements"]
    assert any("unusual for a string column" in w for w in res.warnings)


def test_type_groups():
    c = _contact()
    groups = {n: type_group(a) for n, a in c.attributes.items()}
    assert groups["fullname"] == "string" and groups["gendercode"] == "option"
    assert groups["birthdate"] == "date" and groups["parentcustomerid"] == "lookup"
    assert groups["contactid"] == "id" and groups["donotemail"] == "bool"


def _contact() -> EntityMeta:
    from engine.fixtures import CONTACT_CORE, LOOKUPS, PICKLISTS

    from d365tool.metadata.cache import parse_entity

    return parse_entity(CONTACT_CORE, PICKLISTS, LOOKUPS)


# conversions


@respx.mock
def test_fetch_to_sql(client):
    mock_world(respx)
    seed_account()
    j = post(client, "/api/fetch/to-sql", fetchxml=CONTACTS).json()
    assert j["ok"] is True
    assert j["sql"].startswith("SELECT TOP 10 fullname, gendercode FROM contact WHERE")
    assert "lastname LIKE 'Mc%'" in j["sql"]
    linked = """<fetch><entity name="contact"><attribute name="fullname" />
      <link-entity name="account" from="accountid" to="parentcustomerid" alias="a"
        link-type="outer">
        <attribute name="name" />
      </link-entity></entity></fetch>"""
    j = post(client, "/api/fetch/to-sql", fetchxml=linked).json()
    assert "LEFT JOIN account AS a ON a.accountid = contact.parentcustomerid" in j["sql"]
    today = (
        '<fetch><entity name="contact"><filter>'
        '<condition attribute="birthdate" operator="today" /></filter></entity></fetch>'
    )
    j = post(client, "/api/fetch/to-sql", fetchxml=today).json()
    assert j["ok"] is False and "today" in j["error"]
    j = post(client, "/api/fetch/to-sql", fetchxml='<fetch><entity name="nosuch" /></fetch>').json()
    assert j["ok"] is False and "nosuch" in j["error"]
    assert client.post("/api/fetch/to-sql", data={"fetchxml": CONTACTS}).status_code == 403


RELATED = """<fetch><entity name="account"><attribute name="name" />
  <filter type="or">
    <condition attribute="revenue" operator="gt" value="1000" />
    <link-entity name="contact" from="parentcustomerid" to="accountid" link-type="any">
      <filter><condition attribute="lastname" operator="like" value="Mc%" /></filter>
    </link-entity>
  </filter>
  <link-entity name="contact" from="parentcustomerid" to="accountid" link-type="not any">
    <filter><condition attribute="nosuch" operator="null" /></filter>
  </link-entity>
</entity></fetch>"""


@respx.mock
def test_builder_routes_handle_links_inside_filters(client):
    mock_world(respx)
    seed_account()
    good = RELATED.replace('attribute="nosuch"', 'attribute="birthdate"')
    j = post(client, "/api/fetch/to-sql", fetchxml=good).json()
    assert j["ok"] is True, j
    assert (
        "OR EXISTS (SELECT 1 FROM contact AS contact1 WHERE contact1.parentcustomerid" in (j["sql"])
    )
    assert "AND NOT EXISTS (SELECT 1 FROM contact AS contact2" in j["sql"]
    assert j["warnings"] == []
    j = post(client, "/api/fetch/validate", fetchxml=RELATED).json()
    assert j["errors"] == ["condition: 'contact' has no column 'nosuch'"]
    (finding,) = j["findings"]
    # <fetch> 0: <entity>, its children: attribute 0, filter 1, link-entity 2 > filter 0 > 0
    assert finding == {
        "level": "error",
        "message": "condition: 'contact' has no column 'nosuch'",
        "path": "0.2.0.0",
    }
    j = post(
        client,
        "/api/sql/to-fetch",
        sql="SELECT name FROM account a WHERE NOT EXISTS "
        "(SELECT 1 FROM contact c WHERE c.parentcustomerid = a.accountid)",
    ).json()
    assert j["ok"] is True
    link = ET.fromstring(j["fetchxml"]).find("entity/filter/link-entity")
    assert link is not None and link.get("link-type") == "not any"


def test_fetch_page_loads_the_model_and_offers_sql(client):
    t = client.get("/fetch?profile=dev").text
    assert t.index("/static/fetchmodel.js") < t.index("/static/fetchbuilder.js")
    assert "Convert to SQL" in t and 'id="fb-run"' in t
    js = client.get("/static/fetchmodel.js")
    assert js.status_code == 200 and "D365FetchModel" in js.text


@respx.mock
def test_sql_to_fetch(client):
    mock_world(respx)
    j = post(
        client,
        "/api/sql/to-fetch",
        sql="SELECT TOP 5 fullname FROM contact WHERE gendercode = 'Male'",
    ).json()
    assert j["ok"] is True
    root = ET.fromstring(j["fetchxml"])
    assert root.get("top") == "5" and root.find("entity").get("name") == "contact"
    cond = root.find(".//condition")
    assert (cond.get("attribute"), cond.get("value")) == ("gendercode", "1")
    j = post(client, "/api/sql/to-fetch", sql="SELECT UPPER(fullname) FROM contact").json()
    assert j["ok"] is False and j["error"]
    j = post(client, "/api/sql/to-fetch", sql=" ").json()
    assert j["ok"] is False and "Enter a SQL" in j["error"]


# preview runs


@respx.mock
def test_run_pages_and_labels(client):
    mock_world(respx)
    route = respx.get(url__startswith=BASE + "contacts").respond(
        json={
            "value": [
                {
                    "@odata.etag": 'W/"1"',
                    "contactid": "c1",
                    "fullname": "Ada Contoso",
                    "gendercode": 2,
                    "gendercode@OData.Community.Display.V1.FormattedValue": "Female",
                    "_parentcustomerid_value": "a1",
                    "_parentcustomerid_value" + FORMATTED: "Contoso Ltd",
                    "revenue": 1000,
                    "revenue@OData.Community.Display.V1.FormattedValue": "1,000.00",
                }
            ],
            "@Microsoft.Dynamics.CRM.morerecords": True,
            "@Microsoft.Dynamics.CRM.totalrecordcount": 120,
        }
    )
    xml = '<fetch><entity name="contact"><attribute name="fullname" /></entity></fetch>'
    assert client.post("/fetch/run", data={"fetchxml": xml}).status_code == 403
    r = post(client, "/fetch/run", fetchxml=xml, page="3", count="25")
    assert r.status_code == 200
    root = sent_fetch(route)
    assert (root.get("count"), root.get("page")) == ("25", "3")
    t = r.text
    assert "Ada Contoso" in t and "Female" in t and "Contoso Ltd" in t
    assert "gendercode (label)" in t and "_parentcustomerid_value (label)" in t
    assert "revenue (label)" not in t and "odata.etag" not in t
    assert "Rows 51-51 of 120" in t and 'data-fetch-page="4"' in t and 'data-fetch-page="2"' in t
    assert route.calls.last.request.headers["Prefer"].startswith("odata.include-annotations")
    with open_store("dev") as s:
        assert any(x["kind"] == "fetch" for x in s.list_runs())
    # top: one request, no paging
    r = post(client, "/fetch/run", fetchxml=CONTACTS, page="1", count="9999")
    root = sent_fetch(route)
    assert root.get("top") == "10" and root.get("count") is None and root.get("page") is None
    assert "data-fetch-page" not in r.text and "1 row" in r.text


@respx.mock
def test_run_errors(client):
    mock_world(respx)
    respx.get(url__startswith=BASE + "contacts").respond(
        400, json={"error": {"code": "0x1", "message": "bad fetch"}}
    )
    xml = '<fetch><entity name="contact" /></fetch>'
    assert "bad fetch" in post(client, "/fetch/run", fetchxml=xml).text
    assert "Build a query" in post(client, "/fetch/run", fetchxml=" ").text
    assert "msg err" in post(client, "/fetch/run", fetchxml="<fetch><entity").text
    assert "msg err" in post(client, "/fetch/run", fetchxml="<fetch><entity/></fetch>").text


def test_flatten_records_columns():
    header, rows = flatten_records(
        [{"a": 1, "statecode": 0, "statecode@OData.Community.Display.V1.FormattedValue": "Active"},
         {"b": "x"}]
    )  # fmt: skip
    assert header == ["a", "statecode", "statecode (label)", "b"]
    assert rows == [[1, 0, "Active", None], [None, None, None, "x"]]


# lookup search


@respx.mock
def test_lookup_search(client):
    mock_world(respx)
    seed_account()
    route = respx.get(url__startswith=BASE + "accounts").respond(
        json={"value": [{"accountid": "a1", "name": "Contoso Ltd"}]}
    )
    j = client.get("/api/fetch/lookup?profile=dev&entity=account&q=cont_o").json()
    assert j == {"entity": "account", "items": [{"id": "a1", "name": "Contoso Ltd"}]}
    root = sent_fetch(route)
    cond = root.find(".//condition")
    assert (cond.get("attribute"), cond.get("operator")) == ("name", "like")
    assert cond.get("value") == "%cont[_]o%"
    assert root.get("top") == "25"
    guid = "6f1c2e3a-0000-4000-8000-000000000001"
    client.get(f"/api/fetch/lookup?profile=dev&entity=account&q={guid}")
    cond = sent_fetch(route).find(".//condition")
    assert (cond.get("attribute"), cond.get("operator"), cond.get("value")) == (
        "accountid",
        "eq",
        guid,
    )
    bad = client.get("/api/fetch/lookup?profile=dev&entity=")
    assert bad.status_code == 400


# use as job source


JOB = """# nightly copy
job: copy accounts
profile: dev

sources:
  existing:   # keep me
    type: csv
    path: ./in.csv
"""


def test_use_in_job_round_trip(client, jobs_dir):
    path = jobs_dir / "copy.yaml"
    path.write_text(JOB)
    data = {"job": "copy.yaml", "source": "crm_contacts", "fetchxml": CONTACTS}
    assert client.post("/fetch/use-in-job", data=data).status_code == 403
    r = client.post("/fetch/use-in-job", data=data, headers=H)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "job": "copy.yaml", "source": "crm_contacts",
                        "url": "/jobs/edit?job=copy.yaml"}  # fmt: skip
    text = path.read_text()
    assert "# nightly copy" in text and "# keep me" in text
    job = load_job(path)
    src = job.sources["crm_contacts"]
    assert src.type == "dataverse" and src.fetchxml.strip() == CONTACTS
    assert (jobs_dir / "copy.yaml.bak").exists()
    dup = client.post("/fetch/use-in-job", data=data, headers=H)
    assert dup.status_code == 400 and "already has a source" in dup.json()["error"]


def test_use_in_job_rejects_bad_input(client, jobs_dir):
    (jobs_dir / "copy.yaml").write_text(JOB)
    base = {"job": "copy.yaml", "source": "s1", "fetchxml": CONTACTS}
    for change, msg in [
        ({"source": "1bad"}, "Source name"),
        ({"job": "../outside.yaml"}, "inside the jobs folder"),
        ({"job": "missing.yaml"}, "no such job"),
        ({"fetchxml": "<fetch"}, "Not well-formed"),
    ]:
        r = client.post("/fetch/use-in-job", data={**base, **change}, headers=H)
        assert r.status_code == 400 and msg in r.json()["error"], change
    assert "s1" not in (jobs_dir / "copy.yaml").read_text()
