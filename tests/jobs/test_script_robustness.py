"""Script processes that misbehave: garbage on stdout, crashes, hangs, wrong JSON; and no
process left running after a failed or cancelled run, or once the engine itself is killed."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time

import pytest

from d365tool.jobs import script as script_mod
from d365tool.jobs.models import Step
from d365tool.jobs.script import ScriptError, in_thread, stream_process, worker_command
from d365tool.jobs.sqlfuncs import connect
from d365tool.jobs.steps import StepError, execute_step
from d365tool.oscompat import pid_alive


@pytest.fixture
def spawned(monkeypatch):
    """Every script process started, to check none is left running."""
    procs: list[subprocess.Popen] = []
    real = subprocess.Popen

    def popen(*a, **kw):
        p = real(*a, **kw)
        procs.append(p)
        return p

    monkeypatch.setattr(script_mod.subprocess, "Popen", popen)
    yield procs
    for p in procs:
        if p.poll() is None:
            p.kill()
            p.wait()


def children() -> set[int] | None:
    """This process's child processes (None where `pgrep` is missing)."""
    if not shutil.which("pgrep"):
        return None
    r = subprocess.run(["pgrep", "-P", str(os.getpid())], capture_output=True, text=True)
    return {int(x) for x in r.stdout.split()}


def db():
    con = connect()
    con.execute('CREATE TABLE people ("id", "name")')
    con.executemany("INSERT INTO people VALUES (?, ?)", [(1, "Ann"), (2, "Bob"), (3, "Cy")])
    return con


def step(code: str, **kw) -> Step:
    return Step.model_validate(
        {"name": "out", "script": {"inputs": ["people"], "code": textwrap.dedent(code), **kw}}
    )


def run(con, s, tmp_path, log=None):
    return execute_step(con, s, {}, base_dir=tmp_path, log=log)


def test_output_written_to_the_stdout_descriptor_does_not_break_the_protocol(tmp_path, spawned):
    con, logs = db(), []
    s = step(
        """
        import os, subprocess, sys
        os.write(1, b'5\\n[1, 2]\\n{"r": "x"}\\nnot json\\n')
        subprocess.run([sys.executable, "-c", "print(42)"])

        def process(row, ctx):
            return row
        """
    )
    run(con, s, tmp_path, log=logs.append)
    assert con.execute('SELECT * FROM "out" ORDER BY rowid').fetchall() == [
        (1, "Ann"),
        (2, "Bob"),
        (3, "Cy"),
    ]
    assert any("not json" in m for m in logs) and any("42" in m for m in logs)
    assert all(p.poll() is not None for p in spawned)


def test_garbage_and_wrong_json_from_a_process_are_logged_not_fatal(tmp_path):
    con = connect()
    con.execute('CREATE TABLE out ("a", "b")')
    code = textwrap.dedent(
        """
        import json, sys
        sys.stdin.readline()
        for line in ['5', '[1]', '"text"', 'null', json.dumps({"r": {"a": 1}}),
                     json.dumps({"r": [1, {"x": [1, 2]}]}), json.dumps({"skip": "?"}),
                     json.dumps({"done": "many"}), json.dumps({"r": [2, "two"]}),
                     json.dumps({"done": 2})]:
            print(line, flush=True)
        """
    )
    logs: list[str] = []
    out = stream_process(
        [sys.executable, "-c", code],
        {},
        con=con,
        input_table=None,
        targets={None: ("out", ["a", "b"])},
        timeout=30,
        cwd=tmp_path,
        label="step out",
        log=logs.append,
    )
    assert out.rows == {"out": 2}
    assert con.execute("SELECT * FROM out").fetchall() == [(1, '{"x": [1, 2]}'), (2, "two")]
    assert any("malformed output line" in m for m in logs)
    assert any(m.endswith(": 5") for m in logs)


def test_a_crashing_script_fails_clearly_and_leaves_no_process(tmp_path, spawned):
    before = children()
    s = step(
        """
        import os
        def process(row, ctx):
            if row["id"] == 2:
                os._exit(7)
            return row
        """
    )
    with pytest.raises((ScriptError, StepError), match="ended unexpectedly \\(exit code 7\\)"):
        run(db(), s, tmp_path)
    assert spawned and all(p.poll() is not None for p in spawned)
    if before is not None:
        assert children() <= before


