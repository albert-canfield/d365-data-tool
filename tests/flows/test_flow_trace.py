"""A flow run keeps the same incident trace as a job run (events.jsonl, progress.json, an
incremental report.json), stops on SIGTERM, and is marked interrupted when it dies."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from pathlib import Path

import pytest
from flowfixtures import FakeJobs, FakeServices, flow_of

from d365tool.asyncutil import stoppable
from d365tool.jobs import control as control_mod
from d365tool.jobs import journal
from d365tool.jobs.control import mark_interrupted
from d365tool.jobs.execution import LocalRunControl, RunEvent
from d365tool.jobs.flow_runner import (
    FlowOptions,
    FlowRun,
    FlowRunner,
    JobRequest,
    JobResult,
    execute_flow,
    run_flow,
)
from d365tool.store import open_store

FLOW = """
flow: contoso-nightly
vars: {n: 0}
tasks:
  - {name: one, type: set, var: n, value: 1}
  - {name: load, type: job, job: load.yaml}
  - {name: three, type: set, var: n, value: 3}
"""

FAILING = """
flow: contoso-failing
tasks:
  - {name: one, type: set, var: n, value: 1}
  - name: flaky
    type: fail
    message: contoso is down
    retry: {attempts: 2, delay: 0}
    continue_on_error: true
  - {name: after, type: set, var: n, value: 2}
