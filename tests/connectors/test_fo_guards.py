"""Guards on a Finance & Operations destination: current values read by key, rows held
back and clamped, a stop before anything is sent."""

from __future__ import annotations

import csv

import httpx
import test_fo_jobs as fj
from odatafixtures import fo_profile

# The F&O fake and helpers of the F&O job tests.
FakeFO, go, table = fj.FakeFO, fj.go, fj.table
home, store, fake_fo = fj.home, fj.store, fj.fake_fo


JOB = """
job: fo_limits
sources:
  input: {type: csv, path: limits.csv}
destinations:
  - type: fo
    name: written
    profile: erp
    entity: CustomersV3
    from: input
    action: update
    columns: {CustomerAccount: account, CreditLimit: newlimit}
    batch_size: 10
    errors: {mode: redirect}
    guards:
      - field: CreditLimit
        max_change_pct: 50
        on_fail: review
      - field: CreditLimit
        min: 0
        on_fail: clamp
"""


def records(fake: FakeFO) -> None:
    fake.records.update(
        {
            ("usmf", "C2"): {"dataAreaId": "usmf", "CustomerAccount": "C2", "CreditLimit": 100},
            ("usmf", "C3"): {"dataAreaId": "usmf", "CustomerAccount": "C3", "CreditLimit": 50},
        }
    )


def workdir_with(tmp_path, text):
    d = tmp_path / "w"
    d.mkdir()
    (d / "limits.csv").write_text(text, encoding="utf-8")
    return d


LIMITS = "account,newlimit\nC1,100\nC2,120\nC3,-5\n"


def filters(fake: FakeFO) -> list[str]:
    return [
        str(c.request.url.params.get("$filter"))
        for c in fake.router.calls
        if c.request.method == "GET" and "$filter" in c.request.url.params
    ]


async def test_fo_dry_run_reads_current_values_and_holds_and_clamps(fake_fo, store, tmp_path):
    records(fake_fo)
    work = workdir_with(tmp_path, LIMITS)
    job = JOB.replace("job: fo_limits\n", "job: fo_limits\nchange_files: true\n")
    rep = await go(job, store, work, tmp_path, {"erp": fo_profile(company="usmf")}, dry_run=True)
    assert rep.status == "planned", rep.errors
    d = rep.destinations[0]
    assert d.counts == {"update": 2} and d.held_by_guard == 1 and d.guard_clamped == 1
    assert d.reconciled is True and d.reconciliation["held_by_guard"] == 1
    (flt,) = filters(fake_fo)
    assert "dataAreaId eq 'usmf' and CustomerAccount eq 'C1'" in flt
    assert not fake_fo.batches
    rows = {r["CustomerAccount"]: r for r in csv.DictReader(open(d.change_file, encoding="utf-8"))}
    assert rows["C1"]["note"] == "held by guard" and "+900.0%" in rows["C1"]["guard"]
    assert rows["C3"]["CreditLimit"] == "0.0" and "clamped -5 → 0" in rows["C3"]["guard"]
    assert [r["_result"] for r in table(rep, "written")] == [
        "held_by_guard",
        "would_update",
        "would_update",
    ]


async def test_fo_real_run_sends_only_what_the_guards_allow(fake_fo, store, tmp_path):
    records(fake_fo)
    work = workdir_with(tmp_path, LIMITS)
    erp = fo_profile(company="usmf", allow_writes=True)
    rep = await go(JOB, store, work, tmp_path, {"erp": erp})
    assert rep.status == "ok", rep.errors
    (batch,) = fake_fo.batches
    sent = {u.split("CustomerAccount='")[1][:2]: body for _, u, body in batch}
    assert sent == {"C2": {"CreditLimit": 120.0}, "C3": {"CreditLimit": 0.0}}
    assert fake_fo.records[("usmf", "C1")]["CreditLimit"] == 10
    d = rep.destinations[0]
    assert d.written == 2 and d.held_by_guard == 1 and d.reconciled is True


async def test_fo_stop_sends_nothing(fake_fo, store, tmp_path):
    records(fake_fo)
    work = workdir_with(tmp_path, LIMITS)
    job = JOB.replace("on_fail: review", "on_fail: stop")
    rep = await go(
        job, store, work, tmp_path, {"erp": fo_profile(company="usmf", allow_writes=True)}
    )
    assert rep.status == "failed"
    assert any("guards stop the run" in e for e in rep.errors)
    assert not fake_fo.batches


async def test_fo_creates_have_no_current_values(fake_fo, store, tmp_path):
    work = workdir_with(tmp_path, "account,newlimit\nC7,100\n")
    job = JOB.replace("action: update", "action: create")
    rep = await go(job, store, work, tmp_path, {"erp": fo_profile(company="usmf")}, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert not filters(fake_fo)
    pct = rep.destinations[0].guards[0]
    assert pct["not_checked"] == 1 and pct["failed"] == 0


async def test_fo_current_values_that_cant_be_read_are_reported(fake_fo, store, tmp_path):
    records(fake_fo)
    for route in fake_fo.router.routes:
        if getattr(route.side_effect, "__name__", "") == "get_all":
            route.side_effect = lambda request: httpx.Response(
                400, json={"error": {"message": "boom"}}
            )
    work = workdir_with(tmp_path, LIMITS)
    rep = await go(JOB, store, work, tmp_path, {"erp": fo_profile(company="usmf")}, dry_run=True)
    d = rep.destinations[0]
    assert any("current values can't be read" in w for w in d.warnings)
    assert d.guards[0]["not_checked"] == 3 and d.guard_clamped == 1
