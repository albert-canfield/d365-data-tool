from __future__ import annotations

import csv
import json
from pathlib import Path

import httpx
import pytest
import respx
from engine.fixtures import ENTITY_LIST, mock_contact_metadata
from mcp.client import Client

from d365tool.store import open_mcp_store

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"


async def call(server, name, args=None):
    async with Client(server) as c:
        return await c.call_tool(name, args or {})


def payload(res) -> dict | list:
    if res.structured_content is not None:
        sc = res.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) and list(sc) == ["result"] else sc
    return json.loads(res.content[0].text)


def audit_rows():
    with open_mcp_store() as s:
        return s.list_mcp_audit()


def contacts(n):
    return httpx.Response(
        200, json={"value": [{"fullname": f"P{i}", "lastname": f"L{i}"} for i in range(n)]}
    )


async def test_tool_list(server):
    async with Client(server) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    # dev is open with the read and run-control groups; writes stay hidden.
    assert names == {
        "list_profiles",
        "whoami",
        "list_entities",
        "describe_entity",
        "query_sql",
        "explain_sql",
        "validate_job",
        "run_status",
        "fetchxml_to_sql",
        "sql_to_fetchxml",
        "list_jobs",
        "list_flows",
        "list_runs",
        "run_events",
        "data_viewer_rows",
        "dry_run_job",
        "pause_run",
        "resume_run",
        "stop_run",
    }


async def test_list_profiles_hides_secrets(server):
    res = await call(server, "list_profiles")
    assert not res.is_error
    text = json.dumps(payload(res))
    assert "org.crm.dynamics.com" in text and "service-principal" in text
    for secret in ("supersecret", "keychain", "c-1", "t-1"):
        assert secret not in text


@respx.mock
async def test_whoami(server):
    respx.get(BASE + "WhoAmI").respond(
        json={"UserId": "u-1", "BusinessUnitId": "bu-1", "OrganizationId": "o-1"}
    )
    respx.get(BASE + "systemusers(u-1)").respond(json={"fullname": "Ada"})
    respx.get(BASE + "businessunits(bu-1)").respond(json={"name": "Root"})
    respx.get(BASE + "organizations(o-1)").respond(json={"name": "Contoso"})
    info = payload(await call(server, "whoami"))
    assert info["fullname"] == "Ada" and info["organization"] == "Contoso"
    assert "token" not in json.dumps(info).lower()


@respx.mock
async def test_list_and_describe_entity(server):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    lst = payload(await call(server, "list_entities", {"filter": "acc"}))
    assert lst["total"] == 1 and lst["entities"][0]["logical_name"] == "account"
    d = payload(await call(server, "describe_entity", {"entity": "contact"}))
    attrs = {a["name"]: a for a in d["attributes"]}
    assert attrs["parentcustomerid"]["targets"] == ["account", "contact"]
    assert any("Male" in v for v in attrs["gendercode"]["options"].values())
    assert d["keys"] and d["entity_set"] == "contacts"


@respx.mock
async def test_entity_resource(server):
    mock_contact_metadata(respx, BASE)
    async with Client(server) as c:
        res = await c.read_resource("d365://dev/entities/contact")
    assert json.loads(res.contents[0].text)["logical_name"] == "contact"


@respx.mock
async def test_query_inline(server):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(side_effect=[contacts(2)])
    out = payload(
        await call(server, "query_sql", {"sql": "SELECT fullname, lastname FROM contact"})
    )
    assert out["row_count"] == 2 and "file" not in out
    assert out["rows"][0] == {"fullname": "P0", "lastname": "L0"}


@respx.mock
async def test_query_spills_to_csv(server, ctx):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(side_effect=[contacts(5)])
    out = payload(
        await call(server, "query_sql", {"sql": "SELECT fullname, lastname FROM contact"})
    )
    assert out["row_count"] == 5 and len(out["rows"]) == 3
    path = Path(out["file"])
    assert path.parent == ctx.results_dir and path.suffix == ".csv"
    assert len(list(csv.DictReader(path.open(encoding="utf-8", newline="")))) == 5


@respx.mock
async def test_row_cap_cannot_be_exceeded(server):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(side_effect=[contacts(5)])
    sql = "SELECT fullname FROM contact"
    out = payload(await call(server, "query_sql", {"sql": sql, "max_rows": 1000}))
    assert "file" in out and len(out["rows"]) == 3  # server cap (3) wins over the requested 1000


@respx.mock
async def test_query_lower_client_cap(server):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(side_effect=[contacts(2)])
    out = payload(
        await call(server, "query_sql", {"sql": "SELECT fullname FROM contact", "max_rows": 1})
    )
    assert "file" in out and len(out["rows"]) == 1


