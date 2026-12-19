"""Guards on Dataverse destinations: dry runs, real runs, applying a reviewed dry run, the
review workbook, the reports and the write confirmation."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

import pytest
import respx
from applyfixtures import A1, A2, A3, Accounts, metadata
from guardfixtures import price_job
from openpyxl import load_workbook

from d365tool.jobs import control as control_mod
from d365tool.jobs import reviewed
from d365tool.jobs.report import render_markdown
from d365tool.jobs.runner import JobRefused, RunOptions, run_job
from d365tool.jobs.writesummary import plan_summary
from d365tool.write.engine import pack_plan_data, unpack_plan_data

PCT_REVIEW = {"field": "creditlimit", "max_change_pct": 10, "on_fail": "review"}
NO_DECREASE_CLAMP = {"field": "creditlimit", "no_decrease": True, "on_fail": "clamp"}


@pytest.fixture(autouse=True)
def fast_polls(monkeypatch):
    monkeypatch.setattr(control_mod, "POLL_S", 0.0)
    monkeypatch.setattr(control_mod, "PAUSED_POLL_S", 0.01)


@pytest.fixture
def fake():
    dv = Accounts()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        dv.install(router)
        yield dv


@pytest.fixture
def meta():
    return metadata()


def go(job, store, client, tmp_path, meta, **kw):
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", **kw)
    return run_job(
        job,
        profile_name="dev",
        profile=client.profile,
        store=store,
        client=client,
        options=opts,
        metadata=meta,
    )


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def limits(fake):
    return {rid: r["creditlimit"] for rid, r in fake.rows.items()}


def written(fake):
    """Account id -> the limit each write sent."""
    out = {}
    for p in fake.patches():
        out[p.path.split("(")[1].rstrip(")")] = p.body.get("creditlimit")
    for t in fake.multiple:
        out[t["accountid"]] = t.get("creditlimit")
    return out


def table(rep, name):
    con = sqlite3.connect(rep.database)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
    finally:
        con.close()


async def test_dry_run_holds_clamps_and_notes_rows(store, client, tmp_path, fake, meta):
    job = price_job(tmp_path, [PCT_REVIEW, NO_DECREASE_CLAMP])
    rep = await go(job, store, client, tmp_path, meta, dry_run=True)
    assert rep.status == "planned", rep.errors
    d = rep.destinations[0]
    assert d.held_by_guard == 1 and d.guard_clamped == 1 and not d.guard_stop
    assert d.counts == {"update": 2}
    assert d.reconciliation["held_by_guard"] == 1 and d.reconciled is True
    by_id = {r["accountid"]: r for r in read_csv(d.change_file)}
    assert by_id[A2]["note"].startswith("held by guard")
    assert "2000 → 3000 (+50.0%) is over max_change_pct 10" in by_id[A2]["guard"]
    assert by_id[A2]["creditlimit (was)"] == "2000.0" and by_id[A2]["creditlimit"] == "3000"
    assert by_id[A3]["creditlimit"] == "3000"
    assert "clamped 2900 → 3000" in by_id[A3]["guard"]
    assert by_id[A1]["guard"] == ""
    assert not fake.patches() and not fake.multiple
    pct, clamp = d.guards
    assert (pct["checked"], pct["failed"], pct["held"]) == (3, 1, 1)
    assert (clamp["failed"], clamp["clamped"]) == (1, 1)
    # The outputs say what happened to each row.
    out = {r["accountid"]: r["_result"] for r in table(rep, "prices")}
    assert out == {A1: "would_update", A2: "held_by_guard", A3: "would_update"}
    # The dry run read the current values once (the change file reused them).
    assert fake.compare_reads == 1


async def test_the_review_workbook_has_a_guards_sheet_and_column(
    store, client, tmp_path, fake, meta
):
    job = price_job(tmp_path, [PCT_REVIEW, NO_DECREASE_CLAMP])
    rep = await go(job, store, client, tmp_path, meta, dry_run=True)
    wb = load_workbook(rep.review_file, read_only=True)
    assert wb.sheetnames == ["Read me", "Summary", "account", "Guards"]
    head, *rows = list(wb["Guards"].values)
    assert head[:6] == ("Destination", "Table", "Guard", "Field", "Rule", "On fail")
    assert [r[4] for r in rows] == ["max_change_pct 10", "no_decrease"]
    first = dict(zip(head, rows[0], strict=True))
    assert first["Failed"] == 1 and first["Held"] == 1 and "row 2:" in first["Examples"]
    second = dict(zip(head, rows[1], strict=True))
    assert second["Clamped"] == 1
    sheet = list(wb["account"].values)
    assert "guards" in sheet[0]
    at = sheet[0].index("guards")
    notes = [r[at] if len(r) > at else None for r in sheet[1:]]
    assert notes[0] is None and "max_change_pct" in notes[1] and "clamped" in notes[2]
    summary = list(wb["Summary"].values)
    header = next(r for r in summary if r and r[0] == "Destination")
    line = dict(zip(header, summary[summary.index(header) + 1], strict=False))
    assert line["Guard failures"] == 2 and line["Held by guards"] == 1 and line["Clamped"] == 1
    preview = json.loads((Path(rep.review_file).with_name("review.json")).read_text())
    assert len(preview["guards"]["rows"]) == 2
    md = render_markdown(rep)
    assert "## Guards" in md and "Guards: 2 failed, 1 rows clamped, 1 rows held back." in md
    assert "| Held by guards |" in md


async def test_a_real_run_reads_current_values_and_writes_what_the_guards_allow(
    store, client, tmp_path, fake, meta
):
    job = price_job(tmp_path, [PCT_REVIEW, NO_DECREASE_CLAMP], extra="change_files: true\n")
    rep = await go(job, store, client, tmp_path, meta)
    assert rep.status == "ok", rep.errors
    assert fake.compare_reads >= 1, "current values are read while planning"
    assert written(fake) == {A1: 1050, A3: 3000}
    assert limits(fake) == {A1: 1050, A2: 2000.0, A3: 3000}
    d = rep.destinations[0]
    assert d.written == 2 and d.held_by_guard == 1 and d.skipped == 0
    assert d.reconciled is True and d.reconciliation["held_by_guard"] == 1
    assert rep.held_by_guard == 1
    sent = {r["accountid"]: r for r in read_csv(d.change_file)}
    assert sent[A2]["result"] == "held_by_guard" and sent[A2]["error"] == ""
    assert sent[A1]["result"] == "ok"
    out = {r["accountid"]: r["_result"] for r in table(rep, "prices")}
    assert out[A2] == "held_by_guard"


async def test_skip_holds_rows_silently_and_warn_writes_them(store, client, tmp_path, fake, meta):
    guards = [
        {"field": "creditlimit", "max_change_pct": 10, "on_fail": "skip"},
        {"field": "creditlimit", "no_decrease": True, "on_fail": "warn"},
    ]
    job = price_job(tmp_path, guards, extra="change_files: true\n")
    dry = await go(job, store, client, tmp_path, meta, dry_run=True)
    d = dry.destinations[0]
    ids = [r["accountid"] for r in read_csv(d.change_file)]
    assert ids == [A1, A3], "a skipped row isn't listed"
    assert d.held_by_guard == 1 and d.reconciled is True
    rep = await go(job, store, client, tmp_path, meta)
    assert written(fake) == {A1: 1050, A3: 2900}
    assert rep.destinations[0].guards[1]["warned"] == 1


async def test_stop_fails_a_real_run_before_anything_is_written(
    store, client, tmp_path, fake, meta
):
    job = price_job(tmp_path, [{"field": "creditlimit", "max_change_pct": 10, "on_fail": "stop"}])
    dry = await go(job, store, client, tmp_path, meta, dry_run=True)
    assert dry.status == "planned" and not dry.errors
    d = dry.destinations[0]
    assert d.guard_stop
    assert any(w.startswith("a real run would stop: guards stop the run") for w in d.warnings)
    writes = plan_summary(job, dry, "dev", client.profile)
    assert any("a guard with on_fail: stop failed" in p for p in writes.problems)
    rep = await go(job, store, client, tmp_path, meta)
    assert rep.status == "failed"
    assert not fake.patches() and not fake.multiple
    assert any("guards stop the run" in e and "row 2" in e for e in rep.errors)
    assert rep.destinations[0].guard_stop
    with pytest.raises(JobRefused, match="a guard with on_fail: stop failed on prices"):
        await go(job, store, client, tmp_path, meta, apply_dry_run=dry.run_id)
    run = store.get_run(dry.run_id)
    assert reviewed.can_apply(store, run, 24) == "a guard with on_fail: stop failed in the dry run"


async def test_a_total_can_stop_the_run(store, client, tmp_path, fake, meta):
    guard = {
        "total": {"sum_change": {"field": "creditlimit", "times": "quantity", "max": 500}},
        "on_fail": "stop",
    }
    job = price_job(tmp_path, [guard])
    rep = await go(job, store, client, tmp_path, meta)
    # 50 * 2 + 1000 * 1 - 100 * 4 = 700
    assert rep.status == "failed"
    assert any(
        "sum_change creditlimit × quantity max 500: 700 is over max 500" in e for e in rep.errors
    )
    assert not fake.patches() and not fake.multiple


async def test_outliers_are_held_for_review(store, client, tmp_path, fake, meta):
    guard = {
        "total": {"outliers": {"field": "creditlimit", "change_vs_median": 5}},
        "on_fail": "review",
    }
    proposed = "name,newlimit,quantity\nContoso A,1010,1\nContoso B,2020,1\nContoso C,3500,1\n"
    job = price_job(tmp_path, [guard], proposed=proposed)
    rep = await go(job, store, client, tmp_path, meta)
    assert rep.status == "ok", rep.errors
    assert written(fake) == {A1: 1010, A2: 2020}
    d = rep.destinations[0]
    assert d.held_by_guard == 1 and d.reconciled is True
    assert d.guards[0]["value"] == 1


async def test_when_limits_a_guard(store, client, tmp_path, fake, meta):
    guard = {**PCT_REVIEW, "when": "quantity > 1"}
    job = price_job(tmp_path, [guard])
    rep = await go(job, store, client, tmp_path, meta)
    assert written(fake) == {A1: 1050, A2: 3000, A3: 2900}
    assert rep.destinations[0].guards[0]["checked"] == 2


async def test_creates_have_no_current_value_and_say_so(store, client, tmp_path, fake, meta):
    job = price_job(
        tmp_path,
        [{"field": "creditlimit", "max_change_pct": 10, "max": 2950, "on_fail": "review"}],
        action="create",
    )
    rep = await go(job, store, client, tmp_path, meta, dry_run=True)
    assert rep.status == "planned", rep.errors
    d = rep.destinations[0]
    pct, mx = d.guards
    assert pct["not_checked"] == 3 and pct["checked"] == 0
    assert mx["failed"] == 1 and d.held_by_guard == 1
    assert any("never apply (no current value)" in w for w in d.warnings)
    rows = read_csv(d.change_file)
    assert all("change rules not checked (new record)" in r["guard"] for r in rows)
    assert fake.compare_reads == 0


async def test_applying_the_reviewed_dry_run_writes_its_guarded_plan(
    store, client, tmp_path, fake, meta
):
    job = price_job(tmp_path, [PCT_REVIEW, NO_DECREASE_CLAMP])
    # Only the reads before writing are counted (no read-back after it).
    job.destinations[0].options.verify_writes = False
    dry = await go(job, store, client, tmp_path, meta, dry_run=True)
    reads = fake.compare_reads
    rep = await go(job, store, client, tmp_path, meta, apply_dry_run=dry.run_id)
    assert rep.status == "ok", rep.errors
    assert written(fake) == {A1: 1050, A3: 3000}
    assert fake.compare_reads == reads, "the guards use the values the dry run read"
    d = rep.destinations[0]
    assert d.held_by_guard == 1 and d.reconciled is True
    assert d.reconciliation["held_by_guard"] == 1
    assert d.guards == dry.destinations[0].guards, "the dry run's guard results are kept"


async def test_apply_refuses_rows_the_guards_now_judge_otherwise(
    store, client, tmp_path, fake, meta
):
    job = price_job(tmp_path, [PCT_REVIEW, NO_DECREASE_CLAMP])
    dry = await go(job, store, client, tmp_path, meta, dry_run=True)
    # The reviewed plan no longer matches the guards (as if they had been changed, which
    # the job hash refuses anyway): A3's value is put back below its current one.
    rv = reviewed.read_reviewed(dry.run_id, Path(dry.log_dir))
    db = sqlite3.connect(rv.path)
    blob = db.execute("SELECT data FROM chunks WHERE dest=0").fetchone()[0]
    data = unpack_plan_data(blob)
    for rec in data["records"]:
        if rec["record_id"] == A3:
            rec["body"]["creditlimit"] = 2900
    db.execute("UPDATE chunks SET data=? WHERE dest=0", (pack_plan_data(data),))
    db.commit()
    db.close()
    rep = await go(job, store, client, tmp_path, meta, apply_dry_run=dry.run_id)
    assert rep.status == "failed"
    assert any("the guards now give another result" in e for e in rep.errors)
    assert not fake.patches() and not fake.multiple


async def test_the_apply_is_refused_when_the_guards_changed(store, client, tmp_path, fake, meta):
    dry = await go(price_job(tmp_path, [PCT_REVIEW]), store, client, tmp_path, meta, dry_run=True)
    changed = price_job(tmp_path, [{**PCT_REVIEW, "max_change_pct": 60}])
    with pytest.raises(JobRefused, match="changed since dry run"):
        await go(changed, store, client, tmp_path, meta, apply_dry_run=dry.run_id)


async def test_a_guard_error_fails_the_destination(store, client, tmp_path, fake, meta):
    job = price_job(tmp_path, [{"field": "nope", "min": 0}])
    rep = await go(job, store, client, tmp_path, meta)
    assert rep.status == "failed"
    assert any("unknown field 'nope'" in e for e in rep.errors)
    assert not fake.patches() and not fake.multiple
