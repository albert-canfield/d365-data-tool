"""Transient failures don't end a run, a killed run says where it was and resumes, and every
run keeps an incident trace (events.jsonl, progress.json) in its run folder."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import sys
from pathlib import Path

import httpx
import pytest
import respx
from relfixtures import BASE, Crash, FakeServer, job_yaml, metadata

from d365tool.asyncutil import stop_on_terminate
from d365tool.client import DataverseClient
from d365tool.jobs import control as control_mod
from d365tool.jobs import journal, load_job
from d365tool.jobs.control import mark_interrupted
from d365tool.jobs.runner import JobRunner, RunOptions, run_job

N = 120  # 5 pages of 25; 12 create batches of 10


@pytest.fixture(autouse=True)
def fast_polls(monkeypatch):
    monkeypatch.setattr(control_mod, "POLL_S", 0.0)
    monkeypatch.setattr(control_mod, "PAUSED_POLL_S", 0.01)


@pytest.fixture
def server():
    fake = FakeServer(N)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        fake.install(router)
        yield fake


class Tokens:
    def __init__(self) -> None:
        self.calls = 0
        self.invalidated = 0

    async def get_token(self) -> str:
        self.calls += 1
        return f"tok{self.invalidated}"

    def invalidate(self) -> None:
        self.invalidated += 1

    async def close(self) -> None:
        pass


@pytest.fixture
def slept():
    return []


@pytest.fixture
def dv(profile, slept):
    async def sleep(s: float) -> None:
        slept.append(s)

    c = DataverseClient(profile, token_provider=Tokens(), sleep=sleep, http2=False)
    yield c
    asyncio.run(c.aclose())


def go(job, store, client, profile, tmp_path, **kw):
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs")
    return run_job(
        job,
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=opts,
        metadata=metadata(),
        **kw,
    )


def lines(rep) -> list[dict]:
    path = Path(rep.log_dir) / journal.EVENTS
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def progress(rep) -> dict:
    return json.loads((Path(rep.log_dir) / journal.PROGRESS).read_text(encoding="utf-8"))


def unavailable(status: int = 503, **headers: str) -> httpx.Response:
    return httpx.Response(
        status, headers=headers, json={"error": {"code": "0x80072321", "message": "busy"}}
    )


# transient failures


async def test_a_429_mid_paging_waits_its_retry_after_and_is_traced(
    store, dv, profile, tmp_path, server, slept
):
    left = {"n": 2}

    def throttle(page: int):
        if page == 3 and left["n"]:
            left["n"] -= 1
            return unavailable(429, **{"Retry-After": "7", "x-ms-service-request-id": "req-1"})
        return None

    server.before_read = throttle
    rep = await go(load_job(job_yaml()), store, dv, profile, tmp_path)
    assert rep.status == "ok", rep.errors
    assert server.reads == [1, 2, 3, 3, 3, 4, 5]
    assert slept[:2] == [7.0, 7.0]
    assert len(server.contacts) == N

    retries = [e for e in lines(rep) if e["kind"] == "retry"]
    assert len(retries) == 2
    r = retries[0]
    assert r["status"] == 429 and r["delay_s"] == 7.0 and r["attempt"] == 1
    assert r["request_id"] == "req-1" and r["code"] == "0x80072321"
    assert r["what"] == "GET accounts" and r["node"] == "source:accounts/page:3"
    log = (Path(rep.log_dir) / "run.log").read_text(encoding="utf-8")
    assert "[source:accounts/page:3] retry 1/10 of GET accounts in 7.0s: HTTP 429" in log
    assert "request id req-1" in log


async def test_a_503_storm_on_a_page_is_waited_out_with_the_same_cookie(
    store, dv, profile, tmp_path, server, slept
):
    """Past the client's retries the runner waits for the service and asks for the same
    page again (FakeServer checks the paging cookie); the run never fails."""
    left = {"n": 9}

    def storm(page: int):
        if page == 4 and left["n"]:
            left["n"] -= 1
            return unavailable()
        return None

    server.before_read = storm
    rep = await go(load_job(job_yaml()), store, dv, profile, tmp_path)
    assert rep.status == "ok", rep.errors
    assert server.reads.count(4) == 10 and server.reads[-1] == 5
    assert 15.0 in slept
    waits = [e for e in lines(rep) if e["kind"] == "outage_wait"]
    assert len(waits) == 1 and waits[0]["delay_s"] == 15.0
    assert "HTTP 503" in waits[0]["reason"]
    failed = [e for e in lines(rep) if e["kind"] == "request_failed"]
    assert failed and failed[0]["status"] == 503 and failed[0]["attempts"] == 6
    assert len(server.contacts) == N and rep.sources["accounts"]["rows"] == N


async def test_timeouts_while_writing_are_waited_out_and_each_row_written_once(
    store, dv, profile, tmp_path, server
):
    def slow(n: int):
        if 3 <= n <= 10:
            raise httpx.ReadTimeout("timed out")
        return None

    server.before_create = slow
    rep = await go(load_job(job_yaml()), store, dv, profile, tmp_path)
    assert rep.status == "ok", rep.errors
    assert len(server.contacts) == N and server.no_id_creates == 0
    d = rep.destinations[0]
    assert d.failed == 0 and d.reconciled is True
    kinds = [e["kind"] for e in lines(rep)]
    assert "outage_wait" in kinds
    batches = [e for e in lines(rep) if e["kind"] == "batch"]
    assert len(batches) == 12 and all(b["failed"] == 0 for b in batches)


async def test_a_token_that_expires_mid_run_is_renewed(store, dv, profile, tmp_path, server):
    once = {"done": False}

    def expired(page: int):
        if page == 2 and not once["done"]:
            once["done"] = True
            return httpx.Response(401, json={"error": {"code": "", "message": "token expired"}})
        return None

    server.before_read = expired
    rep = await go(load_job(job_yaml()), store, dv, profile, tmp_path)
    assert rep.status == "ok", rep.errors
    assert dv._tokens.invalidated == 1
    assert [e["kind"] for e in lines(rep)].count("token_refresh") == 1


async def test_retry_limits_come_from_the_job(store, dv, profile, tmp_path, server):
    yaml = job_yaml() + "resilience:\n  max_retries: 1\n  outage_wait: 0\n"
    server.before_read = lambda page: unavailable(502) if page == 2 else None
    rep = await go(load_job(yaml), store, dv, profile, tmp_path)
    assert rep.status == "failed"
    assert "HTTP 502" in rep.errors[0]
    assert server.reads == [1, 2, 2]
    # The client gets its own settings back after the run.
    assert dv.retry.max_retries == 5 and dv._max_retries == 5


# a killed run


async def test_a_run_killed_between_pages_says_where_it_was_and_resumes(
    store, dv, profile, tmp_path, server
):
    """The process dies while page 4 is read (nothing after that runs: no report, no
    clean-up). The next start marks the run interrupted in the store and its folder; the
    resumed run reads on from page 4 and creates every record exactly once."""
    job = load_job(job_yaml())
    kept: dict[str, bytes] = {}

    def die(page: int):
        if page == 4:
            folder = next((tmp_path / "logs").glob("*/*"))
            for f in ("report.json", journal.PROGRESS, journal.EVENTS):
                kept[f] = (folder / f).read_bytes()
            raise Crash("power cut")
        return None

    server.before_read = die
    with pytest.raises(Crash):
        await go(job, store, dv, profile, tmp_path)
    run_id = store.list_runs_of_kind("job")[0]["id"]
    folder = next((tmp_path / "logs").glob("*/*"))
    # What a killed process leaves: the files as they were, the run still "running".
    for f, data in kept.items():
        (folder / f).write_bytes(data)
    store.control_update(run_id, state="running")
    store.set_run_status(run_id, "running")

    prog = json.loads(kept[journal.PROGRESS])
    assert prog["status"] == "running" and prog["current_node"] == "source:accounts/page:4"
    assert prog["last_checkpoint"]["key"] == "source:accounts"
    assert prog["last_checkpoint"]["page"] == 3 and prog["last_checkpoint"]["rows"] == 75
    assert prog["rows_read"] == 75
    assert json.loads(kept["report.json"])["status"] == "running"

    assert mark_interrupted(store) == [run_id]
    assert store.get_run(run_id)["status"] == "interrupted"
    assert json.loads((folder / journal.PROGRESS).read_text())["status"] == "interrupted"
    assert json.loads((folder / "report.json").read_text())["status"] == "interrupted"
    last = (folder / journal.EVENTS).read_text().splitlines()[-1]
    assert json.loads(last)["kind"] == "interrupted"

    server.before_read = None
    before = len(server.reads)
    rep = await go(job, store, dv, profile, tmp_path, resume_from=run_id)
    assert rep.status == "ok", rep.errors
    assert server.reads[before:] == [4, 5]
    assert len(server.contacts) == N and server.no_id_creates == 0
    assert rep.destinations[0].written == N and rep.destinations[0].reconciled is True
    assert progress(rep)["status"] == "ok" and progress(rep)["rows_written"] == N
    kinds = [e["kind"] for e in lines(rep)]
    assert "run_resumed" in kinds and kinds[-1] == "run_finished"


async def test_creates_keep_their_ids_across_a_resume(store, dv, profile, tmp_path, server):
    """Killed after the service stored a batch but before the reply: the resumed run sends
    that batch again with the same ids, so nothing is created twice."""
    job = load_job(job_yaml())
    server.after_create = lambda n: (_ for _ in ()).throw(Crash("killed")) if n == 4 else None
    with pytest.raises(Crash):
        await go(job, store, dv, profile, tmp_path)
    first = dict(server.contacts)
    run_id = store.list_runs_of_kind("job")[0]["id"]
    server.after_create = None
    rep = await go(job, store, dv, profile, tmp_path, resume_from=run_id)
    assert rep.status == "ok", rep.errors
    assert set(first) <= set(server.contacts) and len(server.contacts) == N
    assert server.duplicate_replies == 1 and server.no_id_creates == 0


# exceptions


async def test_an_unexpected_error_is_logged_with_its_traceback(
    store, dv, profile, tmp_path, server, monkeypatch
):
    from d365tool.jobs import runner as runner_mod

    real = runner_mod.dvsource.record_row
    calls = {"n": 0}

    def broken(rec, columns):
        calls["n"] += 1
        if calls["n"] == 30:
            raise KeyError("accountnumber")
        return real(rec, columns)

    monkeypatch.setattr(runner_mod.dvsource, "record_row", broken)
    rep = await go(load_job(job_yaml()), store, dv, profile, tmp_path)
    assert rep.status == "failed"
    assert rep.errors == [
        "source accounts: unexpected KeyError: 'accountnumber' (traceback in run.log)"
    ]
    log = (Path(rep.log_dir) / "run.log").read_text(encoding="utf-8")
    assert "Traceback (most recent call last)" in log and "in broken" in log
    err = [e for e in lines(rep) if e["kind"] == "error"]
    assert len(err) == 1 and err[0]["error"] == "KeyError"
    assert err[0]["node"] == "source:accounts/page:2" and "in broken" in err[0]["traceback"]
    p = progress(rep)
    assert p["status"] == "failed" and p["last_error"]["error"] == "KeyError"
    assert json.loads((Path(rep.log_dir) / "report.json").read_text())["status"] == "failed"
    assert store.control_get(rep.run_id)["state"] == "failed"


async def test_an_engine_error_mid_load_ends_the_run_resumable(
    store, dv, profile, tmp_path, server, monkeypatch
):
    """A defect in a write worker doesn't hang the load or leave the other workers going:
    the run fails with a clear line, the write run stays resumable, and the resumed run
    writes the rest once."""
    from d365tool.write.executor import Executor

    real = Executor.run_batch
    calls = {"n": 0}

    async def flaky(self, recs):
        calls["n"] += 1
        if calls["n"] == 4:
            raise TypeError("unsupported operand")
        return await real(self, recs)

    monkeypatch.setattr(Executor, "run_batch", flaky)
    job = load_job(job_yaml(concurrency=2))
    rep = await go(job, store, dv, profile, tmp_path)
    assert rep.status == "failed"
    assert "unexpected TypeError: unsupported operand" in rep.errors[0]
    wr = store.list_runs_of_kind("load")[0]
    assert wr["status"] == "interrupted"
    log = (Path(rep.log_dir) / "run.log").read_text()
    assert "Traceback" in log and "TypeError: unsupported operand" in log
    write_log = next(Path(rep.log_dir).glob("*/run.log")).read_text()
    assert "unexpected error TypeError" in write_log
    assert len(server.contacts) < N

    monkeypatch.setattr(Executor, "run_batch", real)
    again = await go(job, store, dv, profile, tmp_path, resume_from=rep.run_id)
    assert again.status == "ok", again.errors
    assert len(server.contacts) == N and server.no_id_creates == 0


async def test_report_json_is_written_while_the_run_goes(store, dv, profile, tmp_path, server):
    seen: list[str] = []

    def peek(n: int):
        folder = next((tmp_path / "logs").glob("*/*"))
        seen.append(json.loads((folder / "report.json").read_text())["status"])
        return None

    server.before_create = peek
    rep = await go(load_job(job_yaml()), store, dv, profile, tmp_path)
    assert rep.status == "ok"
    assert set(seen) == {"running"}
    assert json.loads((Path(rep.log_dir) / "report.json").read_text())["status"] == "ok"


# stalls and signals


async def test_the_watchdog_names_the_request_a_stalled_run_waits_on(store, profile, tmp_path):
    fake = FakeServer(30)

    async def slow_read(request: httpx.Request) -> httpx.Response:
        if 'page="2"' in request.url.params["fetchXml"]:
            await asyncio.sleep(0.5)
        return fake.read(request)

    client = DataverseClient(profile, token_provider=Tokens(), http2=False)
    yaml = job_yaml() + "resilience:\n  stall_warning: 0.1\n"
    try:
        with respx.mock(assert_all_called=False) as router:
            fake.install(router)
            router.routes.clear()
            router.get(BASE + "accounts").mock(side_effect=slow_read)
            router.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(
                side_effect=fake.create
            )
            rep = await go(load_job(yaml), store, client, profile, tmp_path)
    finally:
        await client.aclose()
    assert rep.status == "ok", rep.errors
    log = (Path(rep.log_dir) / "run.log").read_text(encoding="utf-8")
    assert "warning: no progress for 0 s; waiting on GET accounts for" in log
    stall = next(e for e in lines(rep) if e["kind"] == "stall")
    assert stall["waiting_on"][0]["what"] == "GET accounts"


def test_stalled_says_what_is_outstanding(tmp_path):
    now = {"t": 1000.0}
    j = journal.Journal(tmp_path, 7, job="j", profile="dev", clock=lambda: now["t"])
    j.at("dest:load/chunk:0/batch:3")
    assert j.stalled(600) is None
    j.wait_begin("POST contacts/Microsoft.Dynamics.CRM.CreateMultiple")
    now["t"] += 601
    msg = j.stalled(600)
    assert msg == (
        "no progress for 10 min 01 s; waiting on POST "
        "contacts/Microsoft.Dynamics.CRM.CreateMultiple for 10 min 01 s"
    )
    assert j.stalled(600) is None  # once per period
    now["t"] += 600
    assert j.stalled(600) is not None
    j.close("ok")
    rec = [json.loads(x) for x in (tmp_path / journal.EVENTS).read_text().splitlines()]
    assert [r["kind"] for r in rec] == ["stall", "stall"]
    assert all({"ts", "run_id", "seq", "kind", "node"} <= set(r) for r in rec)
    assert rec[0]["node"] == "dest:load/chunk:0/batch:3"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
async def test_sigterm_stops_at_the_next_gate_and_the_run_resumes(
    store, dv, profile, tmp_path, server
):
    job = load_job(job_yaml())
    runners: list[JobRunner] = []

    def term(page: int):
        if page == 2:
            os.kill(os.getpid(), signal.SIGTERM)
        return None

    server.before_read = term
    with stop_on_terminate(lambda why: runners[0].request_stop(why)):
        rep = await go(job, store, dv, profile, tmp_path, on_runner=runners.append)
    assert rep.status == "stopped"
    assert server.reads[:2] == [1, 2] and len(server.reads) < 5 and len(server.contacts) == 0
    kinds = [e["kind"] for e in lines(rep)]
    assert "stop_requested" in kinds and kinds[-1] == "run_finished"
    log = (Path(rep.log_dir) / "run.log").read_text(encoding="utf-8")
    assert "stop requested (SIGTERM)" in log and log.rstrip().endswith("finished: stopped")

    server.before_read = None
    again = await go(job, store, dv, profile, tmp_path, resume_from=rep.run_id)
    assert again.status == "ok", again.errors
    assert sorted(set(server.reads)) == [1, 2, 3, 4, 5] and len(server.contacts) == N


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
async def test_a_second_sigterm_cancels_at_once():
    asked: list[str] = []

    async def body() -> None:
        with stop_on_terminate(asked.append, grace=30):
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(0.05)
            assert asked == ["SIGTERM"]
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(5)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.create_task(body()), 2)


def test_journal_lines_survive_a_half_written_line(tmp_path):
    (tmp_path / journal.EVENTS).write_text('{"kind": "node_started"}\n{"kind": "ret')
    j = journal.Journal(tmp_path, 1, job="j", profile="dev")
    j.record("retry", what="GET accounts", attempt=1, max=5, delay_s=1.0, status=503)
    j.close("ok")
    rows = (tmp_path / journal.EVENTS).read_text().splitlines()
    assert len(rows) == 2 and json.loads(rows[1])["kind"] == "retry"
    events, total = journal.read_events(tmp_path, errors_only=True)
    assert total == 1 and events[0]["status"] == 503


def test_cli_runs_show_trace(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from d365tool.cli import app
    from d365tool.store import open_store

    runner = CliRunner()
    r = runner.invoke(app, ["profile", "add", "dev", "--url", "https://org.crm.dynamics.com"])
    assert r.exit_code == 0, r.output
    folder = tmp_path / "run"
    folder.mkdir()
    with open_store("dev") as store:
        run_id = store.start_run("job", "contoso")
        store.finish_run(run_id, "failed", detail=json.dumps({"log_dir": str(folder)}))
    j = journal.Journal(folder, run_id, job="contoso", profile="dev")
    j.at("source:accounts/page:4")
    j.record(
        "request_failed",
        what="GET accounts",
        attempts=6,
        status=503,
        code="0x80072321",
        message="busy",
        request_id="req-9",
    )
    j.checkpoint("source:accounts", {"done": False, "rows": 75, "page": 3, "columns": ["x"]})
    j.close("failed")
    r = runner.invoke(app, ["runs", str(run_id), "--profile", "dev", "--trace", "--errors"])
    assert r.exit_code == 0, r.output
    out = r.output
    assert "source:accounts/page:4" in out and "request id req-9" in out
    assert "source:accounts (rows 75, page 3" in out.replace("\n", " ") or "page 3" in out
    assert "1 errors, retries and warnings" in out
    shutil.rmtree(folder)
