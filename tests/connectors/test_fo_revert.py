"""Reverting a run that wrote Finance & Operations: an upsert's update goes back to the
values read before writing, its create is deleted."""

from __future__ import annotations

import json

import httpx
from odatafixtures import fo_client, fo_profile
from test_fo_jobs import DV, UPSERT_JOB, FakeFO, fake_fo, go, home, store, workdir  # noqa: F401

from d365tool.revert.data import RevertData
from d365tool.revert.service import Connections, revert_dry_run, revert_for_real


async def test_an_fo_upsert_is_reverted(fake_fo, store, workdir, tmp_path):  # noqa: F811
    erp = fo_profile(company="usmf", allow_writes=True)
    rep = await go(UPSERT_JOB, store, workdir, tmp_path, {"erp": erp})
    assert fake_fo.records[("usmf", "C1")]["OrganizationName"] == "Contoso"
    assert ("usmf", "C3") in fake_fo.records
    rd = RevertData.open(rep.log_dir)
    (t,) = rd.targets()
    recs = rd.records(t["dest"])
    rd.close()
    by_op = {r["op"]: r for r in recs}
    assert by_op["update"]["before"]["OrganizationName"] == "Old name"
    assert by_op["create"]["before"] is None

    sent: list[tuple[str, str]] = []

    def single(request: httpx.Request) -> httpx.Response:
        key = fake_fo._key(str(request.url))
        sent.append((request.method, key[1]))
        if request.method == "DELETE":
            fake_fo.records.pop(key)
        else:
            fake_fo.records[key].update(json.loads(request.content))
        return httpx.Response(204)

    fake_fo.router.patch(url__regex=r".*/data/CustomersV3\(.*").mock(side_effect=single)
    fake_fo.router.delete(url__regex=r".*/data/CustomersV3\(.*").mock(side_effect=single)
    c = Connections(
        profiles={"dv": DV, "erp": erp},
        stores={"dv": store},
        odata_factory=lambda p: fo_client(p),
    )
    dry = await revert_dry_run(store, "dv", rep.run_id, conns=c)
    assert dry["status"] == "planned", dry["errors"]
    t = dry["totals"]
    assert (t["restore"], t["delete"]) == (1, 1), dry
    assert dry["lines"][0]["url"] == erp.url
    res = await revert_for_real(
        store, "dv", rep.run_id, conns=c, confirmed=True, plan_run=dry["run_id"]
    )
    await c.aclose()
    assert res["status"] == "ok", res
    assert sorted(sent) == [("DELETE", "C3"), ("PATCH", "C1")]
    assert fake_fo.records[("usmf", "C1")]["OrganizationName"] == "Old name"
    assert fake_fo.records[("usmf", "C1")]["CreditLimit"] == 10
    assert ("usmf", "C3") not in fake_fo.records
