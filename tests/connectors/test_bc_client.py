from __future__ import annotations

import httpx
import pytest
import respx
from odatafixtures import (
    BC_METADATA,
    BC_ROOT,
    BC_TENANT,
    COMPANY,
    COMPANY_ID,
    CUST1,
    CUST2,
    bc_client,
    bc_profile,
    json_body,
    query,
)

from d365tool.auth import scope_for
from d365tool.config import ConfigError, Profile
from d365tool.connectors.bc.client import service_root
from d365tool.connectors.odata import BatchRequest
from d365tool.connectors.odatawrite import write_rows
from d365tool.metadata.odata import parse_csdl
from d365tool.query_runner import explain_odata_query, run_odata_query

CUSTOMERS = {e.name: e for e in parse_csdl(BC_METADATA)}["customers"]


@pytest.fixture
def router():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as r:
        r.get(BC_ROOT + "companies").respond(
            200,
            json={
                "value": [
                    {"id": COMPANY_ID, "name": "CONTOSO", "displayName": "Contoso Ltd."},
                    {"id": "b0b0b0b0-0000-0000-0000-000000000000", "name": "FABRIKAM"},
                ]
            },
        )
        r.get(BC_ROOT + "$metadata").respond(200, text=BC_METADATA)
        yield r


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))


def test_profile_defaults_scope_and_roots():
    p = bc_profile()
    assert p.url == "https://api.businesscentral.dynamics.com"
    assert scope_for(p) == "https://api.businesscentral.dynamics.com/.default"
    assert service_root(p) == BC_ROOT
    custom = bc_profile(api="contoso/sales/v1.0")
    assert service_root(custom).endswith("/sandbox/api/contoso/sales/v1.0/")
    with pytest.raises(ValueError, match="tenant and environment"):
        Profile(kind="bc", tenant=BC_TENANT, allow_writes=True)
    with pytest.raises(ValueError, match="publisher/group/version"):
        bc_profile(api="v2.0")


async def test_company_by_name_or_display_name(router):
    async with bc_client(bc_profile(company="contoso ltd.")) as c:
        assert await c.entity_path("customers") == COMPANY + "customers"
    async with bc_client(bc_profile(company=COMPANY_ID.upper())) as c:
        assert await c.company_id() == COMPANY_ID
    async with bc_client(bc_profile(company="Nope")) as c:
        with pytest.raises(ConfigError, match="CONTOSO, FABRIKAM"):
            await c.company_id()


async def test_paging_and_503_retry(router):
    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(503)
        if "skip" in str(request.url):
            return httpx.Response(200, json={"value": [{"number": "C2"}]})
        assert query(request)["$filter"] == "startswith(displayName,'Con')"
        return httpx.Response(
            200,
            json={
                "value": [{"number": "C1"}],
                "@odata.nextLink": BC_ROOT + COMPANY + "customers?$skiptoken=skip",
            },
        )

    router.get(url__startswith=BC_ROOT + COMPANY + "customers").mock(side_effect=handler)
    async with bc_client() as c:
        res = await run_odata_query(
            "bc",
            bc_profile(),
            "SELECT number FROM customers WHERE displayName LIKE 'Con%'",
            client=c,
        )
        assert c.retries == 1
    assert res.rows == [["C1"], ["C2"]]


async def test_explain_includes_company_path(router):
    async with bc_client() as c:
        text = await explain_odata_query("bc", bc_profile(), "SELECT * FROM items", client=c)
    assert f"GET {BC_ROOT}{COMPANY}items" in text


