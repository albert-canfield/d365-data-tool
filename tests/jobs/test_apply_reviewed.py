"""Apply exactly what a dry run reviewed, with the change check (If-Match on each record)."""

from __future__ import annotations

import csv
import json

import pytest
import respx
from applyfixtures import A1, A2, A3, A4, JOB_YAML, Accounts, metadata

from d365tool.config import AuthMode, Profile
from d365tool.jobs import control as control_mod
from d365tool.jobs import load_job, reviewed
from d365tool.jobs.control import StoreRunControl
from d365tool.jobs.runner import JobRefused, RunOptions, run_job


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


def go(job, store, client, tmp_path, *, profile_name="dev", profile=None, **kw):
    opts_kw = {k: kw.pop(k) for k in list(kw) if k in RunOptions.__dataclass_fields__}
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", **opts_kw)
    return run_job(
        job,
        profile_name=profile_name,
        profile=profile or client.profile,
        store=store,
        client=client,
        options=opts,
        metadata=kw.pop("meta"),
        **kw,
    )


async def dry_run(store, client, tmp_path, meta, job=None):
    rep = await go(job or load_job(JOB_YAML), store, client, tmp_path, meta=meta, dry_run=True)
    assert rep.status == "planned", rep.errors
    return rep


def limits(fake):
    return {rid: r["creditlimit"] for rid, r in fake.rows.items()}


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


async def test_a_dry_run_keeps_its_reviewed_plan_with_each_records_version(
    store, client, tmp_path, fake, meta
):
    rep = await dry_run(store, client, tmp_path, meta)
    rv = reviewed.read_reviewed(rep.run_id, tmp_path / "logs" / "credit-raise" / str(rep.run_id))
    assert rv.info["profile"] == "dev" and rv.info["writes"] == 6
    assert rv.dests[0]["versions_ok"] is True
    from d365tool.write.engine import unpack_plan_data

    (meta0, _, blob), *_ = rv.chunks(0)
    recs = unpack_plan_data(blob)["records"]
    assert {r["record_id"]: r["etag"] for r in recs} == {
        A1: 'W/"10"',
        A2: 'W/"20"',
        A3: 'W/"30"',
    }
    assert all(r["batch_only"] for r in recs)
    assert recs[0]["reviewed"]["creditlimit"] == 1000.0
    assert not fake.patches() and not fake.multiple


async def test_apply_writes_exactly_the_dry_run_rows_without_reading_the_sources(
    store, client, tmp_path, fake, meta
):
    dry = await dry_run(store, client, tmp_path, meta)
    reads = fake.source_reads
    # A record made after the review isn't in the plan, so it isn't written.
    fake.rows[A4] = {"accountid": A4, "name": "Contoso D", "creditlimit": 9.0, "v": 1}
    rep = await go(load_job(JOB_YAML), store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id)
    assert rep.status == "ok", rep.errors
    assert fake.source_reads == reads, "the source is not read again"
    assert limits(fake) == {A1: 1100.0, A2: 2100.0, A3: 3100.0, A4: 9.0}
    sent = {p.path: p.headers.get("If-Match") for p in fake.patches()}
    assert sent == {
        f"accounts({A1})": 'W/"10"',
        f"accounts({A2})": 'W/"20"',
        f"accounts({A3})": 'W/"30"',
    }
    assert not fake.multiple, "change-checked writes go through $batch"
    d = rep.destinations[0]
    assert d.written == 3 and d.changed_since_review == 0 and d.reconciled is True
    assert rep.applied_from == dry.run_id
    assert "source:accounts" in rep.skipped_nodes and "step:raised" in rep.skipped_nodes
    # The file destination is produced from the dry run's staged rows.
    out = read_csv(tmp_path / "out" / "raised.csv")
    assert [r["newlimit"] for r in out] == ["1100.0", "2100.0", "3100.0"]
    detail = json.loads(store.get_run(rep.run_id)["detail"])
    assert detail["applied_from"] == dry.run_id and detail["dry_run"] is False
    assert reviewed.applied_runs(store, dry.run_id) == [rep.run_id]