@respx.mock
async def test_query_columns(server):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(side_effect=[contacts(2)])
    out = payload(
        await call(
            server,
            "query_sql",
            {"sql": "SELECT fullname, lastname FROM contact", "columns": ["LASTNAME"]},
        )
    )
    assert out["columns"] == ["lastname"] and out["rows"][0] == {"lastname": "L0"}
    respx.get(BASE + "contacts").mock(side_effect=[contacts(2)])
    bad = await call(
        server, "query_sql", {"sql": "SELECT fullname FROM contact", "columns": ["nope"]}
    )
    assert bad.is_error and "No column nope" in bad.content[0].text


@respx.mock
async def test_explain(server):
    mock_contact_metadata(respx, BASE)
    out = payload(await call(server, "explain_sql", {"sql": "SELECT TOP 5 fullname FROM contact"}))
    assert "<fetch" in out["explain"]
    assert not any(r.url.path.endswith("/contacts") for r, _ in respx.calls)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM contact WHERE lastname = 'x'",
        "UPDATE contact SET lastname = 'x'",
        "INSERT INTO contact (lastname) VALUES ('x')",
        "DROP TABLE contact",
    ],
)
async def test_non_select_rejected(server, sql):
    res = await call(server, "query_sql", {"sql": sql})
    assert res.is_error
    assert "SELECT" in res.content[0].text or "SQL" in res.content[0].text
    assert audit_rows()[0]["outcome"] == "error"


@respx.mock
async def test_error_mapping(server):
    mock_contact_metadata(respx, BASE)
    bad = await call(server, "query_sql", {"sql": "SELECT fulname FROM contact"})
    assert bad.is_error and "fullname" in bad.content[0].text
    assert "Traceback" not in bad.content[0].text

    respx.get(BASE + "WhoAmI").respond(403, json={"error": {"code": "0x1", "message": "no role"}})
    res = await call(server, "whoami")
    assert res.is_error and "no role" in res.content[0].text

    respx.get(BASE + "EntityDefinitions(LogicalName='zzz')").respond(
        404, json={"error": {"code": "0x1", "message": "nf"}}
    )
    respx.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    res = await call(server, "describe_entity", {"entity": "zzz"})
    assert res.is_error and "zzz" in res.content[0].text

    res = await call(server, "whoami", {"profile": "nope"})
    assert res.is_error and "nope" in res.content[0].text


@respx.mock
async def test_audit_rows(server):
    mock_contact_metadata(respx, BASE)
    respx.get(BASE + "contacts").mock(side_effect=[contacts(1)])
    await call(server, "query_sql", {"sql": "SELECT fullname FROM contact"})
    await call(server, "query_sql", {"sql": "DELETE FROM contact"})
    err, ok = audit_rows()[:2]
    assert ok["tool"] == "query_sql" and ok["outcome"] == "ok" and ok["result_size"] > 0
    assert json.loads(ok["args_json"])["sql"] == "SELECT fullname FROM contact"
    assert ok["duration_ms"] is not None and ok["profile"] == "dev"
    assert err["outcome"] == "error" and err["error"]


def test_compact_entity_drops_system_one_to_many():
    from d365tool.mcp.server import MAX_ONE_TO_MANY, compact_entity
    from d365tool.metadata.models import EntityMeta, RelationshipMeta

    def rel(i: int, attr: str) -> RelationshipMeta:
        return RelationshipMeta(
            schema_name=f"r{i}",
            referenced_entity="systemuser",
            referenced_attribute="systemuserid",
            referencing_entity=f"e{i}",
            referencing_attribute=attr,
        )

    rels = [rel(i, "createdby") for i in range(500)] + [
        rel(1000 + i, "new_reviewer") for i in range(MAX_ONE_TO_MANY + 5)
    ]
    meta = EntityMeta(
        logical_name="systemuser",
        entity_set_name="systemusers",
        primary_id_attribute="systemuserid",
        one_to_many=rels,
    )
    c = compact_entity(meta)
    assert len(c["one_to_many"]) == MAX_ONE_TO_MANY
    assert all(r["referencing"].endswith(".new_reviewer") for r in c["one_to_many"])
    assert c["one_to_many_omitted"] == 505


def test_require_select_allows_set_operations_and_blocks_dml():
    import pytest

    from d365tool.mcp.server import require_select
    from d365tool.sql import SqlTranslationError

    require_select("SELECT a FROM x UNION ALL SELECT a FROM y")
    require_select("WITH c AS (SELECT a FROM x) SELECT * FROM c")
    for dml in ("DELETE FROM x", "UPDATE x SET a = 1", "INSERT INTO x (a) VALUES (1)"):
        with pytest.raises(SqlTranslationError):
            require_select(dml)
