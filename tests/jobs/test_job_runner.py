from __future__ import annotations

import sqlite3

import pytest
from jobfixtures import CP1, CP3, JOB_YAML, L1, L2, L_UNKNOWN, PL, S1
from openpyxl import Workbook, load_workbook

from d365tool.config import AuthMode, Profile
from d365tool.jobs import load_job
from d365tool.jobs.runner import (
    PLACEHOLDER_PREFIX,
    JobRefused,
    RunOptions,
    is_placeholder,
    run_job,
)


async def go(job, store, client, meta, workdir, tmp_path, profile=None, **kw):
    opts = RunOptions(base_dir=workdir, log_root=tmp_path / "logs", **kw)
    return await run_job(
        job,
        profile_name="dev",
        profile=profile or Profile(url="https://org.crm.dynamics.com", allow_writes=True),
        store=store,
        client=client,
        options=opts,
        metadata=meta,
    )


def table(rep, name):
    con = sqlite3.connect(rep.database)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
    finally:
        con.close()


def dest(rep, label):
    return next(d for d in rep.destinations if d.label == label)


async def test_dry_run_plans_everything_and_writes_nothing(
    job, store, client, meta, workdir, tmp_path, dv
):
    rep = await go(job, store, client, meta, workdir, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert not any(k.endswith("Multiple") for k in dv.writes)
    assert not (workdir / "errors.xlsx").exists()

    # CSV options: cp1252, ';', trimmed values, empty row skipped.
    src = table(rep, "input_csv")
    assert len(src) == 6
    assert src[0]["name"] == "Café One" and src[2]["Issue"] == "Wrong price"

    # Key-filtered lookup: only the three keys of the split, normalised to lower case.
    assert sorted(dv.fetches["x_lines"][0]) == sorted([L1, L2, L_UNKNOWN])
    lookups = table(rep, "line_data")
    assert {r["x_lineid"] for r in lookups} == {L1, L2}
    # Lookup columns by logical name holding the GUID, booleans as 0/1.
    assert lookups[0]["x_product"].startswith("bbbbbbbb") and lookups[0]["x_override"] in (0, 1)

    create = table(rep, "create_line")
    assert [r["_result"] for r in create] == ["would_create"] * 3
    assert all(r["SavedRecordId"].startswith(PLACEHOLDER_PREFIX) for r in create)
    assert all(r["IsNew"] == 1 for r in create)
    assert create[0]["CB-ID"] == "new-milk-1l"

    old = table(rep, "update_old_line")
    assert [r["Update Old.SavedRecordId"] for r in old[:2]] == [L1, L2]
    # The unmatched row has no key: the upsert would create, so it gets a placeholder too.
    assert is_placeholder(old[2]["Update Old.SavedRecordId"])
    assert old[0]["SavedRecordId"] == create[0]["SavedRecordId"]

    d_old = dest(rep, "update_old_line")
    assert d_old.null_keys == 1 and d_old.counts == {"create": 1, "upsert": 2}
    assert any("will CREATE new records" in w for w in d_old.warnings)

    coupons = dest(rep, "Coupon Update")
    assert coupons.rows_in == 4 and coupons.rows_selected == 2  # when: inactive only
    assert coupons.placeholder_rows == 2 and coupons.counts == {"upsert": 2}
    sample = coupons.samples[0]["target"]
    assert sample["x_couponid"] == CP1
    assert sample["x_line@odata.bind"].startswith(f"/x_lines({PLACEHOLDER_PREFIX}")

    guid = table(rep, "guid_set")
    assert guid[0]["GUID"] == create[0]["SavedRecordId"].upper()
    assert dest(rep, "Update New Line").counts == {"upsert": 3}

    contact = dest(rep, "contact_update")
    assert contact.counts == {"upsert": 2}
    made = dest(rep, "create_line")
    assert made.logic_off == ["plug-in step 'Line audit'"]
    assert any("would switch off while writing: 1 plug-in step" in w for w in made.warnings)
    assert dv.step_switches == []

    log = tmp_path / "logs" / "line-fix" / str(rep.run_id)
    md = (log / "dryrun.md").read_text(encoding="utf-8")
    assert "Nothing was written" in md and "update_old_line" in md and "will CREATE" in md
    assert (log / "job.sqlite").exists() and (log / "destinations.csv").exists()
    run = store.get_run(rep.run_id)
    assert run["kind"] == "job" and run["status"] == "planned"


async def test_strict_turns_null_key_upserts_into_errors(
    job, store, client, meta, workdir, tmp_path, dv
):
    rep = await go(job, store, client, meta, workdir, tmp_path, dry_run=True, strict=True)
    assert rep.status == "failed"
    assert any("update_old_line" in e and "--strict" in e for e in rep.errors)
    # The dry run still plans the rest so the report is complete.
    assert dest(rep, "Update New Line").status == "planned"


async def test_strict_real_run_stops_before_the_unsafe_destination(
    job, store, client, meta, workdir, tmp_path, dv
):
    rep = await go(job, store, client, meta, workdir, tmp_path, strict=True)
    assert rep.status == "failed"
    assert "x_lines.UpsertMultiple" not in dv.writes


async def test_real_run_chains_record_ids_and_logs_errors(
    job, store, client, meta, workdir, tmp_path, dv
):
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["Customer", "Error"])
    ws.append(["OLD", "earlier failure"])
    wb.save(workdir / "errors.xlsx")

    rep = await go(job, store, client, meta, workdir, tmp_path)
    assert rep.status == "completed_with_errors", rep.errors

    created = dv.writes["x_lines.CreateMultiple"]
    # Inactive state can't be set on create: the record is created, then PATCHed.
    assert "statecode" not in created[0] and "statuscode" not in created[0]
    state = dv.batch.of("PATCH")
    assert state[0].path == f"x_lines({dv.created[0]})"
    assert state[0].body == {"statecode": 1, "statuscode": 900}
    assert state[0].headers["If-Match"] == "*"
    # The 4th create is the hazard the warning describes: the key-less upsert row.
    assert len(created) == 4 and "x_product@odata.bind" not in created[3]
    assert created[0]["x_subscription@odata.bind"] == f"/x_subscriptions({S1})"
    assert "x_enddate" in created[0]

    create = table(rep, "create_line")
    assert [r["SavedRecordId"] for r in create] == dv.created[:3]
    assert [r["_result"] for r in create] == ["created"] * 3
    # disable_plugins: the step is switched off around the writes and back on after.
    assert [s for _, s in dv.step_switches] == [1, 0]
    assert dest(rep, "create_line").logic_off == ["plug-in step 'Line audit'"]
    assert store.open_logic_toggles() == []

    upserts = dv.writes["x_lines.UpsertMultiple"]
    old = [u for u in upserts if "x_unitprice" in u]
    assert {u.get("x_lineid") for u in old} >= {L1, L2}
    assert next(u for u in old if u.get("x_lineid") == L1)["x_subtotal"] == 3.2
    new = [u for u in upserts if "x_lineguid" in u]
    assert {u["x_lineid"] for u in new} == set(dv.created[:3])
    assert {u["x_lineguid"] for u in new} == {i.upper() for i in dv.created[:3]}

    coupons = dv.writes["x_coupons.UpsertMultiple"]
    assert {c["x_couponid"] for c in coupons} == {CP1, CP3}
    l1_copy = create[0]["SavedRecordId"]
    assert next(c for c in coupons if c["x_couponid"] == CP1)["x_line@odata.bind"] == (
        f"/x_lines({l1_copy})"
    )

    # Alternate-key upsert: one row fails and is redirected.
    contacts = dv.writes["contacts.UpsertMultiple"]
    assert contacts[0]["@odata.id"] == "contacts(x_extid='C4')"
    assert contacts[0]["defaultpricelevelid@odata.bind"] == f"/pricelevels({PL})"
    errs = table(rep, "contact_update_errors")
    assert len(errs) == 1 and errs[0]["customer"] == "BAD"
    assert errs[0]["ErrorCode"] == "0x80040217" and errs[0]["ErrorMessage"] == "Bad customer"
    cu = table(rep, "contact_update")
    assert [r["_result"] for r in cu] == ["upserted", "failed"]

    # The xlsx log keeps its header and column order, and appends.
    wb = load_workbook(workdir / "errors.xlsx")
    rows = list(wb["Sheet1"].iter_rows(values_only=True))
    assert rows == [("Customer", "Error"), ("OLD", "earlier failure"), ("BAD", "Bad customer")]

    d = dest(rep, "contact_update")
    assert d.failed == 1 and d.written == 1 and d.log_dir
    run = store.get_run(rep.run_id)
    assert run["status"] == "completed_with_errors" and run["rows_failed"] == 1


