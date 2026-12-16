"""Deterministic create ids make a repeated create safe, on both send paths."""

from __future__ import annotations

import re

import httpx
import respx

from d365tool.write import WriteSpec, execute_plan, plan_write
from d365tool.write.engine import deterministic_id

from .batchfake import BatchFake, Part
from .conftest import BASE

CREATE_URL = BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple"
SPEC = WriteSpec.model_validate(
    {"entity": "contact", "action": "create", "columns": {"lastname": "lastname"}}
)


def data(n: int) -> list[dict]:
    return [{"lastname": f"Contoso {i}"} for i in range(1, n + 1)]


async def test_seeded_plan_ids_are_stable_and_unseeded_ones_absent(store, client, metadata):
    a = await plan_write(
        data(3), SPEC, store=store, profile_name="dev", metadata=metadata, id_seed="7:d"
    )
    b = await plan_write(
        data(3), SPEC, store=store, profile_name="dev", metadata=metadata, id_seed="7:d",
        row_offset=10,
    )  # fmt: skip
    plain = await plan_write(data(3), SPEC, store=store, profile_name="dev", metadata=metadata)
    from d365tool.write.engine import load_plan_data

    ids_a = [r["record_id"] for r in load_plan_data(store, a.id)["records"]]
    ids_b = [r["record_id"] for r in load_plan_data(store, b.id)["records"]]
    assert ids_a == [deterministic_id("7:d", n) for n in (1, 2, 3)]
    assert ids_b == [deterministic_id("7:d", n) for n in (11, 12, 13)]
    assert all(r["client_id"] for r in load_plan_data(store, a.id)["records"])
    assert [r["record_id"] for r in load_plan_data(store, plain.id)["records"]] == [None] * 3


@respx.mock
async def test_batch_path_resolves_duplicate_key_by_reading_ids(
    store, client, metadata, profile, tmp_path
):
    """CreateMultiple isn't available, so creates go through $batch; a record an earlier
    attempt already made is answered 412 duplicate key and then found by id."""
    plan = await plan_write(
        data(4), SPEC, store=store, profile_name="dev", metadata=metadata, id_seed="9:d"
    )
    existing = {deterministic_id("9:d", 2)}
    respx.post(CREATE_URL).respond(
        404, json={"error": {"code": "0x8006088a", "message": "CreateMultiple not supported"}}
    )

    def answer(p: Part):
        rid = p.body["contactid"]
        if rid in existing:
            return (
                412,
                {},
                {"error": {"code": "0x80040237", "message": "Cannot insert duplicate key."}},
            )
        existing.add(rid)
        return 204, {"OData-EntityId": f"{BASE}contacts({rid})"}, None

    respx.post(BASE + "$batch").mock(side_effect=BatchFake(answer))
    looked: list[str] = []

    def lookup(request: httpx.Request) -> httpx.Response:
        ids = re.findall(r"contactid eq ([0-9a-f-]+)", request.url.params["$filter"])
        looked.extend(ids)
        return httpx.Response(200, json={"value": [{"contactid": i} for i in ids if i in existing]})

    respx.get(url__regex=re.escape(BASE) + r"contacts\?.*").mock(side_effect=lookup)
    res = await execute_plan(
        plan.id, client=client, store=store, profile_name="dev", profile=profile,
        log_root=tmp_path,
    )  # fmt: skip
    assert res.status == "ok" and res.counts == {"created": 4}
    assert looked == [deterministic_id("9:d", 2)]
    ops = store.write_ops(res.run_id)
    assert "already created" in ops[1]["message"]
    assert len(existing) == 4