async def test_json_batch_writes_with_if_match(router):
    sent: list[dict] = []

    def batch(request: httpx.Request) -> httpx.Response:
        body = json_body(request)
        sent.append(body)
        out = []
        for r in body["requests"]:
            if r["method"] == "POST":
                out.append({"id": r["id"], "status": 201, "body": {"id": CUST2, **r["body"]}})
            elif r["body"].get("displayName") == "bad":
                out.append(
                    {
                        "id": r["id"],
                        "status": 400,
                        "body": {"error": {"code": "BadRequest", "message": "Bad name"}},
                    }
                )
            else:
                out.append({"id": r["id"], "status": 200, "body": r["body"]})
        return httpx.Response(200, json={"responses": list(reversed(out))})

    router.post(BC_ROOT + "$batch").mock(side_effect=batch)
    rows = [
        {"id": CUST1, "displayName": "Contoso", "type": 1},
        {"id": CUST2, "displayName": "bad"},
    ]
    async with bc_client(bc_profile(allow_writes=True)) as c:
        out = await write_rows(
            c,
            CUSTOMERS,
            rows,
            action="update",
            etags=['W/"JzE7Jw=="', None],
            errors="redirect",
            if_match="any",
        )
    reqs = sent[0]["requests"]
    assert reqs[0]["url"] == f"{COMPANY}customers({CUST1})"
    assert reqs[0]["method"] == "PATCH" and reqs[0]["headers"]["If-Match"] == 'W/"JzE7Jw=="'
    assert reqs[0]["body"] == {"displayName": "Contoso", "type": "Person"}
    assert reqs[1]["headers"]["If-Match"] == "*"
    assert [r.result for r in out.rows] == ["updated", "failed"]
    assert out.rows[1].error == "BadRequest: Bad name" and out.requests == 1


async def test_upsert_by_number_looks_up_then_writes(router):
    def lookup(request: httpx.Request) -> httpx.Response:
        flt = query(request)["$filter"]
        if flt == "number eq 'C1'":
            return httpx.Response(200, json={"value": [{"id": CUST1, "@odata.etag": 'W/"e1"'}]})
        return httpx.Response(200, json={"value": []})

    router.get(url__startswith=BC_ROOT + COMPANY + "customers?").mock(side_effect=lookup)
    patch = router.patch(BC_ROOT + COMPANY + f"customers({CUST1})").respond(200, json={"id": CUST1})
    post = router.post(BC_ROOT + COMPANY + "customers").respond(201, json={"id": CUST2})
    rows = [{"number": "C1", "displayName": "Contoso"}, {"number": "C9", "displayName": "New"}]
    async with bc_client(bc_profile(allow_writes=True)) as c:
        out = await write_rows(c, CUSTOMERS, rows, action="upsert", keys=["number"], batch_size=1)
    assert [r.result for r in out.rows] == ["updated", "created"]
    assert patch.calls[0].request.headers["If-Match"] == 'W/"e1"'
    assert json_body(patch.calls[0].request) == {"displayName": "Contoso"}
    assert json_body(post.calls[0].request) == {"number": "C9", "displayName": "New"}
    assert out.rows[1].key == CUST2


async def test_batch_part_429_is_resent_alone(router):
    def batch(request: httpx.Request) -> httpx.Response:
        reqs = json_body(request)["requests"]
        return httpx.Response(
            200,
            json={
                "responses": [
                    {"id": reqs[0]["id"], "status": 204},
                    {"id": reqs[1]["id"], "status": 429, "body": {"error": {"message": "busy"}}},
                ]
            },
        )

    router.post(BC_ROOT + "$batch").mock(side_effect=batch)
    single = router.delete(BC_ROOT + COMPANY + f"customers({CUST2})").respond(204)
    async with bc_client(bc_profile(allow_writes=True)) as c:
        out = await write_rows(
            c, CUSTOMERS, [{"id": CUST1}, {"id": CUST2}], action="delete", if_match="any"
        )
    assert [r.result for r in out.rows] == ["deleted", "deleted"]
    assert single.call_count == 1 and out.requests == 2


def test_batch_request_shape():
    r = BatchRequest("PATCH", "customers(1)", {"a": 1}, {"If-Match": "*"})
    assert r.headers == {"If-Match": "*"}