async def test_a_second_apply_of_the_same_dry_run_is_refused(store, client, tmp_path, fake, meta):
    dry = await dry_run(store, client, tmp_path, meta)
    job = load_job(JOB_YAML)
    first = await go(job, store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id)
    assert first.status == "ok"
    with pytest.raises(JobRefused, match=f"already applied in run {first.run_id}"):
        await go(job, store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id)
    assert limits(fake)[A1] == 1100.0, "the increase is applied once"


async def test_apply_is_refused_when_the_job_changed(store, client, tmp_path, fake, meta):
    dry = await dry_run(store, client, tmp_path, meta)
    changed = load_job(JOB_YAML.replace("increase: 100", "increase: 150"))
    with pytest.raises(JobRefused, match="changed since dry run"):
        await go(changed, store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id)
    with pytest.raises(JobRefused, match="changed since dry run"):
        await go(
            load_job(JOB_YAML),
            store,
            client,
            tmp_path,
            meta=meta,
            apply_dry_run=dry.run_id,
            vars={"increase": 7},
        )
    assert not fake.patches()


RATES_JOB = JOB_YAML.replace(
    "sources:\n", "sources:\n  rates:\n    type: csv\n    path: rates.csv\n", 1
).replace(
    "creditlimit + :increase AS newlimit FROM accounts",
    "creditlimit + (SELECT CAST(amount AS REAL) FROM rates) AS newlimit FROM accounts",
)


async def test_apply_is_refused_when_an_input_file_changed(store, client, tmp_path, fake, meta):
    (tmp_path / "rates.csv").write_text("amount\n100\n", encoding="utf-8")
    dry = await dry_run(store, client, tmp_path, meta, job=load_job(RATES_JOB))
    (tmp_path / "rates.csv").write_text("amount\n150\n", encoding="utf-8")
    with pytest.raises(JobRefused, match="rates.csv changed since dry run"):
        await go(load_job(RATES_JOB), store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id)
    assert not fake.patches()


async def test_a_file_another_job_writes_is_not_checked(store, client, tmp_path, fake, meta):
    (tmp_path / "rates.csv").write_text("amount\n100\n", encoding="utf-8")
    (tmp_path / "make-rates.yaml").write_text(
        "job: make-rates\nsources:\n  r: {type: csv, path: seed.csv}\n"
        "destinations:\n- {type: csv, from: r, path: rates.csv}\n",
        encoding="utf-8",
    )
    dry = await dry_run(store, client, tmp_path, meta, job=load_job(RATES_JOB))
    (tmp_path / "rates.csv").write_text("amount\n100\n\n", encoding="utf-8")
    rep = await go(
        load_job(RATES_JOB), store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id
    )
    assert rep.status == "ok", rep.errors


async def test_apply_is_refused_when_the_dry_run_is_too_old(store, client, tmp_path, fake, meta):
    dry = await dry_run(store, client, tmp_path, meta)
    with pytest.raises(JobRefused, match="hours old"):
        await go(
            load_job(JOB_YAML),
            store,
            client,
            tmp_path,
            meta=meta,
            apply_dry_run=dry.run_id,
            apply_max_age=1e-9,
        )
    job = load_job(JOB_YAML)
    job.apply_max_age = 1e-9
    # The job's own limit (it is part of the job, so the dry run must have it too).
    dry2 = await dry_run(store, client, tmp_path, meta, job=job)
    with pytest.raises(JobRefused, match="hours old"):
        await go(job, store, client, tmp_path, meta=meta, apply_dry_run=dry2.run_id)
    assert not fake.patches()


