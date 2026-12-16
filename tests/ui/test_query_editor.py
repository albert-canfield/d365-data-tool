"""SQL editor: vendored editor files, metadata JSON, completion context and help data."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import respx
import sqlglot
from conftest import BASE, TOKEN
from engine.fixtures import ENTITY_LIST, label, mock_contact_metadata

from d365tool.config import AuthMode, Profile, save_profiles
from d365tool.metadata.models import AttributeMeta, EntityMeta, OptionMeta, RelationshipMeta
from d365tool.store import open_store
from d365tool.ui.querytools import load_help
from d365tool.ui.sqlcomplete import fuzzy_score, sql_context, tables_in_scope, tokenize

H = {"X-CSRF-Token": TOKEN}
STATIC = Path(__file__).resolve().parents[2] / "src" / "d365tool" / "ui" / "static"
VENDOR = STATIC / "vendor" / "codemirror"
VENDORED = [
    "codemirror.min.js",
    "codemirror.min.css",
    "sql.min.js",
    "xml.min.js",
    "show-hint.min.js",
    "show-hint.min.css",
    "matchbrackets.min.js",
    "closebrackets.min.js",
    "closetag.min.js",
    "xml-fold.min.js",
    "placeholder.min.js",
    "comment.min.js",
]
SECRETS = ("supersecret", "keychain:d365tool", "client-xyz", "tenant-xyz")


def account_meta() -> EntityMeta:
    A = AttributeMeta
    attrs = [
        A(logical_name="accountid", attribute_type="Uniqueidentifier", display_name="Account",
          is_primary_id=True),
        A(logical_name="name", attribute_type="String", display_name="Account Name",
          is_primary_name=True),
        A(logical_name="revenue", attribute_type="Money", display_name="Annual Revenue"),
        A(logical_name="industrycode", attribute_type="Picklist", display_name="Industry",
          options=[OptionMeta(value=1, label="Accounting"),
                   OptionMeta(value=2, label="Agriculture")]),
        A(logical_name="createdon", attribute_type="DateTime", display_name="Created On"),
        A(logical_name="ownerid", attribute_type="Owner", display_name="Owner",
          targets=["systemuser", "team"]),
    ]  # fmt: skip
    return EntityMeta(
        logical_name="account",
        entity_set_name="accounts",
        primary_id_attribute="accountid",
        primary_name_attribute="name",
        display_name="Account",
        attributes={a.logical_name: a for a in attrs},
        one_to_many=[
            RelationshipMeta(
                schema_name="contact_customer_accounts",
                referenced_entity="account",
                referenced_attribute="accountid",
                referencing_entity="contact",
                referencing_attribute="parentcustomerid",
            )
        ],
    )


def seed_account(profile: str = "dev") -> None:
    meta = account_meta()
    with open_store(profile) as s:
        s.put_meta_json("account", "accounts", meta.model_dump_json())


def mock_world(mock) -> None:
    mock.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    mock_contact_metadata(mock, BASE)


def complete(client, sql: str, pos: int | None = None, **kw) -> dict:
    params = {"profile": "dev", "sql": sql, "pos": len(sql) if pos is None else pos, **kw}
    r = client.get("/api/sql/complete", params=params)
    assert r.status_code == 200
    return r.json()


# vendored editor


def test_vendored_files_present_and_real():
    lic = (VENDOR / "LICENSE").read_text()
    assert "MIT License" in lic and "Marijn Haverbeke" in lic
    for name in VENDORED:
        data = (VENDOR / name).read_bytes()
        assert len(data) > 300, name
        head = data[:200].decode("utf-8", "replace")
        assert "<html" not in data[:2000].decode("utf-8", "replace").lower(), name
        if name.endswith(".js"):
            assert head.startswith("!function("), name
        else:
            assert head.startswith(".CodeMirror"), name
    notice = (STATIC.parents[3] / "NOTICE").read_text()
    assert "CodeMirror 5.65.16" in notice and "MIT" in notice


def test_static_assets_served(client):
    for path in ("/static/editor.js", "/static/editor.css", "/static/fetchbuilder.js"):
        assert client.get(path).status_code == 200, path
    for name in VENDORED + ["LICENSE"]:
        assert client.get(f"/static/vendor/codemirror/{name}").status_code == 200, name


def test_query_page_loads_editor(client):
    r = client.get("/query?profile=dev&sql=SELECT%201")
    assert r.status_code == 200
    t = r.text
    for asset in ("codemirror.min.js", "show-hint.min.js", "sql.min.js", "/static/editor.js"):
        assert asset in t
    assert 'id="help"' in t and 'id="help-toggle"' in t and "D365Editor.initQueryPage" in t
    assert 'id="explain-btn"' in t and 'id="run-btn"' in t
    assert f'"X-CSRF-Token": "{TOKEN}"' in t
    # progressive enhancement: the plain form still posts the SQL
    assert re.search(r'<textarea[^>]*name="sql"', t) and ">SELECT 1</textarea>" in t
    assert 'href="/fetch?profile=dev"' in t


# metadata endpoints


@respx.mock
def test_meta_entities_shape_cache_and_no_secrets(client):
    route = respx.get(BASE + "EntityDefinitions").respond(
        json={
            "value": [
                {"LogicalName": "contact", "EntitySetName": "contacts",
                 "DisplayName": label("Contact"), "PrimaryIdAttribute": "contactid",
                 "PrimaryNameAttribute": "fullname"},
                {"LogicalName": "account", "EntitySetName": "accounts",
                 "DisplayName": label("Account"), "PrimaryIdAttribute": "accountid",
                 "PrimaryNameAttribute": "name"},
            ]
        }
    )  # fmt: skip
    r = client.get("/api/meta/entities?profile=dev")
    assert r.status_code == 200
    j = r.json()
    assert j["profile"] == "dev"
    assert j["fields"] == ["logical", "set", "display", "primary_id", "primary_name"]
    assert j["entities"][0] == ["account", "accounts", "Account", "accountid", "name"]
    assert "$select" in str(route.calls[0].request.url) or "%24select" in str(
        route.calls[0].request.url
    )
    for secret in SECRETS:
        assert secret not in r.text
    client.get("/api/meta/entities?profile=dev")
    assert route.call_count == 1  # served from the cache
    # refreshing needs the CSRF token and goes back to the server
    assert client.post("/api/meta/entities?profile=dev").status_code == 403
    assert client.post("/api/meta/entities?profile=dev", headers=H).status_code == 200
    assert route.call_count == 2


@respx.mock
def test_meta_entities_profile_scoped(client, home):
    save_profiles(
        {
            "dev": Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI),
            "uat": Profile(url="https://uat.crm.dynamics.com", auth=AuthMode.AZCLI),
        }
    )
    uat = "https://uat.crm.dynamics.com/api/data/v9.2/"
    respx.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    respx.get(uat + "EntityDefinitions").respond(
        json={"value": [{"LogicalName": "new_project", "EntitySetName": "new_projects"}]}
    )
    dev = client.get("/api/meta/entities?profile=dev").json()
    other = client.get("/api/meta/entities?profile=uat").json()
    assert {r[0] for r in dev["entities"]} == {"account", "contact"}
    assert [r[0] for r in other["entities"]] == ["new_project"]
    assert other["profile"] == "uat"
    bad = client.get("/api/meta/entities?profile=nope")
    assert bad.status_code == 400 and "error" in bad.json()


@respx.mock
def test_meta_entity_detail(client):
    mock_world(respx)
    r = client.get("/api/meta/entity/contact?profile=dev")
    assert r.status_code == 200
    j = r.json()
    assert j["logical_name"] == "contact" and j["entity_set"] == "contacts"
    assert j["primary_id"] == "contactid" and j["primary_name"] == "fullname"
    by = {a["name"]: a for a in j["attributes"]}
    assert by["gendercode"]["options"] == [
        {"value": 1, "label": "Male"},
        {"value": 2, "label": "Female"},
    ]
    assert by["gendercode"]["group"] == "option"
    assert by["parentcustomerid"]["targets"] == ["account", "contact"]
    assert by["parentcustomerid"]["group"] == "lookup"
    assert by["fullname"]["create"] is False and by["fullname"]["read"] is True
    assert by["birthdate"]["datetime_behavior"] == "DateOnly"
    n1 = j["many_to_one"][0]
    assert (n1["entity"], n1["from"], n1["to"]) == ("account", "accountid", "parentcustomerid")
    assert n1["nav"] == "parentcustomerid_account"
    one_n = j["one_to_many"][0]
    assert (one_n["entity"], one_n["from"], one_n["to"]) == (
        "activityparty",
        "partyid",
        "contactid",
    )
    assert j["keys"] == [{"name": "emailkey", "attributes": ["emailaddress1"]}]
    for secret in SECRETS:
        assert secret not in r.text
    # by entity set name too
    assert client.get("/api/meta/entity/contacts?profile=dev").json()["logical_name"] == "contact"


@respx.mock
def test_meta_entity_unknown(client):
    mock_world(respx)
    respx.get(BASE + "EntityDefinitions(LogicalName='nosuch')").respond(
        404, json={"error": {"code": "0x1", "message": "not found"}}
    )
    r = client.get("/api/meta/entity/nosuch?profile=dev")
    assert r.status_code == 404 and "nosuch" in r.json()["error"]


# completion: the context tokenizer


@pytest.mark.parametrize(
    ("sql", "kind", "prefix"),
    [
        ("SELECT * FROM ", "entity", ""),
        ("SELECT * FROM con", "entity", "con"),
        ("SELECT * FROM contact c JOIN ", "entity", ""),
        ("SELECT * FROM contact c LEFT JOIN acc", "entity", "acc"),
        ("SELECT * FROM contact c, ", "entity", ""),
        ("UPDATE ", "entity", ""),
        ("INSERT INTO acc", "entity", "acc"),
        ("DELETE FROM ", "entity", ""),
        ("SELECT ful", "attribute", "ful"),
        ("SELECT * FROM contact WHERE la", "attribute", "la"),
        ("SELECT * FROM contact ORDER BY ", "attribute", ""),
        ("SELECT COUNT(*) FROM contact GROUP BY ", "attribute", ""),
        ("SELECT * FROM contact c ", "keyword", ""),
        ("SELECT * FROM contact c WH", "keyword", "WH"),
        ("SELECT * FROM contact -- note", "none", ""),
        ("SELECT * FROM contact /* open", "none", ""),
        ("SELECT 'abc", "none", "'abc"),
    ],
)
def test_sql_context_kinds(sql, kind, prefix):
    ctx = sql_context(sql, len(sql))
    assert (ctx.kind, ctx.prefix) == (kind, prefix)


def test_sql_context_alias_and_scope():
    sql = "SELECT c. FROM contact c JOIN account AS a ON c.parentcustomerid = a.accountid"
    ctx = sql_context(sql, len("SELECT c."))
    assert ctx.kind == "attribute" and ctx.qualifier == "c"
    assert [(t.entity, t.alias) for t in ctx.tables] == [("contact", "c"), ("account", "a")]
    assert [t.entity for t in ctx.scope()] == ["contact"]
    # a table name works as a qualifier too
    ctx = sql_context("SELECT account. FROM account", len("SELECT account."))
    assert [t.entity for t in ctx.scope()] == ["account"]
    # cursor mid-statement: the replace range covers the whole word
    ctx = sql_context("SELECT fullname FROM contact", 10)
    assert (ctx.prefix, ctx.start, ctx.end) == ("ful", 7, 15)


def test_sql_context_value_positions():
    ctx = sql_context("SELECT * FROM contact WHERE gendercode = ", 41)
    assert (ctx.kind, ctx.attribute, ctx.fallback) == ("value", "gendercode", "attribute")
    sql = "SELECT * FROM contact c WHERE c.statecode IN ('Active', 'In"
    ctx = sql_context(sql, len(sql))
    assert ctx.kind == "value" and ctx.in_string and ctx.prefix == "'In"
    assert (ctx.attribute, ctx.attribute_qualifier) == ("statecode", "c")
    sql = "SELECT * FROM contact WHERE gendercode NOT IN (1, "
    assert sql_context(sql, len(sql)).attribute == "gendercode"
    sql = "SELECT * FROM contact WHERE gendercode <> N'Ma"
    ctx = sql_context(sql, len(sql))
    assert ctx.kind == "value" and ctx.prefix == "N'Ma"


def test_sql_context_statements_and_brackets():
    sql = "SELECT * FROM account; SELECT  FROM [contact] AS x"
    ctx = sql_context(sql, sql.index("  FROM") + 1)
    assert ctx.kind == "attribute"
    assert [(t.entity, t.alias) for t in ctx.tables] == [("contact", "x")]
    toks = tokenize("SELECT dbo.contact.fullname FROM dbo.contact")
    assert [t.entity for t in tables_in_scope([t for t in toks if t.kind != "ws"])] == ["contact"]


def test_fuzzy_score_order():
    assert fuzzy_score("acc", "account") > fuzzy_score("acc", "new_accessory_item")
    assert fuzzy_score("nam", "name") > fuzzy_score("nam", "fullname")
    assert fuzzy_score("ctc", "contact") > 0
    assert fuzzy_score("zz", "contact") == 0
    assert fuzzy_score("", "anything") == 1
    assert fuzzy_score("acc", "x", "Account") > 0  # display name matches


# completion endpoint


@respx.mock
def test_complete_entities(client):
    mock_world(respx)
    j = complete(client, "SELECT * FROM con")
    assert j["context"] == "entity" and j["from"] == 14 and j["to"] == 17
    assert j["items"][0] == {"text": "contact", "label": "Contact", "detail": "contact",
                             "kind": "entity"}  # fmt: skip
    j = complete(client, "SELECT * FROM ")
    assert {i["text"] for i in j["items"]} == {"account", "contact"}
    j = complete(client, "SELECT * FROM contact c JOIN Acc")
    assert j["items"][0]["text"] == "account"


@respx.mock
def test_complete_attributes_with_aliases(client):
    mock_world(respx)
    seed_account()
    sql = "SELECT a. FROM contact c JOIN account a ON c.parentcustomerid = a.accountid"
    j = complete(client, sql, pos=len("SELECT a."))
    assert j["context"] == "attribute"
    names = [i["text"] for i in j["items"]]
    assert "revenue" in names and "fullname" not in names
    rev = next(i for i in j["items"] if i["text"] == "revenue")
    assert rev["type"] == "Money" and rev["detail"] == "Annual Revenue"
    # unqualified with two tables: suggestions carry the alias
    sql = "SELECT ful FROM contact c JOIN account a ON c.parentcustomerid = a.accountid"
    j = complete(client, sql, pos=len("SELECT ful"))
    assert j["items"][0]["text"] == "c.fullname"
    # display names match too
    j = complete(client, "SELECT * FROM contact WHERE birth")
    assert j["items"][0]["text"] == "birthdate"
    j = complete(client, "SELECT * FROM contact WHERE gender")
    assert j["items"][0]["text"] == "gendercode" and j["items"][0]["type"] == "Picklist"


@respx.mock
def test_complete_option_labels(client):
    mock_world(respx)
    j = complete(client, "SELECT * FROM contact WHERE gendercode = ")
    assert j["context"] == "value"
    assert [i["text"] for i in j["items"]] == ["'Male'", "'Female'"]
    assert j["items"][0]["detail"] == "1"
    j = complete(client, "SELECT * FROM contact c WHERE c.statecode IN ('Active', 'In")
    assert [i["text"] for i in j["items"]] == ["'Inactive'"]
    sql = "SELECT * FROM contact WHERE gendercode = 'Fe"
    j = complete(client, sql)
    assert j["items"][0]["text"] == "'Female'" and j["from"] == sql.index("'Fe")
    j = complete(client, "SELECT * FROM contact WHERE donotemail = ")
    assert [i["text"] for i in j["items"]] == ["0", "1"]
    # a column without choices falls back to columns
    j = complete(client, "SELECT * FROM contact WHERE lastname = ful")
    assert j["context"] == "attribute" and j["items"][0]["text"] == "fullname"
    j = complete(client, "SELECT * FROM contact WHERE lastname = 'Mc")
    assert j["context"] == "none" and j["items"] == []


@respx.mock
def test_complete_keywords_and_errors(client):
    mock_world(respx)
    j = complete(client, "SELECT * FROM contact c WH")
    assert j["context"] == "keyword" and j["items"][0]["text"] == "WHERE"
    j = complete(client, "SELECT * FROM contact WHERE fullname = 'x' AN")
    assert any(i["text"] == "AND" for i in j["items"])
    j = complete(client, "SELECT CO")
    assert any(i["text"] == "COUNT(*)" for i in j["items"])
    j = complete(client, "SELECT * FROM contact -- comment")
    assert j["context"] == "none" and j["items"] == []
    # metadata trouble still answers with keywords
    j = complete(client, "SELECT * FROM contact c WH", profile="nope")
    assert "error" in j and j["items"][0]["text"] == "WHERE"


@respx.mock
def test_complete_post_needs_csrf(client):
    mock_world(respx)
    data = {"profile": "dev", "sql": "SELECT * FROM con", "pos": "17"}
    assert client.post("/api/sql/complete", data=data).status_code == 403
    r = client.post("/api/sql/complete", data=data, headers=H)
    assert r.status_code == 200 and r.json()["items"][0]["text"] == "contact"


# help data


def test_help_endpoints(client):
    sql = client.get("/api/help/sql").json()
    fx = client.get("/api/help/fetchxml").json()
    assert client.get("/api/help/nope").status_code == 404
    titles = {s["title"] for s in sql["sections"]}
    assert {"Basics", "Joins", "Aggregates", "Where it runs", "Changing data"} <= titles
    ops = {o["op"] for o in fx["operators"]}
    must = {"eq", "ne", "gt", "ge", "lt", "le", "like", "not-like", "in", "not-in", "null",
            "not-null", "begins-with", "ends-with", "between", "on", "on-or-before",
            "on-or-after", "today", "yesterday", "this-week", "last-x-days", "next-x-days",
            "this-month", "eq-userid", "eq-businessid", "under", "above"}  # fmt: skip
    assert must <= ops
    op_section = next(s for s in fx["sections"] if s["title"] == "Condition operators")
    assert {i["title"] for i in op_section["items"]} == ops
    between = next(i for i in op_section["items"] if i["title"] == "between")
    assert between["snippet"].count("<value>") == 2
    assert 'operator="today" />' in next(
        i["snippet"] for i in op_section["items"] if i["title"] == "today"
    )


def _fill(snippet: str) -> str:
    return re.sub(r"\$\{([^}]*)\}", r"\1", snippet)


def test_help_sql_snippets_parse():
    for sec in load_help("sql")["sections"]:
        for it in sec["items"]:
            if it.get("snippet") and sec["title"] != "Shortcuts":
                sqlglot.parse_one(_fill(it["snippet"]), read="tsql")


def test_help_fetchxml_snippets_well_formed():
    import xml.etree.ElementTree as ET

    for sec in load_help("fetchxml")["sections"]:
        for it in sec["items"]:
            snip = _fill(it.get("snippet") or "").strip()
            if snip.startswith("<") and snip.endswith(">") and not snip.startswith("<fetch "):
                ET.fromstring(snip)
            elif snip.startswith("<fetch") and snip.endswith("</fetch>"):
                ET.fromstring(snip)
