"""Business Central job features end to end through the runner (respx mocks only):
$expand flattening, web services, deep insert, bound actions, transactional batches."""

from __future__ import annotations

import httpx
import pytest
import respx
from odatafixtures import FakeTokens, bc_client, json_body
from test_bc_contract import (
    API,
    API_METADATA,
    CO,
    CO_PATH,
    COMPANIES,
    CUSTOMER,
    INVOICE,
    ITEM,
    ODATA,
    ORDER,
    WS_METADATA,
    profile,
)

from d365tool.client import DataverseClient
from d365tool.config import Profile
from d365tool.jobs import load_job
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.metadata.models import InMemoryMetadata
from d365tool.store import Store

DV = Profile(url="https://org.crm.dynamics.com")
PROF = profile(allow_writes=True)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store.sqlite")
    yield s
    s.close()


@pytest.fixture
def router():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as r:
        r.get(API + "companies").respond(200, json=COMPANIES)
        r.get(API + "$metadata").respond(200, text=API_METADATA)
        r.get(ODATA + "$metadata").respond(200, text=WS_METADATA)
        yield r


async def go(job: str, store, tmp_path, **kw):
    client = DataverseClient(DV, token_provider=FakeTokens(), http2=False)
    try:
        return await run_job(
            load_job(job),
            profile_name="dv",
            profile=DV,
            store=store,
            client=client,
            options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", **kw),
            metadata=InMemoryMetadata([]),
            odata_connect=lambda name: (PROF, bc_client(PROF), store),
        )
    finally:
        await client.aclose()


ORDERS = {
    "value": [
        {
            "@odata.etag": 'W/"1"',
            "id": ORDER,
            "number": "101005",
            "salesOrderLines": [
                {"sequence": 10000, "lineObjectNumber": "1996-S", "quantity": 12},
                {"sequence": 20000, "lineObjectNumber": "1900-S", "quantity": 2},
            ],
        }
    ]
}


async def test_expand_rows_mode_through_runner(router, store, tmp_path):
    get = router.get(url__startswith=API + CO_PATH + "salesOrders").respond(200, json=ORDERS)
    job = """
job: expand
sources:
  orders:
    type: bc
    profile: fin
    entity: salesOrders
    select: [id, number]
    expand: {salesOrderLines: [sequence, lineObjectNumber, quantity]}
    expand_mode: rows
destinations:
  - {type: csv, from: orders, path: lines.csv}
"""
    rep = await go(job, store, tmp_path)
    assert rep.status in ("ok", "succeeded", "completed"), rep
    req = get.calls[0].request
    expand = "salesOrderLines($select=sequence,lineObjectNumber,quantity)"
    assert req.url.params["$expand"] == expand
    assert req.url.params["$select"] == "id,number"
    assert req.headers["Data-Access-Intent"] == "ReadOnly"
    text = (tmp_path / "lines.csv").read_text(encoding="utf-8-sig").splitlines()
    assert text[0] == (
        "id,number,salesOrderLines_sequence,salesOrderLines_lineObjectNumber,"
        "salesOrderLines_quantity"
    )
    assert text[1:] == [f"{ORDER},101005,10000,1996-S,12", f"{ORDER},101005,20000,1900-S,2"]


async def test_expand_child_table_from_read_source(router):
    from d365tool.connectors.bc.read import child_tables, read_source
    from d365tool.jobs.models import ODataSource

    router.get(url__startswith=API + CO_PATH + "salesOrders").respond(200, json=ORDERS)
    src = ODataSource.model_validate(
        {"type": "bc", "entity": "salesOrders", "select": ["id", "number"],
         "expand": ["salesOrderLines"]}
    )  # fmt: skip
    tables: dict[str, tuple[list[str], list[dict]]] = {}
    info: dict = {}

    class Cache:
        async def get(self, name):
            from test_bc_contract import ENTITIES

            return ENTITIES[name.lower()]

    async with bc_client(PROF) as c:
        cols, rows = await read_source(
            c, Cache(), "orders", src, info, lambda n, cs, rs: tables.update({n: (cs, rs)})
        )
    assert cols == ["id", "number", "_etag"] and rows[0]["_etag"] == 'W/"1"'
    ccols, crows = tables["orders__salesOrderLines"]
    assert ccols == ["_parent_id", "sequence", "lineObjectNumber", "quantity"]
    assert [r["sequence"] for r in crows] == [10000, 20000]
    assert info["children"] == {"salesOrderLines": 2}
    assert child_tables({"orders": src}) == {"orders__salesOrderLines": "orders"}


async def test_web_service_source_and_update(router, store, tmp_path):
    seg = "Company('CRONUS%20USA%2C%20Inc.')"
    router.get(url__startswith=ODATA + seg + "/Customer?").respond(
        200,
        json={"value": [{"@odata.etag": 'W/"c1"', "No": "10000", "Name": "Adatum", "City": "x"}]},
    )
    patch = router.patch(ODATA + seg + "/Customer('10000')").respond(200, json={})
    job = """
job: ws
sources:
  custs: {type: bc, profile: fin, service: Customer, select: [No, Name], read_scale_out: false}
steps:
  - name: renamed
    sql: SELECT No, upper(Name) AS Name, _etag FROM custs
destinations:
  - {type: bc, profile: fin, service: Customer, from: renamed, action: update, etag_column: _etag}
"""
    rep = await go(job, store, tmp_path)
    assert rep.status in ("ok", "succeeded", "completed"), rep
    req = patch.calls[0].request
    assert req.headers["If-Match"] == 'W/"c1"'
    assert json_body(req) == {"Name": "ADATUM"}