def test_an_error_names_the_row_and_the_script_line(tmp_path):
    s = step(
        """
        def process(row, ctx):
            if row["id"] == 2:
                raise ValueError("no such region")
            return row
        """
    )
    with pytest.raises((ScriptError, StepError)) as e:
        run(db(), s, tmp_path)
    text = str(e.value)
    assert "row 2" in text and "ValueError: no such region" in text
    assert "line 4, in process" in text


def test_a_hanging_script_is_stopped_at_its_timeout(tmp_path, spawned):
    s = step(
        """
        import time
        def process(row, ctx):
            time.sleep(60)
        """,
        timeout=1,
    )
    t0 = time.monotonic()
    with pytest.raises((ScriptError, StepError), match="timeout"):
        run(db(), s, tmp_path)
    assert time.monotonic() - t0 < 15
    assert all(p.poll() is not None for p in spawned)


async def test_a_cancelled_script_task_ends_its_process(tmp_path, spawned):
    """A flow script task runs in a thread; cancelling the run (Ctrl+C, a stop) ends the
    script process before the cancellation goes on."""
    con_holder = {}

    def go(should_stop):
        con = db()
        con_holder["con"] = con
        s = step(
            """
            import time
            def process(row, ctx):
                time.sleep(60)
            """
        )
        return execute_step(con, s, {}, base_dir=tmp_path, stop=should_stop)

    task = asyncio.create_task(in_thread(go))
    for _ in range(200):
        if spawned:
            break
        await asyncio.sleep(0.05)
    assert spawned, "the script process started"
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(p.poll() is not None for p in spawned), "no script process left running"


def test_a_worker_ends_when_the_engine_is_killed(tmp_path):
    """The engine process dies without ending its script worker (kill -9, a crash): the
    worker notices within a few seconds and exits rather than running on."""
    header = {
        "mode": "rows",
        "code": "import time\ndef process(row, ctx):\n    time.sleep(120)\n",
        "filename": "<script>",
        "columns": ["id"],
        "out_columns": ["id"],
    }
    engine = textwrap.dedent(
        f"""
        import json, subprocess, sys, time
        w = subprocess.Popen({worker_command()!r}, stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        w.stdin.write((json.dumps({header!r}) + "\\n[1]\\n").encode())
        w.stdin.flush()
        print(w.pid, flush=True)
        time.sleep(120)
        """
    )
    parent = subprocess.Popen([sys.executable, "-c", engine], stdout=subprocess.PIPE, text=True)
    try:
        assert parent.stdout is not None
        worker = int(parent.stdout.readline())
        time.sleep(0.5)
        assert pid_alive(worker)
        parent.kill()
        parent.wait()
        end = time.monotonic() + 10
        while pid_alive(worker) and time.monotonic() < end:
            time.sleep(0.1)
            if os.name != "nt":
                try:
                    os.waitpid(worker, os.WNOHANG)
                except ChildProcessError:
                    pass
        assert not pid_alive(worker), "the worker outlived the engine"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()
        if parent.stdout:
            parent.stdout.close()


async def test_a_failed_job_run_leaves_no_script_process(store, client, profile, tmp_path, spawned):
    from d365tool.jobs import load_job
    from d365tool.jobs.runner import RunOptions, run_job

    (tmp_path / "a.csv").write_text("id\n1\n2\n", encoding="utf-8")
    job = load_job(
        textwrap.dedent(
            """
            job: s
            sources:
              a: {type: csv, path: a.csv}
            steps:
            - name: b
              script:
                inputs: [a]
                code: |
                  def process(row, ctx):
                      raise RuntimeError("boom")
            destinations:
            - {type: csv, from: b, path: out.csv}
            """
        )
    )
    before = children()
    rep = await run_job(
        job,
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
    )
    assert rep.status == "failed" and "RuntimeError: boom" in rep.errors[0]
    assert spawned and all(p.poll() is not None for p in spawned)
    if before is not None:
        assert children() <= before
    assert not (tmp_path / "out.csv").exists()
    assert (
        json.loads(
            (tmp_path / "logs" / "s" / str(rep.run_id) / "report.json").read_text(encoding="utf-8")
        )["status"]
        == "failed"
    )
