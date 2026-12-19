"""Revert a real run: what it keeps, the revert dry run (plan and workbook), and the revert
for real (restores, deletes of created records, recreates of deleted ones with the same id,
files), with records changed since the run left alone."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest
import respx
from openpyxl import load_workbook
from revertfixtures import (
    A1,
    A2,
    A3,
    A9,
    C1,
    CREATE_JOB,
    DELETE_JOB,
    UPSERT_JOB,
    Service,
    metadata,
    update_job,
    write_csv,
)

from d365tool.config import AuthMode, Profile
from d365tool.jobs import load_job
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.revert.data import RevertData
from d365tool.revert.service import (
    Connections,
    RevertRefused,
    revert_dry_run,
    revert_for_real,
)
from d365tool.revert.status import run_status


@pytest.fixture
def fake():
    dv = Service()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        dv.install(router)
        router.post("https://hooks.contoso.com/limits").mock(
            return_value=__import__("httpx").Response(200, json={})
        )
        yield dv


@pytest.fixture
def meta():
    return metadata()


def conns(client, store, meta, profile=None):
    prof = profile or client.profile
    return Connections(
        profiles={"dev": prof},
        client_factory=lambda p: client,
        stores={"dev": store},
        metadata=meta,
    )


async def go(text, store, client, tmp_path, meta, **kw):
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", **kw)
    return await run_job(
        load_job(text),
        profile_name="dev",
        profile=client.profile,
        store=store,
        client=client,
        options=opts,
        metadata=meta,
    )


def limits(fake):
    return {rid: r["creditlimit"] for rid, r in fake.rows.items()}


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def updates(tmp_path):
    write_csv(
        tmp_path,
        "in.csv",
        [
            {"accountid": A1, "limit": 1500, "phone": "555-0201"},
            {"accountid": A2, "limit": 2500, "phone": "555-0202"},
        ],
    )


async def test_a_real_run_keeps_the_values_before_writing(store, client, tmp_path, fake, meta):
    updates(tmp_path)
    rep = await go(update_job(), store, client, tmp_path, meta)
    assert rep.status == "ok", rep.errors
    assert limits(fake)[A1] == 1500.0
    rd = RevertData.open(rep.log_dir)
    assert rd is not None
    (t,) = rd.targets()
    assert t["entity"] == "account" and t["state"] == "ok" and t["url"] == client.profile.url
    recs = {r["record_id"]: r for r in rd.records(t["dest"])}
    rd.close()
    assert recs[A1]["before"]["creditlimit"] == 1000.0
    assert recs[A1]["before"]["telephone1"] == "555-0101"
    assert recs[A1]["etag_before"] == 'W/"10"'
    assert recs[A1]["result"] == "updated" and recs[A1]["op"] == "update"
    assert recs[A2]["before"].get("telephone1") is None
    assert recs[A1]["written"]["body"]["creditlimit"] == 1500.0
    assert rep.revert == {"available": True, "reason": None, "reverted_by": None}
    detail = json.loads(store.get_run(rep.run_id)["detail"])
    assert detail["revert_data"].endswith("revert-data.sqlite")


async def test_a_dry_run_keeps_no_revert_data(store, client, tmp_path, fake, meta):
    updates(tmp_path)
    rep = await go(update_job(), store, client, tmp_path, meta, dry_run=True)
    assert RevertData.open(rep.log_dir) is None
    assert rep.revert["available"] is False
    st = run_status(store, store.get_run(rep.run_id))
    assert st["available"] is False and "dry run" in st["reason"]
    with pytest.raises(RevertRefused, match="dry run"):
        await revert_dry_run(store, "dev", rep.run_id, conns=conns(client, store, meta))


async def test_revert_dry_run_plans_the_updates_back_and_writes_a_workbook(
    store, client, tmp_path, fake, meta
):
    updates(tmp_path)
    rep = await go(update_job(), store, client, tmp_path, meta)
    before = {k: dict(v) for k, v in fake.rows.items()}
    dry = await revert_dry_run(store, "dev", rep.run_id, conns=conns(client, store, meta))
    assert dry["status"] == "planned", dry["errors"]
    assert fake.rows == before, "a dry run of the revert writes nothing"
    assert dry["totals"]["restore"] == 2 and dry["totals"]["skipped"] == 0
    (line,) = dry["lines"]
    assert line["table"] == "account" and line["url"] == client.profile.url
    assert line["what"] == "restore 2 updated"
    wb = load_workbook(dry["review_file"])
    assert wb.sheetnames[:2] == ["Summary", "account"]
    assert {"Skipped", "Files", "Sent"} <= set(wb.sheetnames)
    rows = list(wb["account"].iter_rows(values_only=True))
    head = rows[0]
    assert head[:3] == ("action", "table", "accountid")
    assert "creditlimit (is now)" in head and "creditlimit (goes back to)" in head
    by_id = {r[2]: dict(zip(head, r, strict=True)) for r in rows[1:]}
    assert by_id[A1]["creditlimit (is now)"] == 1500
    assert by_id[A1]["creditlimit (goes back to)"] == 1000
    assert by_id[A1]["telephone1 (goes back to)"] == "555-0101"
    run = store.get_run(dry["run_id"])
    assert run["kind"] == "revert" and run["status"] == "planned"
    assert json.loads(run["detail"])["reverts"] == rep.run_id
    (cf,) = dry["change_files"]
    assert cf.endswith("limits - limits - revert (dry run).csv")


async def test_revert_writes_the_values_back_with_if_match(store, client, tmp_path, fake, meta):
    updates(tmp_path)
    rep = await go(update_job(), store, client, tmp_path, meta)
    c = conns(client, store, meta)
    dry = await revert_dry_run(store, "dev", rep.run_id, conns=c)
    fake.parts.clear()
    res = await revert_for_real(
        store, "dev", rep.run_id, conns=c, confirmed=True, plan_run=dry["run_id"]
    )
    assert res["status"] == "ok", res["errors"]
    assert limits(fake)[A1] == 1000.0 and limits(fake)[A2] == 2000.0
    assert fake.rows[A1]["telephone1"] == "555-0101"
    assert fake.rows[A2]["telephone1"] is None
    patches = {p.path: p for p in fake.of("PATCH")}
    assert patches[f"accounts({A1})"].headers["If-Match"] == 'W/"11"'
    assert set(patches[f"accounts({A1})"].body) == {"creditlimit", "telephone1"}
    assert res["results"]["restored"] == 2
    detail = json.loads(store.get_run(rep.run_id)["detail"])
    assert detail["reverted_by"] == res["run_id"]
    st = run_status(store, store.get_run(rep.run_id))
    assert st == {
        "available": False,
        "reason": f"already reverted by run {res['run_id']}",
        "reverted_by": res["run_id"],
    }
    report = json.loads(
        (tmp_path / "logs" / "limits" / str(rep.run_id) / "report.json").read_text()
    )
    assert report["revert"]["reverted_by"] == res["run_id"]


async def real(store, run_id, c, plan_run):
    return await revert_for_real(store, "dev", run_id, conns=c, confirmed=True, plan_run=plan_run)


async def test_revert_deletes_the_records_a_run_created(store, client, tmp_path, fake, meta):
    write_csv(
        tmp_path,
        "new.csv",
        [{"name": "Contoso N1", "limit": 10}, {"name": "Contoso N2", "limit": 20}],
    )
    rep = await go(CREATE_JOB, store, client, tmp_path, meta)
    assert rep.status == "ok", rep.errors
    made = [rid for rid in fake.rows if rid not in (A1, A2, A3)]
    assert len(made) == 2
    c = conns(client, store, meta)
    dry = await revert_dry_run(store, "dev", rep.run_id, conns=c)
    assert dry["totals"]["delete"] == 2, dry
    assert dry["lines"][0]["what"] == "delete 2 created"
    res = await real(store, rep.run_id, c, dry["run_id"])
    assert res["status"] == "ok", res["errors"]
    assert set(fake.rows) == {A1, A2, A3}
    deletes = fake.of("DELETE")
    assert {p.path for p in deletes} == {f"accounts({r})" for r in made}
    assert all(p.headers.get("If-Match", "").startswith('W/"') for p in deletes)


async def test_revert_recreates_deleted_records_with_the_same_id(
    store, client, tmp_path, fake, meta
):
    write_csv(tmp_path, "gone.csv", [{"accountid": A1}, {"accountid": A3}])
    rep = await go(DELETE_JOB, store, client, tmp_path, meta)
    assert rep.status == "ok", rep.errors
    assert set(fake.rows) == {A2}
    c = conns(client, store, meta)
    dry = await revert_dry_run(store, "dev", rep.run_id, conns=c)
    assert dry["totals"]["recreate"] == 2, dry
    res = await real(store, rep.run_id, c, dry["run_id"])
    assert res["status"] == "ok", res["errors"]
    assert set(fake.rows) == {A1, A2, A3}
    assert fake.rows[A1]["name"] == "Contoso A" and fake.rows[A1]["creditlimit"] == 1000.0
    assert fake.rows[A1]["telephone1"] == "555-0101"
    assert fake.rows[A1]["_primarycontactid_value"] == C1
    made = {t["accountid"]: t for _, t in fake.multiple} or {
        p.body["accountid"]: p.body for p in fake.of("POST")
    }
    assert set(made) == {A1, A3}
    assert made[A1]["primarycontactid@odata.bind"] == f"/contacts({C1})"
    assert "versionnumber" not in made[A1] and "createdon" not in made[A1]


async def test_revert_of_an_upsert_deletes_what_it_created_and_restores_what_it_updated(
    store, client, tmp_path, fake, meta
):
    write_csv(
        tmp_path,
        "sync.csv",
        [
            {"accountid": A1, "name": "Contoso A2", "limit": 1111},
            {"accountid": A9, "name": "Contoso New", "limit": 99},
        ],
    )
    rep = await go(UPSERT_JOB, store, client, tmp_path, meta)
    assert rep.status == "ok", rep.errors
    assert fake.rows[A1]["name"] == "Contoso A2" and A9 in fake.rows
    c = conns(client, store, meta)
    dry = await revert_dry_run(store, "dev", rep.run_id, conns=c)
    t = dry["totals"]
    assert (t["restore"], t["delete"]) == (1, 1), dry
    res = await real(store, rep.run_id, c, dry["run_id"])
    assert res["status"] == "ok", res["errors"]
    assert A9 not in fake.rows
    assert fake.rows[A1]["name"] == "Contoso A" and fake.rows[A1]["creditlimit"] == 1000.0


async def test_a_record_changed_since_the_run_is_skipped_and_listed(
    store, client, tmp_path, fake, meta
):
    updates(tmp_path)
    rep = await go(update_job(), store, client, tmp_path, meta)
    fake.edit(A2, creditlimit=2750.0)
    c = conns(client, store, meta)
    dry = await revert_dry_run(store, "dev", rep.run_id, conns=c)
    assert dry["totals"]["restore"] == 1 and dry["totals"]["skipped"] == 1
    (sk,) = dry["skipped"]
    assert sk["record_id"] == A2 and sk["why"] == "changed since the run: creditlimit"
    wb = load_workbook(dry["review_file"])
    skipped = list(wb["Skipped"].iter_rows(values_only=True))
    assert skipped[1][3] == A2 and "changed since the run" in skipped[1][5]
    res = await real(store, rep.run_id, c, dry["run_id"])
    assert res["status"] == "ok"
    assert limits(fake)[A1] == 1000.0 and limits(fake)[A2] == 2750.0


async def test_a_record_changed_after_the_revert_dry_run_is_refused_by_if_match(
    store, client, tmp_path, fake, meta
):
    updates(tmp_path)
    rep = await go(update_job(), store, client, tmp_path, meta)
    c = conns(client, store, meta)
    dry = await revert_dry_run(store, "dev", rep.run_id, conns=c)
    fake.edit(A1, telephone1="555-0999")
    res = await real(store, rep.run_id, c, dry["run_id"])
    assert res["status"] == "completed_with_errors"
    assert res["results"]["changed_since_run"] == 1 and res["results"]["restored"] == 1
    assert fake.rows[A1]["telephone1"] == "555-0999" and fake.rows[A1]["creditlimit"] == 1500.0
    out = {r["record_id"]: r["result"] for r in res["step_results"][0]["results"]}
    assert out[A1] == "changed since the run" and out[A2] == "ok"


async def test_files_are_restored_or_removed_unless_changed_since(
    store, client, tmp_path, fake, meta
):
    updates(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    (out / "limits.csv").write_text("earlier\n", encoding="utf-8")
    (out / "other.csv").write_text("earlier other\n", encoding="utf-8")
    extra = """- type: csv
  from: input
  path: ./out/limits.csv