async def test_deep_insert_in_transactional_batch(router, store, tmp_path):
    (tmp_path / "orders.csv").write_text(f"ref,customerId\nA,{CUSTOMER}\nB,{CUSTOMER}\n")
    (tmp_path / "lines.csv").write_text(
        f"order_ref,itemId,quantity,sequence\nA,{ITEM},3,20000\nA,{ITEM},1,10000\n"
        f"B,{ITEM},5,10000\n"
    )
    sent: list[httpx.Request] = []

    def batch(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        reqs = json_body(request)["requests"]
        return httpx.Response(
            200,
            json={
                "responses": [{"id": r["id"], "status": 201, "body": {"id": ORDER}} for r in reqs]
            },
        )

    router.post(API + "$batch").mock(side_effect=batch)
    job = """
job: deep
sources:
  orders: {type: csv, path: orders.csv}
  lines: {type: csv, path: lines.csv}
destinations:
  - type: bc
    profile: fin
    name: out
    entity: salesOrders
    from: orders
    action: create
    isolation: snapshot
    columns: {customerId: customerId}
    lines: {from: lines, nav: salesOrderLines, link: {ref: order_ref}}
"""
    rep = await go(job, store, tmp_path)
    d = rep.destinations[0]
    assert d.counts == {"create": 2}, d
    req = sent[0]
    assert req.headers["Isolation"] == "snapshot"
    parts = json_body(req)["requests"]
    assert parts[0]["url"] == f"companies({CO})/salesOrders"
    assert parts[0]["body"] == {
        "customerId": CUSTOMER,
        "salesOrderLines": [
            {"itemId": ITEM, "quantity": 1.0, "sequence": 10000},
            {"itemId": ITEM, "quantity": 3.0, "sequence": 20000},
        ],
    }
    assert parts[1]["body"]["salesOrderLines"] == [
        {"itemId": ITEM, "quantity": 5.0, "sequence": 10000}
    ]


async def test_invoke_action_destination(router, store, tmp_path):
    (tmp_path / "inv.csv").write_text(f"id\n{INVOICE}\n")
    act = router.post(API + CO_PATH + f"salesInvoices({INVOICE})/Microsoft.NAV.post").respond(204)
    job = """
job: post
sources:
  inv: {type: csv, path: inv.csv}
destinations:
  - {type: bc, profile: fin, name: posted, entity: salesInvoices, from: inv, action: invoke,
     invoke: {name: post}, batch_size: 1}
"""
    rep = await go(job, store, tmp_path)
    d = rep.destinations[0]
    assert d.counts == {"invoke": 1} and d.written == 1, d
    assert act.call_count == 1


def test_bc_only_fields_are_refused_elsewhere():
    with pytest.raises(ValueError, match="bc destinations only"):
        load_job(
            "job: x\nsources:\n  a: {type: csv, path: a.csv}\ndestinations:\n"
            "  - {type: fo, entity: X, from: a, action: create, isolation: snapshot}\n"
        )
    with pytest.raises(ValueError, match="bc sources only"):
        load_job("job: x\nsources:\n  a: {type: fo, entity: X, read_scale_out: false}\n")
    with pytest.raises(ValueError, match="exactly one of entity or service"):
        load_job(
            "job: x\nsources:\n  a: {type: csv, path: a.csv}\ndestinations:\n"
            "  - {type: bc, entity: X, service: Y, from: a, action: create}\n"
        )
    with pytest.raises(ValueError, match="action invoke"):
        load_job(
            "job: x\nsources:\n  a: {type: csv, path: a.csv}\ndestinations:\n"
            "  - {type: bc, entity: X, from: a, action: invoke}\n"
        )
    with pytest.raises(ValueError, match="deep insert"):
        load_job(
            "job: x\nsources:\n  a: {type: csv, path: a.csv}\ndestinations:\n"
            "  - {type: bc, entity: X, from: a, action: update,"
            " lines: {from: a, nav: L, link: {a: b}}}\n"
        )
    job = load_job("job: x\nsources:\n  a: {type: bc, entity: salesOrders, expand: 'a, b'}\n")
    assert job.sources["a"].expand == {"a": [], "b": []}


def test_expanded_child_tables_are_job_producers():
    from d365tool.jobs import load_job

    job = load_job(
        """
job: bc-orders
profile: fin
sources:
  orders:
    type: bc
    entity: salesOrders
    expand: {salesOrderLines: {}}
steps:
- name: lines
  sql: SELECT * FROM "orders__salesOrderLines"
destinations:
- type: csv
  from: lines
  path: ./lines.csv
"""
    )
    assert not job.problems(), job.problems()