async def test_apply_is_refused_on_another_profile_or_environment(
    store, client, tmp_path, fake, meta
):
    # A job that names no profile (one that does is refused elsewhere by the environment
    # guard).
    job = load_job(JOB_YAML.replace("profile: dev\n", ""))
    dry = await dry_run(store, client, tmp_path, meta, job=job)
    with pytest.raises(JobRefused, match="ran on profile 'dev'"):
        await go(job, store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id,
                 profile_name="prod")  # fmt: skip
    moved = Profile(url="https://other.crm.dynamics.com", auth=AuthMode.AZCLI, allow_writes=True)
    with pytest.raises(JobRefused, match="now points at"):
        await go(job, store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id, profile=moved)
    read_only = Profile(url=client.profile.url, auth=AuthMode.AZCLI, allow_writes=False)
    with pytest.raises(JobRefused, match="read-only"):
        await go(job, store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id,
                 profile=read_only)  # fmt: skip
    assert not fake.patches()
    assert reviewed.applied_runs(store, dry.run_id) == []


async def test_a_record_changed_since_the_review_is_not_written_and_is_listed(
    store, client, tmp_path, fake, meta
):
    dry = await dry_run(store, client, tmp_path, meta)
    # Someone raises A2's limit by hand after the review.
    fake.edit(A2, creditlimit=2500.0)
    rep = await go(load_job(JOB_YAML), store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id)
    assert rep.status == "completed_with_errors", rep.errors
    assert limits(fake) == {A1: 1100.0, A2: 2500.0, A3: 3100.0}
    d = rep.destinations[0]
    assert d.changed_since_review == 1 and d.written == 2 and d.failed == 0
    assert d.reconciled is True and d.reconciliation["changed_since_review"] == 1
    assert rep.changed_since_review == 1
    rows = read_csv(d.changed_file)
    assert len(rows) == 1
    row = rows[0]
    assert row["accountid"] == A2 and row["action"] == "update"
    assert float(row["creditlimit (reviewed)"]) == 2000.0
    assert float(row["creditlimit (now)"]) == 2500.0
    assert float(row["creditlimit (new)"]) == 2100.0
    assert row["changed since review"] == "creditlimit"
    assert "changed since it was read" in row["reason"]
    # Refused once, never sent again.
    assert [p.path for p in fake.patches()].count(f"accounts({A2})") == 1
    detail = json.loads(store.get_run(rep.run_id)["detail"])
    assert detail["changed_since_review"] == 1


async def test_a_refused_record_already_holding_the_planned_values_counts_as_written(
    store, client, tmp_path, fake, meta
):
    """An earlier attempt of the batch wrote it (its reply was lost): 412, but the record
    holds exactly what was planned."""
    dry = await dry_run(store, client, tmp_path, meta)
    fake.edit(A1, creditlimit=1100.0)
    rep = await go(load_job(JOB_YAML), store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id)
    assert rep.status == "ok", rep.errors
    d = rep.destinations[0]
    assert d.written == 3 and d.changed_since_review == 0
    assert limits(fake) == {A1: 1100.0, A2: 2100.0, A3: 3100.0}


async def test_retry_failed_writes_only_the_rows_that_failed_with_their_versions(
    store, client, tmp_path, fake, meta
):
    dry = await dry_run(store, client, tmp_path, meta)
    job = load_job(JOB_YAML)
    fake.fail[A3] = (400, "0x80040265")
    first = await go(job, store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id)
    assert first.status == "completed_with_errors"
    assert first.destinations[0].failed == 1
    assert limits(fake) == {A1: 1100.0, A2: 2100.0, A3: 3000.0}
    with pytest.raises(JobRefused, match="already applied"):
        await go(job, store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id)

    fake.fail.clear()
    sent = len(fake.patches())
    again = await go(job, store, client, tmp_path, meta=meta, retry_failed=first.run_id)
    assert again.status == "ok", again.errors
    retried = fake.patches()[sent:]
    assert [(p.path, p.headers["If-Match"]) for p in retried] == [(f"accounts({A3})", 'W/"30"')]
    assert limits(fake) == {A1: 1100.0, A2: 2100.0, A3: 3100.0}
    d = again.destinations[0]
    assert d.written == 1 and d.skipped == 2 and d.reconciled is True
    assert again.applied_from == dry.run_id and again.retry_of == first.run_id
    assert reviewed.applied_runs(store, dry.run_id) == [first.run_id, again.run_id]
    # The file destination was done by the first run; the retry doesn't redo it.
    assert any("not repeated" in w for w in again.destinations[1].warnings)
    # Only the last run of the chain can be continued.
    with pytest.raises(JobRefused, match=f"continued by run {again.run_id}"):
        await go(job, store, client, tmp_path, meta=meta, retry_failed=first.run_id)