- type: csv
  from: input
  path: ./out/new.csv
- type: csv
  from: input
  path: ./out/other.csv
"""
    rep = await go(update_job(extra), store, client, tmp_path, meta)
    assert rep.status == "ok", rep.errors
    assert (out / "new.csv").is_file() and "earlier" not in (out / "limits.csv").read_text()
    (out / "other.csv").write_text("edited by hand\n", encoding="utf-8")
    c = conns(client, store, meta)
    dry = await revert_dry_run(store, "dev", rep.run_id, conns=c)
    t = dry["totals"]
    assert (t["files_restore"], t["files_remove"], t["files_skipped"]) == (1, 1, 1)
    assert dry["files_skipped"][0]["why"] == "it changed since the run"
    res = await real(store, rep.run_id, c, dry["run_id"])
    assert res["status"] == "ok", res
    assert (out / "limits.csv").read_text() == "earlier\n"
    assert not (out / "new.csv").exists()
    assert (out / "other.csv").read_text() == "edited by hand\n"
    assert res["results"]["files_done"] == 2


async def test_what_was_sent_is_listed_as_not_recallable(store, client, tmp_path, fake, meta):
    updates(tmp_path)
    extra = """- type: http
  from: input
  url: https://hooks.contoso.com/limits
"""
    rep = await go(update_job(extra), store, client, tmp_path, meta)
    assert rep.status == "ok", rep.errors
    dry = await revert_dry_run(store, "dev", rep.run_id, conns=conns(client, store, meta))
    (s,) = dry["sent"]
    assert s["kind"] == "http" and s["target"] == "https://hooks.contoso.com/limits"
    assert s["count"] == 2 and s["at"]
    wb = load_workbook(dry["review_file"])
    sent = list(wb["Sent"].iter_rows(values_only=True))
    assert sent[1][2] == "http" and "can't be recalled" in sent[1][6]


async def test_a_real_revert_needs_confirmation(store, client, tmp_path, fake, meta):
    updates(tmp_path)
    rep = await go(update_job(), store, client, tmp_path, meta)
    c = conns(client, store, meta)
    with pytest.raises(RevertRefused, match="confirmation"):
        await revert_for_real(store, "dev", rep.run_id, conns=c, confirmed=False)
    assert limits(fake)[A1] == 1500.0


async def test_a_read_only_environment_refuses_the_real_revert(store, client, tmp_path, fake, meta):
    updates(tmp_path)
    rep = await go(update_job(), store, client, tmp_path, meta)
    ro = Profile(url=client.profile.url, auth=AuthMode.AZCLI, allow_writes=False)
    c = conns(client, store, meta, profile=ro)
    dry = await revert_dry_run(store, "dev", rep.run_id, conns=c)
    assert dry["status"] == "planned", "the dry run of the revert works on read-only"
    with pytest.raises(RevertRefused, match="read-only"):
        await real(store, rep.run_id, c, dry["run_id"])
    assert limits(fake)[A1] == 1500.0
    assert run_status(store, store.get_run(rep.run_id))["available"] is True


async def test_a_run_is_reverted_once_and_a_revert_of_the_revert_writes_it_again(
    store, client, tmp_path, fake, meta
):
    updates(tmp_path)
    rep = await go(update_job(), store, client, tmp_path, meta)
    c = conns(client, store, meta)
    res = await revert_for_real(store, "dev", rep.run_id, conns=c, confirmed=True)
    assert res["status"] == "ok" and limits(fake)[A1] == 1000.0
    with pytest.raises(RevertRefused, match="already reverted"):
        await revert_dry_run(store, "dev", rep.run_id, conns=c)
    with pytest.raises(RevertRefused, match="already reverted"):
        await revert_for_real(store, "dev", rep.run_id, conns=c, confirmed=True)
    again = await revert_for_real(store, "dev", res["run_id"], conns=c, confirmed=True)
    assert again["status"] == "ok", again["errors"]
    assert limits(fake)[A1] == 1500.0 and fake.rows[A1]["telephone1"] == "555-0201"
    assert json.loads(store.get_run(res["run_id"])["detail"])["reverted_by"] == again["run_id"]


async def test_a_revert_dry_run_belongs_to_one_run_and_is_written_once(
    store, client, tmp_path, fake, meta
):
    updates(tmp_path)
    rep = await go(update_job(), store, client, tmp_path, meta)
    write_csv(tmp_path, "new.csv", [{"name": "Contoso N1", "limit": 10}])
    other = await go(CREATE_JOB, store, client, tmp_path, meta)
    c = conns(client, store, meta)
    dry = await revert_dry_run(store, "dev", other.run_id, conns=c)
    with pytest.raises(RevertRefused, match="is of run"):
        await real(store, rep.run_id, c, dry["run_id"])
    done = await real(store, other.run_id, c, dry["run_id"])
    assert done["status"] == "ok"
    again = await revert_dry_run(store, "dev", rep.run_id, conns=c)
    await real(store, rep.run_id, c, again["run_id"])
    with pytest.raises(RevertRefused):
        await real(store, rep.run_id, c, again["run_id"])


async def test_an_applied_reviewed_plan_keeps_the_reviewed_values_without_reading_again(
    store, client, tmp_path
):
    from applyfixtures import A1 as B1
    from applyfixtures import JOB_YAML, Accounts
    from applyfixtures import metadata as reviewed_meta

    dv = Accounts()
    m = reviewed_meta()
    # Only the reads before writing are counted (no read-back after it).
    job_yaml = JOB_YAML.replace("concurrency: 1}", "concurrency: 1, verify_writes: false}")
    assert job_yaml != JOB_YAML
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        dv.install(router)
        dry = await go(job_yaml, store, client, tmp_path, m, dry_run=True)
        reads = dv.compare_reads
        rep = await go(job_yaml, store, client, tmp_path, m, apply_dry_run=dry.run_id)
        assert rep.status == "ok", rep.errors
        assert dv.compare_reads == reads, "the reviewed values are kept; nothing is read again"
    rd = RevertData.open(rep.log_dir)
    (t,) = rd.targets()
    recs = {r["record_id"]: r for r in rd.records(t["dest"])}
    files = rd.files()
    rd.close()
    assert recs[B1]["before"]["creditlimit"] == 1000.0
    assert recs[B1]["etag_before"] == 'W/"10"' and recs[B1]["result"] == "updated"
    assert [Path(f["path"]).name for f in files] == ["raised.csv"]
    assert files[0]["existed"] == 0


async def test_the_revert_keeps_the_destinations_bypass_options(
    store, client, tmp_path, fake, meta
):
    updates(tmp_path)
    job = update_job().replace(
        "options: {batch_size: 10, concurrency: 1}",
        "options: {batch_size: 10, concurrency: 1, bypass: [custom_sync]}",
        1,
    )
    rep = await go(job, store, client, tmp_path, meta)
    assert rep.status == "ok", rep.errors
    fake.parts.clear()
    res = await revert_for_real(
        store, "dev", rep.run_id, conns=conns(client, store, meta), confirmed=True
    )
    assert res["status"] == "ok", res["errors"]
    patches = fake.of("PATCH")
    assert patches and all(
        p.headers.get("MSCRM.BypassBusinessLogicExecution") == "CustomSync" for p in patches
    )


async def test_a_run_whose_values_before_writing_could_not_be_read_says_so(
    store, client, tmp_path, fake, meta, monkeypatch
):
    from d365tool.write import compare

    async def broken(self, records):
        raise compare.CompareError("HTTP 503: unavailable")

    updates(tmp_path)
    monkeypatch.setattr(compare.CurrentValues, "read", broken)
    rep = await go(update_job(), store, client, tmp_path, meta)
    monkeypatch.undo()
    assert rep.status == "ok", "keeping revert data never stops a run"
    assert limits(fake)[A1] == 1500.0
    assert any("can't be reverted" in w for w in rep.destinations[0].warnings)
    assert rep.revert["available"] is False and "couldn't be kept" in rep.revert["reason"]
    with pytest.raises(RevertRefused, match="couldn't be kept"):
        await revert_dry_run(store, "dev", rep.run_id, conns=conns(client, store, meta))
