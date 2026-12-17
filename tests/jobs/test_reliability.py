"""Pause / stop / resume, crash recovery and idempotent creates, against a fake Dataverse."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time

import httpx
import pytest
import respx
from relfixtures import Crash, FakeServer, job_yaml, metadata

from d365tool.jobs import control as control_mod
from d365tool.jobs import load_job
from d365tool.jobs.control import StoreRunControl, mark_interrupted, read_events
from d365tool.jobs.execution import RunState
from d365tool.jobs.runner import JobRefused, RunOptions, run_job
from d365tool.store import Store

N = 120  # source rows: 5 pages of 25; 12 create batches of 10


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


@pytest.fixture
def meta():
    return metadata()


def go(job, store, client, profile, tmp_path, **kw):
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", force=kw.pop("force", False))
    return run_job(
        job,
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=opts,
        metadata=kw.pop("meta"),
        **kw,
    )


def table(rep, name):
    con = sqlite3.connect(rep.database)
    try:
        return con.execute(f'SELECT * FROM "{name}"').fetchall()
    finally:
        con.close()


def assert_exactly_once(server: FakeServer) -> None:
    assert len(server.contacts) == N
    assert server.no_id_creates == 0
    names = sorted(c["lastname"] for c in server.contacts.values())
    assert names == [f"Contoso {i:06d}" for i in range(N)]


async def wait_state(store: Store, run_id: int, state: RunState, timeout: float = 5) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        row = store.control_get(run_id)
        if row and row["state"] == state.value:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"run {run_id} never got to {state}")


async def test_plain_run_is_reconciled_and_uses_deterministic_ids(
    store, client, profile, tmp_path, server, meta
):
    rep = await go(load_job(job_yaml()), store, client, profile, tmp_path, meta=meta)
    assert rep.status == "ok", rep.errors
    assert_exactly_once(server)
    d = rep.destinations[0]
    assert d.reconciled is True and rep.reconciled is True
    assert d.reconciliation["written"] == N and d.reconciliation["input"] == N
    # Ids are derived from the run and row, so the same run would make the same ids.
    from d365tool.write.engine import deterministic_id

    assert deterministic_id(f"{rep.run_id}:dest:load", 1) in server.contacts
    kinds = [e.kind for _, e in read_events(store, rep.run_id)]
    assert kinds[0] == "run_started" and kinds[-1] == "run_finished"
    assert "node_progress" in kinds and "checkpoint" not in kinds
    assert store.control_get(rep.run_id)["state"] == "succeeded"


async def test_pause_and_resume_mid_source(store, client, profile, tmp_path, server, meta):
    ctl = StoreRunControl.start(store, "job", "contoso-contacts")
    other = StoreRunControl.attach(Store(store.path), ctl.run_id)
    server.before_read = lambda page: other.command("pause") if page == 2 else None
    task = asyncio.create_task(
        go(load_job(job_yaml()), store, client, profile, tmp_path, meta=meta, control=ctl)
    )
    await wait_state(store, ctl.run_id, RunState.PAUSED)
    reads = list(server.reads)
    await asyncio.sleep(0.1)
    assert server.reads == reads == [1, 2], "no page is read while paused"
    assert store.get_run(ctl.run_id)["status"] == "paused"
    other.command("resume")
    rep = await asyncio.wait_for(task, 10)
    assert rep.status == "ok", rep.errors
    assert server.reads == [1, 2, 3, 4, 5]
    assert_exactly_once(server)
    kinds = [e.kind for _, e in other.events()]
    assert kinds.index("paused") < kinds.index("resumed") < kinds.index("run_finished")
    paused = next(e for _, e in other.events() if e.kind == "paused")
    assert paused.node == "source:accounts/page:3"


async def test_pause_and_resume_mid_destination(store, client, profile, tmp_path, server, meta):
    ctl = StoreRunControl.start(store, "job", "contoso-contacts")
    server.after_create = lambda n: ctl.command("pause") if n == 3 else None
    task = asyncio.create_task(
        go(load_job(job_yaml()), store, client, profile, tmp_path, meta=meta, control=ctl)
    )
    await wait_state(store, ctl.run_id, RunState.PAUSED)
    await asyncio.sleep(0.1)
    assert server.create_calls == 3
    ctl.command("resume")
    rep = await asyncio.wait_for(task, 10)
    assert rep.status == "ok", rep.errors
    assert server.create_calls == 12
    assert_exactly_once(server)


async def test_stop_then_resume_writes_each_row_once(
    store, client, profile, tmp_path, server, meta
):
    job = load_job(job_yaml())
    ctl = StoreRunControl.start(store, "job", "contoso-contacts")
    server.after_create = lambda n: ctl.command("stop") if n == 4 else None
    rep = await go(job, store, client, profile, tmp_path, meta=meta, control=ctl)
    assert rep.status == "stopped" and not rep.errors
    assert store.get_run(rep.run_id)["status"] == "stopped"
    assert store.control_get(rep.run_id)["state"] == "stopped"
    assert len(server.contacts) == 40 and server.create_calls == 4
    reads = len(server.reads)

    server.after_create = None
    again = await go(job, store, client, profile, tmp_path, meta=meta, resume_from=rep.run_id)
    assert again.status == "ok", again.errors
    assert again.run_id == rep.run_id and again.resumed
    assert again.skipped_nodes == ["source:accounts", "step:people"]
    assert len(server.reads) == reads, "the source is not read again"
    assert server.create_calls == 12 and server.duplicate_replies == 0
    assert_exactly_once(server)
    assert again.destinations[0].reconciled is True
    assert len(table(again, "load")) == N
    kinds = [e.kind for _, e in read_events(store, rep.run_id)]
    assert "stopped" in kinds and "run_resumed" in kinds and "node_skipped" in kinds


async def test_crash_mid_batch_then_resume_has_no_duplicates(
    store, client, profile, tmp_path, server, meta
):
    """The process dies after the service stored a batch but before the reply arrived:
    nothing recorded that batch, so the resumed run sends it again; the deterministic ids
    make the service answer "duplicate key", and the engine finds them already created."""
    job = load_job(job_yaml())

    def die(n: int) -> None:
        if n == 5:
            raise Crash("power cut")

    server.after_create = die
    with pytest.raises(Crash):
        await go(job, store, client, profile, tmp_path, meta=meta)
    run_id = store.list_runs_of_kind("job")[0]["id"]
    assert store.get_run(run_id)["status"] == "interrupted"
    assert store.control_get(run_id)["state"] == "interrupted"
    assert len(server.contacts) == 50

    server.after_create = None
    rep = await go(job, store, client, profile, tmp_path, meta=meta, resume_from=run_id)
    assert rep.status == "ok", rep.errors
    assert server.duplicate_replies == 1 and server.lookups >= 1
    assert_exactly_once(server)
    d = rep.destinations[0]
    assert d.written == N and d.reconciled is True
    with open(os.path.join(d.log_dir, "operations.csv"), encoding="utf-8") as fh:
        assert fh.read().count("already created by an earlier attempt") == 10


async def test_timeout_after_commit_is_not_a_duplicate(
    store, client, profile, tmp_path, server, meta
):
    """The service stores a batch but the reply times out; the client retries the same
    request, which now fails with duplicate key and is resolved by reading the ids."""
    lost = {"done": False}

    def timeout(n: int) -> None:
        if n == 2 and not lost["done"]:
            lost["done"] = True
            raise httpx.ReadTimeout("reply lost")

    server.after_create = timeout
    rep = await go(load_job(job_yaml()), store, client, profile, tmp_path, meta=meta)
    assert rep.status == "ok", rep.errors
    assert server.duplicate_replies == 1
    assert_exactly_once(server)


async def test_without_deterministic_ids_a_retry_duplicates(
    store, client, profile, tmp_path, server, meta
):
    """The control case: switching the ids off shows what they protect against."""
    lost = {"done": False}

    def timeout(n: int) -> None:
        if n == 2 and not lost["done"]:
            lost["done"] = True
            raise httpx.ReadTimeout("reply lost")

    server.after_create = timeout
    yaml = job_yaml().replace(
        "    concurrency: 1\n", "    concurrency: 1\n    deterministic_ids: false\n"
    )
    rep = await go(load_job(yaml), store, client, profile, tmp_path, meta=meta)
    assert rep.status == "ok"
    assert len(server.contacts) == N + 10


async def test_resume_refuses_a_changed_job_unless_forced(
    store, client, profile, tmp_path, server, meta
):
    job = load_job(job_yaml())
    ctl = StoreRunControl.start(store, "job", "contoso-contacts")
    server.after_create = lambda n: ctl.command("stop") if n == 2 else None
    rep = await go(job, store, client, profile, tmp_path, meta=meta, control=ctl)
    assert rep.status == "stopped"
    server.after_create = None
    changed = load_job(job_yaml().replace("'@contoso.com'", "'@contoso.org'"))
    with pytest.raises(JobRefused, match="step:people"):
        await go(changed, store, client, profile, tmp_path, meta=meta, resume_from=rep.run_id)
    assert store.get_run(rep.run_id)["status"] == "stopped"
    again = await go(
        changed, store, client, profile, tmp_path, meta=meta, resume_from=rep.run_id, force=True
    )
    assert again.status == "ok", again.errors
    assert again.skipped_nodes == ["source:accounts"]
    # The step and the destination were redone; rows already created keep their ids.
    assert_exactly_once(server)


async def test_resume_refuses_finished_and_running_runs(
    store, client, profile, tmp_path, server, meta
):
    job = load_job(job_yaml())
    rep = await go(job, store, client, profile, tmp_path, meta=meta)
    with pytest.raises(JobRefused, match="already finished"):
        await go(job, store, client, profile, tmp_path, meta=meta, resume_from=rep.run_id)
    live = StoreRunControl.start(store, "job", "contoso-contacts")
    try:
        with pytest.raises(JobRefused, match="still running"):
            await go(job, store, client, profile, tmp_path, meta=meta, resume_from=live.run_id)
    finally:
        live.close()


def test_stale_heartbeat_of_a_dead_process_is_interrupted(tmp_path):
    with Store(tmp_path / "s.sqlite") as store:
        run_id = store.start_run("job", "contoso")
        store.control_init(run_id, kind="job", state="running", pid=2**22 + 12345, host="h")
        store.control_update(run_id, heartbeat=time.time() - 3600)
        fresh = store.start_run("job", "contoso")
        store.control_init(fresh, kind="job", state="running", pid=2**22 + 12346, host="h")
        assert mark_interrupted(store) == [run_id]
        assert store.control_get(run_id)["state"] == "interrupted"
        assert store.get_run(run_id)["status"] == "interrupted"
        assert store.control_get(fresh)["state"] == "running"


def test_events_and_commands_cross_process(tmp_path):
    path = tmp_path / "s.sqlite"
    with Store(path) as a, Store(path) as b:
        engine = StoreRunControl.start(a, "job", "contoso", heartbeat=False)
        ui = StoreRunControl.attach(b, engine.run_id)
        from d365tool.jobs.execution import RunEvent

        engine.emit(RunEvent(run_id=engine.run_id, kind="node_started", node="source:x"))
        engine.emit(RunEvent(run_id=engine.run_id, kind="node_progress", node="source:x", rows=5))
        engine.flush()
        got = ui.events()
        assert [e.kind for _, e in got] == ["node_started", "node_progress"]
        assert ui.events(since=got[0][0])[0][1].rows == 5
        ui.set_breakpoints(["step:y"])
        assert engine.breakpoints == {"step:y"}
        ui.command("pause")
        assert ui.state == RunState.PAUSING
        engine.checkpoint("source:x", {"page": 3})
        assert ui.get_checkpoint("source:x") == {"page": 3}
        engine.finish(RunState.SUCCEEDED)
        assert ui.state == RunState.SUCCEEDED


async def test_breakpoint_holds_and_step_continues(tmp_path):
    with Store(tmp_path / "s.sqlite") as store:
        rc = StoreRunControl.start(store, "job", "contoso", breakpoints=["step:b"])
        waiter = asyncio.create_task(rc.gate("step:b"))
        await wait_state(store, rc.run_id, RunState.PAUSED)
        assert not waiter.done()
        rc.command("step")
        await asyncio.wait_for(waiter, 2)
        await rc.gate("step:c")
        assert rc.state == RunState.RUNNING
        rc.command("stop")
        from d365tool.jobs.execution import RunStopped

        with pytest.raises(RunStopped):
            await rc.gate("dest:d")
        assert rc.state == RunState.STOPPED
        rc.close()
        kinds = [e.kind for _, e in rc.events()]
        assert kinds == ["breakpoint_hit", "stopping", "stopped"]


async def test_stop_and_resume_across_chunks(store, client, profile, tmp_path, server, meta):
    """Chunks of 25 rows (3 batches each): stop in the third chunk, then resume; done chunks
    are not sent again and the stopped one continues with its next batch."""
    job = load_job(job_yaml())
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", chunk_rows=25)
    ctl = StoreRunControl.start(store, "job", "contoso-contacts")
    server.after_create = lambda n: ctl.command("stop") if n == 7 else None
    kw = {"profile_name": "dev", "profile": profile, "store": store, "client": client}
    rep = await run_job(job, options=opts, metadata=meta, control=ctl, **kw)
    assert rep.status == "stopped"
    assert len(server.contacts) == 60 and server.create_calls == 7
    server.after_create = None
    again = await run_job(job, options=opts, metadata=meta, resume_from=rep.run_id, **kw)
    assert again.status == "ok", again.errors
    assert server.create_calls == 14 and server.duplicate_replies == 0
    assert_exactly_once(server)
    d = again.destinations[0]
    assert d.chunks == 5 and len(d.write_run_ids) == 5 and d.reconciled is True
    assert len(table(again, "load")) == N


async def test_progress_events_carry_totals(store, client, profile, tmp_path, server, meta):
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", count_rows=True)
    rep = await run_job(
        load_job(job_yaml()),
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=opts,
        metadata=meta,
    )
    assert rep.status == "ok", rep.errors
    assert rep.sources["accounts"]["estimated_rows"] == N
    prog = [e for _, e in read_events(store, rep.run_id) if e.kind == "node_progress"]
    src = [e for e in prog if e.node == "source:accounts"]
    # Pages are throttled to a few events a second: the first and the last always show.
    rows = [e.rows for e in src]
    assert rows[0] == 25 and rows[-1] == 120 and rows == sorted(rows)
    assert {e.total for e in src} == {N} and {e.data.get("phase") for e in src} == {"read"}
    dest = [e for e in prog if e.node == "dest:load"]
    assert dest[-1].rows == N and dest[-1].total == N


async def test_sql_top_above_the_page_cap_stops_at_top(store, client, profile, tmp_path, meta):
    fake = FakeServer(6000, page=5000)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        fake.install(router)
        job = load_job(
            """
job: top-cap
sources:
  accounts:
    type: dataverse
    sql: SELECT TOP 5500 accountid, name FROM account
destinations:
- type: csv
  from: accounts
  path: ./out.csv
"""
        )
        rep = await go(job, store, client, profile, tmp_path, meta=meta)
    assert rep.status == "ok", rep.errors
    assert table(rep, "accounts") and len(table(rep, "accounts")) == 5500