vars: {n: 0}
"""


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(control_mod, "POLL_S", 0.0)
    monkeypatch.setattr(control_mod, "PAUSED_POLL_S", 0.01)
    (tmp_path / "load.yaml").write_text("job: contoso-load\n", encoding="utf-8")


class Crash(BaseException):
    """Stands for the process dying: not an Exception, so nothing handles it."""


def lines(folder: Path) -> list[dict]:
    text = (folder / journal.EVENTS).read_text(encoding="utf-8")
    return [json.loads(x) for x in text.splitlines() if x.strip()]


def read(folder: Path, name: str) -> dict:
    return json.loads((folder / name).read_text(encoding="utf-8"))


def launcher(on_call=None, run_id: int = 77):
    """A job launcher that announces a job run like the real one, then calls `on_call`."""

    async def launch(req: JobRequest) -> JobResult:
        req.control.emit(RunEvent(run_id=run_id, kind="run_started"))
        if on_call is not None:
            await on_call(req)
        return JobResult(status="ok", run_id=run_id, rows_written=3)

    return launch


def flow_run(path: Path, text: str, *, resume=None, jobs=None, **kw) -> FlowRun:
    base = path.parent
    return FlowRun(
        path=path,
        options=FlowOptions(base_dir=base, log_root=base / "logs"),
        profile_name="dev",
        resume=resume,
        launcher=jobs or launcher(),
        services=FakeServices(base),
        **kw,
    )


def test_a_flow_run_keeps_a_journal_and_progress(tmp_path):
    ctl = LocalRunControl("t1")
    rep = asyncio.run(
        run_flow(
            flow_of(FAILING),
            control=ctl,
            options=FlowOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
            services=FakeServices(tmp_path),
            launcher=FakeJobs(),
        )
    )
    folder = Path(rep.log_dir)
    rows = lines(folder)
    kinds = [(r["kind"], r["node"]) for r in rows]
    assert ("node_started", "task:one") in kinds and ("node_finished", "task:one") in kinds
    assert ("node_failed", "task:flaky") in kinds and kinds[-1][0] == "run_finished"
    assert all({"ts", "run_id", "seq", "kind", "node"} <= set(r) for r in rows)
    retry = next(r for r in rows if r["kind"] == "warning")
    assert retry["node"] == "task:flaky" and retry["data"] == {"retry": 2, "attempts": 2}
    errs = [r for r in rows if r["kind"] == "error"]
    assert len(errs) == 2 and errs[0]["error"] == "TaskFailed"
    assert "contoso is down" in errs[0]["message"] and "Traceback" in errs[0]["traceback"]
    prog = read(folder, journal.PROGRESS)
    assert prog["kind"] == "flow" and prog["status"] == "succeeded"
    assert prog["tasks"]["total"] == 3 and prog["tasks"]["failed"] == 1
    assert prog["tasks"]["done"] == 1 and prog["tasks"]["skipped"] == 1
    assert prog["tasks"]["pending"] == 0
    assert prog["last_error"]["message"].startswith("contoso is down")
    assert read(folder, "report.json")["status"] == "succeeded"


def test_report_json_is_written_while_the_flow_goes(tmp_path):
    seen: dict = {}

    async def peek(req: JobRequest) -> None:
        folder = Path(next((tmp_path / "logs" / "flows").glob("*/*")))
        seen["report"] = read(folder, "report.json")
        seen["progress"] = read(folder, journal.PROGRESS)
        seen["kinds"] = [r["kind"] for r in lines(folder)]

    rep = asyncio.run(
        run_flow(
            flow_of(FLOW),
            control=LocalRunControl("t2"),
            options=FlowOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
            services=FakeServices(tmp_path),
            launcher=launcher(peek),
        )
    )
    mid = seen["report"]
    assert mid["status"] == "running" and mid["tasks"]["one"]["status"] == "succeeded"
    assert mid["tasks"]["load"]["status"] == "running" and mid["tasks"]["load"]["job_runs"] == [77]
    assert seen["progress"]["tasks"]["running"] == ["load"]
    assert seen["progress"]["tasks"]["done"] == 1 and seen["progress"]["tasks"]["pending"] == 1
    assert "job_run" in seen["kinds"]
    job_run = next(r for r in lines(Path(rep.log_dir)) if r["kind"] == "job_run")
    assert job_run["job_run_id"] == 77 and job_run["node"] == "task:load"
    assert rep.tasks["load"].job_runs == [77]


def test_a_killed_flow_is_marked_interrupted_and_resumes(tmp_path):
    flow_file = tmp_path / "nightly.flow.yaml"
    flow_file.write_text(FLOW, encoding="utf-8")
    kept: dict[str, bytes] = {}

    async def die(req: JobRequest) -> None:
        folder = next((tmp_path / "logs" / "flows").glob("*/*"))
        for f in ("report.json", journal.PROGRESS, journal.EVENTS):
            kept[f] = (folder / f).read_bytes()
        raise Crash("power cut")

    with pytest.raises(Crash):
        asyncio.run(execute_flow(flow_of(FLOW), flow_run(flow_file, FLOW, jobs=launcher(die))))
    with open_store("dev") as store:
        run_id = store.list_runs_of_kind("flow")[0]["id"]
        folder = next((tmp_path / "logs" / "flows").glob("*/*"))
        # What a killed process leaves: the files as they were, the run still "running".
        for f, data in kept.items():
            (folder / f).write_bytes(data)
        store.control_update(run_id, state="running")
        store.set_run_status(run_id, "running")
        assert read(folder, journal.PROGRESS)["status"] == "running"
        assert read(folder, "report.json")["tasks"]["one"]["status"] == "succeeded"

        assert mark_interrupted(store) == [run_id]
        assert store.get_run(run_id)["status"] == "interrupted"
    assert read(folder, journal.PROGRESS)["status"] == "interrupted"
    assert read(folder, "report.json")["status"] == "interrupted"
    assert lines(folder)[-1]["kind"] == "interrupted"

    rep = asyncio.run(
        execute_flow(flow_of(FLOW), flow_run(flow_file, FLOW, resume=run_id, jobs=launcher()))
    )
    assert rep.status == "succeeded" and rep.resumed
    assert rep.tasks["one"].status == "done earlier"
    rows = lines(folder)
    assert "run_resumed" in [r["kind"] for r in rows]
    skipped = [r for r in rows if r["kind"] == "node_skipped"]
    assert [(r["node"], r["message"]) for r in skipped] == [("task:one", "done earlier")]
    assert read(folder, journal.PROGRESS)["tasks"]["done"] == 3


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_stops_a_flow_at_the_next_task_and_it_resumes(tmp_path):
    flow_file = tmp_path / "nightly.flow.yaml"
    flow_file.write_text(FLOW, encoding="utf-8")
    runners: list[FlowRunner] = []

    async def term(req: JobRequest) -> None:
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0.05)

    async def go():
        return await stoppable(
            lambda: execute_flow(
                flow_of(FLOW),
                flow_run(flow_file, FLOW, jobs=launcher(term), on_runner=runners.append),
            ),
            lambda why: runners[0].request_stop(why),
            lambda: runners[0].report,
        )

    rep = asyncio.run(go())
    assert rep.status == "stopped", rep.errors
    assert "three" not in rep.tasks and rep.tasks["load"].status == "stopped"
    folder = Path(rep.log_dir)
    kinds = [r["kind"] for r in lines(folder)]
    assert "stop_requested" in kinds and kinds[-1] == "run_finished"
    log = (folder / "flow.log").read_text(encoding="utf-8")
    assert "stop requested (SIGTERM)" in log and log.rstrip().endswith("finished: stopped")
    assert read(folder, journal.PROGRESS)["status"] == "stopped"
    with open_store("dev") as store:
        assert store.get_run(int(rep.run_id))["status"] == "stopped"

    again = asyncio.run(
        execute_flow(
            flow_of(FLOW), flow_run(flow_file, FLOW, resume=int(rep.run_id), jobs=launcher())
        )
    )
    assert again.status == "succeeded" and again.tasks["one"].status == "done earlier"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_a_second_sigterm_cancels_a_flow_which_ends_interrupted(tmp_path):
    flow_file = tmp_path / "nightly.flow.yaml"
    flow_file.write_text(FLOW, encoding="utf-8")
    runners: list[FlowRunner] = []

    async def hang(req: JobRequest) -> None:
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0.05)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(30)

    async def go():
        return await stoppable(
            lambda: execute_flow(
                flow_of(FLOW),
                flow_run(flow_file, FLOW, jobs=launcher(hang), on_runner=runners.append),
            ),
            lambda why: runners[0].request_stop(why),
            lambda: runners[0].report,
        )

    rep = asyncio.run(asyncio.wait_for(go(), 10))
    assert rep.status == "interrupted"
    folder = Path(rep.log_dir)
    assert read(folder, "report.json")["status"] == "interrupted"
    assert read(folder, journal.PROGRESS)["status"] == "interrupted"
    assert lines(folder)[-1]["kind"] == "interrupted"
    assert runners[0].journal is None and runners[0]._log_fh is None
    with open_store("dev") as store:
        run_id = int(rep.run_id)
        assert store.get_run(run_id)["status"] == "interrupted"
        assert store.control_get(run_id)["state"] == "interrupted"

    again = asyncio.run(
        execute_flow(flow_of(FLOW), flow_run(flow_file, FLOW, resume=run_id, jobs=launcher()))
    )
    assert again.status == "succeeded" and again.tasks["one"].status == "done earlier"


def test_runs_show_trace_for_a_flow_run(tmp_path):
    from typer.testing import CliRunner

    from d365tool.cli import app

    flow_file = tmp_path / "failing.flow.yaml"
    flow_file.write_text(FAILING, encoding="utf-8")
    runner = CliRunner()
    r = runner.invoke(app, ["profile", "add", "dev", "--url", "https://org.crm.dynamics.com"])
    assert r.exit_code == 0, r.output
    rep = asyncio.run(execute_flow(flow_of(FAILING), flow_run(flow_file, FAILING)))
    r = runner.invoke(app, ["runs", str(rep.run_id), "--profile", "dev", "--trace", "--errors"])
    assert r.exit_code == 0, r.output
    out = r.output.replace("\n", " ")
    assert (
        "1 of 3 done, 1 failed, 1 skipped" in out
        and "task:flaky" in out
        and "contoso is down" in out
    )