async def test_retry_failed_of_a_normal_run_is_refused(store, client, tmp_path, fake, meta):
    job = load_job(JOB_YAML)
    rep = await go(job, store, client, tmp_path, meta=meta)
    assert rep.status == "ok", rep.errors
    with pytest.raises(JobRefused, match="didn't apply a dry run"):
        await go(job, store, client, tmp_path, meta=meta, retry_failed=rep.run_id)


async def test_a_stopped_apply_resumes_without_writing_a_batch_again(
    store, client, tmp_path, fake, meta
):
    dry = await dry_run(store, client, tmp_path, meta)
    job = load_job(JOB_YAML)
    ctl = StoreRunControl.start(store, "job", job.job)
    fake.before_batch = lambda n: ctl.command("stop") if n == 2 else None
    rep = await go(job, store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id, control=ctl)
    assert rep.status == "stopped"
    assert limits(fake) == {A1: 1100.0, A2: 2100.0, A3: 3000.0}
    fake.before_batch = None
    reads = fake.source_reads
    with pytest.raises(JobRefused, match="resume it"):
        await go(job, store, client, tmp_path, meta=meta, retry_failed=rep.run_id)
    again = await go(job, store, client, tmp_path, meta=meta, resume_from=rep.run_id)
    assert again.status == "ok", again.errors
    assert again.applied_from == dry.run_id
    assert fake.source_reads == reads
    paths = [p.path for p in fake.patches()]
    assert paths.count(f"accounts({A1})") == 1 and paths.count(f"accounts({A2})") == 1
    assert limits(fake) == {A1: 1100.0, A2: 2100.0, A3: 3100.0}
    assert again.destinations[0].reconciled is True


async def test_write_if_unchanged_checks_each_record_on_a_normal_run(
    store, client, tmp_path, fake, meta
):
    job = load_job(JOB_YAML + "write_if_unchanged: true\n")
    # A2 changes between planning (its version read) and the write.
    fake.before_batch = lambda n: fake.edit(A2, name="Contoso B2") if n == 1 else None
    rep = await go(job, store, client, tmp_path, meta=meta)
    assert rep.status == "completed_with_errors", rep.errors
    assert not fake.multiple
    assert all(p.headers.get("If-Match", "*") != "*" for p in fake.patches())
    assert limits(fake) == {A1: 1100.0, A2: 2000.0, A3: 3100.0}
    d = rep.destinations[0]
    assert d.changed_since_review == 1
    row = read_csv(d.changed_file)[0]
    assert row["accountid"] == A2 and row["changed since review"] == ""


async def test_a_normal_run_still_writes_without_the_check(store, client, tmp_path, fake, meta):
    rep = await go(load_job(JOB_YAML), store, client, tmp_path, meta=meta)
    assert rep.status == "ok", rep.errors
    assert len(fake.multiple) == 3 and not fake.patches()


async def test_a_dry_run_without_versions_cant_be_applied(store, client, tmp_path, fake, meta):
    job = load_job(JOB_YAML + "compare: false\n")
    dry = await dry_run(store, client, tmp_path, meta, job=job)
    rep = await go(job, store, client, tmp_path, meta=meta, apply_dry_run=dry.run_id)
    assert rep.status == "failed"
    assert any("compare: false" in e for e in rep.errors)
    assert not fake.patches() and not fake.multiple