async def test_errors_fail_mode_stops_the_job(job, store, client, meta, workdir, tmp_path, dv):
    job.destinations[2].errors.mode = "fail"
    del job.destinations[3]  # its input, contact_update_errors, exists only when redirecting
    rep = await go(job, store, client, meta, workdir, tmp_path)
    assert rep.status == "failed"
    assert any("contact_update" in e for e in rep.errors)


async def test_key_filter_batches_requests(job, store, client, meta, workdir, tmp_path, dv):
    job.sources["line_data"].key_filter.batch_size = 2
    job.compare = False  # only the source's reads
    rep = await go(job, store, client, meta, workdir, tmp_path, dry_run=True)
    assert [len(v) for v in dv.fetches["x_lines"]] == [2, 1]
    assert rep.sources["line_data"]["keys"] == 3 and rep.sources["line_data"]["rows"] == 2


async def test_key_filter_with_no_keys_sends_nothing(
    job, store, client, meta, workdir, tmp_path, dv
):
    from jobfixtures import write_input

    write_input(workdir, [["Issue", "customer", "name", "sub_id", "line_id", "new_price"]])
    rep = await go(job, store, client, meta, workdir, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert "x_lines" not in dv.fetches and rep.sources["line_data"]["rows"] == 0


async def test_vars_override(job, store, client, meta, workdir, tmp_path, dv):
    rep = await go(job, store, client, meta, workdir, tmp_path, dry_run=True, vars={"inactive": 0})
    assert {r["StateCode"] for r in table(rep, "with_line")} == {0}


async def test_max_records(job, store, client, meta, workdir, tmp_path, dv):
    rep = await go(job, store, client, meta, workdir, tmp_path, dry_run=True, max_records=2)
    assert rep.status == "failed"
    assert any("max_records=2" in e for e in dest(rep, "create_line").errors)
    rep = await go(job, store, client, meta, workdir, tmp_path, max_records=2)
    assert rep.status == "failed" and not dv.writes
    assert "max_records=2" in rep.errors[0]


async def test_refusals(job, store, client, meta, workdir, tmp_path, dv):
    disabled = load_job(JOB_YAML.replace("profile: dev", "profile: dev\nenabled: false"))
    with pytest.raises(JobRefused, match="disabled"):
        await go(disabled, store, client, meta, workdir, tmp_path, dry_run=True)
    rep = await go(disabled, store, client, meta, workdir, tmp_path, dry_run=True, force=True)
    assert rep.status == "planned", rep.errors

    broken = load_job(JOB_YAML.replace("FROM input_csv WHERE", "FROM nowhere WHERE", 1))
    with pytest.raises(JobRefused, match="unknown table 'nowhere'"):
        await go(broken, store, client, meta, workdir, tmp_path, dry_run=True)

    ro = Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI)
    # A real run on a read-only profile runs as a dry run.
    rep = await go(job, store, client, meta, workdir, tmp_path, profile=ro)
    assert rep.status == "planned" and rep.dry_run and rep.dry_reason == "read_only"
    rep = await go(job, store, client, meta, workdir, tmp_path, profile=ro, dry_run=True)
    assert rep.status == "planned" and rep.dry_reason is None

    # A job that only writes local files runs on a read-only profile.
    files_only = load_job(
        """
job: files-only
profile: dev
sources:
  input_csv:
    type: csv
    path: ./input.csv
    encoding: cp1252
    delimiter: ";"
destinations:
  - type: csv
    from: input_csv
    path: ./copy.csv
"""
    )
    rep = await go(files_only, store, client, meta, workdir, tmp_path, profile=ro)
    assert rep.status == "ok", rep.errors


async def test_step_error_fails_the_run(job, store, client, meta, workdir, tmp_path, dv):
    job.steps[0].sql = "SELECT nope FROM input_csv"
    rep = await go(job, store, client, meta, workdir, tmp_path, dry_run=True)
    assert rep.status == "failed" and "no such column: nope" in rep.errors[0]
    assert store.get_run(rep.run_id)["status"] == "failed"


async def test_disabled_destination_still_makes_its_table(
    job, store, client, meta, workdir, tmp_path, dv
):
    job.destinations[0].enabled = False
    rep = await go(job, store, client, meta, workdir, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert dest(rep, "create_line").status == "disabled"
    assert table(rep, "create_line") == []
