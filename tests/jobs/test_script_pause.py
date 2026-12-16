"""Pause and stop reach a running script step: rows stop at the next batch boundary, the
worker is ended, and a rows-mode Python script continues from the last completed batch."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from d365tool.jobs import load_job
from d365tool.jobs.control import StoreRunControl, read_events
from d365tool.jobs.execution import RunState
from d365tool.jobs.models import Step
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.jobs.script import BATCH, ScriptControl, ScriptPaused, ScriptStopped
from d365tool.jobs.sqlfuncs import connect
from d365tool.jobs.steps import execute_step
from d365tool.store import Store

N = 2600
CODE = """
def setup(ctx):
    ctx.state = []

def create_rows(ctx):
    return {"id": -1, "n": 0}

def process(row, ctx):
    return [{"id": row["id"], "n": ctx.row_number}, {"id": row["id"] * 1000, "n": 0}]

def finish(ctx):
    ctx.write_file("finished.txt", "yes")
"""


def db(n: int = N) -> sqlite3.Connection:
    con = connect()
    con.execute('CREATE TABLE people ("id")')
    con.executemany("INSERT INTO people VALUES (?)", [(i,) for i in range(1, n + 1)])
    return con


def step(**kw) -> Step:
    body = {"inputs": ["people"], "columns": ["id", "n"], "code": CODE, **kw}
    return Step.model_validate({"name": "out", "script": body})


def expected(n: int = N) -> list[tuple[int, int]]:
    rows = [(-1, 0)]
    for i in range(1, n + 1):
        rows += [(i, i), (i * 1000, 0)]
    return rows


def out_rows(con) -> list[tuple]:
    return con.execute('SELECT * FROM "out" ORDER BY rowid').fetchall()


def after(calls: int):
    """A pause/stop flag that turns true at the `calls`-th batch boundary."""
    seen = {"n": 0}

    def flag() -> bool:
        seen["n"] += 1
        return seen["n"] >= calls

    return flag


def test_pause_keeps_completed_batches_and_resume_continues(tmp_path):
    con = db()
    saved: list[dict] = []
    control = ScriptControl(pause=after(2), checkpoint=saved.append)
    with pytest.raises(ScriptPaused) as info:
        execute_step(con, step(), {}, base_dir=tmp_path, script_control=control)
    pos = info.value.position
    assert pos == {"input": 2 * BATCH, "tables": {"out": 1 + 2 * 2 * BATCH}}
    assert saved == [pos]
    assert out_rows(con) == expected()[: 1 + 2 * 2 * BATCH], "the output of done rows"
    assert not (tmp_path / "finished.txt").exists(), "the worker was ended, not finished"

    counts = execute_step(
        con, step(), {}, base_dir=tmp_path, script_control=ScriptControl(resume=pos)
    )
    assert counts == {"out": 1 + 2 * N}
    assert out_rows(con) == expected(), "each row once, row numbers carry on, no new create_rows"
    assert (tmp_path / "finished.txt").exists()


def test_stop_ends_the_worker_at_a_batch_boundary(tmp_path):
    con = db()
    started = time.monotonic()
    with pytest.raises(ScriptStopped) as info:
        execute_step(
            con,
            step(timeout=60),
            {},
            base_dir=tmp_path,
            script_control=ScriptControl(stop=after(1)),
        )
    assert not isinstance(info.value, ScriptPaused)
    assert info.value.position == {"input": BATCH, "tables": {"out": 1 + 2 * BATCH}}
    assert time.monotonic() - started < 30
    assert not (tmp_path / "finished.txt").exists()


def test_table_mode_pause_starts_over(tmp_path):
    con = db()
    code = "def process(rows, ctx):\n    return [{'id': r['id'], 'n': 1} for r in rows]\n"
    with pytest.raises(ScriptPaused) as info:
        execute_step(
            con,
            step(mode="table", code=code),
            {},
            base_dir=tmp_path,
            script_control=ScriptControl(pause=after(1)),
        )
    assert info.value.position is None


def test_a_stale_position_is_ignored(tmp_path):
    con = db(10)
    pos = {"input": 5, "tables": {"out": 999}}
    counts = execute_step(
        con, step(), {}, base_dir=tmp_path, script_control=ScriptControl(resume=pos)
    )
    assert counts == {"out": 21} and out_rows(con) == expected(10)


JOB = """
job: script-pause
sources:
  people: {type: csv, path: people.csv}
steps:
- name: out
  script:
    inputs: [people]
    columns: [id, n]
    code: |
      import time
      FIRST = []
      def process(row, ctx):
          if not FIRST:
              FIRST.append(ctx.row_number)
              ctx.write_file("first.txt", str(ctx.row_number) + "\\n", append=True)
          if ctx.row_number == 1200:
              ctx.write_file("signal.txt", "x")
          if 1200 < ctx.row_number <= 2100:
              time.sleep(0.002)
          return {"id": row["id"], "n": ctx.row_number}
"""


def write_people(folder: Path, n: int = N) -> None:
    with (folder / "people.csv").open("w", encoding="utf-8") as fh:
        # Wide rows fill the pipe, so rows are sent about as fast as the script takes them.
        fh.write("id,pad\n" + "".join(f"{i},{'x' * 300}\n" for i in range(1, n + 1)))


def commander(store_path: Path, run_id: int, folder: Path, cmd: str) -> threading.Thread:
    """Sends `cmd` from another connection once the script signals it got to row 1200."""

    def go() -> None:
        end = time.monotonic() + 30
        while time.monotonic() < end and not (folder / "signal.txt").exists():
            time.sleep(0.01)
        other = StoreRunControl.attach(Store(store_path), run_id)
        other.command(cmd)

    th = threading.Thread(target=go, daemon=True)
    th.start()
    return th


def staged(rep) -> list[tuple]:
    con = sqlite3.connect(rep.database)
    try:
        return con.execute('SELECT id, n FROM "out" ORDER BY rowid').fetchall()
    finally:
        con.close()


def run(store, client, profile, tmp_path, **kw):
    return run_job(
        load_job(JOB),
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
        **kw,
    )


async def wait_state(store: Store, run_id: int, state: RunState, timeout: float = 30) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        row = store.control_get(run_id)
        if row and row["state"] == state.value:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"run {run_id} never got to {state}")


async def test_job_pause_mid_script_then_resume(store, client, profile, tmp_path):
    write_people(tmp_path)
    ctl = StoreRunControl.start(store, "job", "script-pause")
    th = commander(Path(store.path), ctl.run_id, tmp_path, "pause")
    task = asyncio.create_task(run(store, client, profile, tmp_path, control=ctl))
    await wait_state(store, ctl.run_id, RunState.PAUSED)
    th.join(5)
    paused = next(e for _, e in read_events(store, ctl.run_id) if e.kind == "paused")
    assert paused.node.startswith("step:out/row:")
    done = int(paused.node.rsplit(":", 1)[1])
    assert done % BATCH == 0 and 1200 <= done < N
    StoreRunControl.attach(Store(store.path), ctl.run_id).command("resume")
    rep = await asyncio.wait_for(task, 60)
    assert rep.status == "ok", rep.errors
    assert rep.steps["out"] == N
    assert staged(rep) == [(str(i), i) for i in range(1, N + 1)]
    firsts = (tmp_path / "first.txt").read_text(encoding="utf-8").split()
    assert firsts == ["1", str(done + 1)], "the second worker started after the done rows"


async def test_job_stop_mid_script_then_resume_continues(store, client, profile, tmp_path):
    write_people(tmp_path)
    ctl = StoreRunControl.start(store, "job", "script-pause")
    th = commander(Path(store.path), ctl.run_id, tmp_path, "stop")
    rep = await run(store, client, profile, tmp_path, control=ctl)
    th.join(5)
    assert rep.status == "stopped"
    first = (tmp_path / "first.txt").read_text(encoding="utf-8").split()
    assert first == ["1"]

    again = await run(store, client, profile, tmp_path, resume_from=rep.run_id)
    assert again.status == "ok", again.errors
    assert staged(again) == [(str(i), i) for i in range(1, N + 1)]
    firsts = (tmp_path / "first.txt").read_text(encoding="utf-8").split()
    assert len(firsts) == 2 and int(firsts[1]) > 1200 and (int(firsts[1]) - 1) % BATCH == 0


TABLE_JOB = """
job: script-table-pause
sources:
  people: {type: csv, path: people.csv}
steps:
- name: out
  script:
    inputs: [people]
    columns: [id, n]
    mode: table
    code: |
      import os, time
      def process(rows, ctx):
          ctx.write_file("runs.txt", "run\\n", append=True)
          if not os.path.exists(ctx.path("resumed.txt")):
              ctx.write_file("signal.txt", "x")
              time.sleep(120)
          return [{"id": r["id"], "n": 1} for r in rows]
"""


async def test_job_pause_in_table_mode_says_it_starts_over(store, client, profile, tmp_path):
    write_people(tmp_path, 50)
    ctl = StoreRunControl.start(store, "job", "script-table-pause")
    th = commander(Path(store.path), ctl.run_id, tmp_path, "pause")
    started = time.monotonic()
    task = asyncio.create_task(
        run_job(
            load_job(TABLE_JOB),
            profile_name="dev",
            profile=profile,
            store=store,
            client=client,
            options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
            control=ctl,
        )
    )
    await wait_state(store, ctl.run_id, RunState.PAUSED)
    assert time.monotonic() - started < 30, "the busy script was ended, not waited for"
    th.join(5)
    warnings = [e for _, e in read_events(store, ctl.run_id) if e.kind == "warning"]
    assert any("table-mode" in (e.message or "") and "first row" in e.message for e in warnings)
    (tmp_path / "resumed.txt").write_text("x", encoding="utf-8")
    StoreRunControl.attach(Store(store.path), ctl.run_id).command("resume")
    rep = await asyncio.wait_for(task, 60)
    assert rep.status == "ok", rep.errors
    assert rep.steps["out"] == 50
    assert (tmp_path / "runs.txt").read_text(encoding="utf-8").split() == ["run", "run"]
