"""Pause, stop, breakpoints and resume of flows (LocalRunControl and StoreRunControl)."""

from __future__ import annotations

import asyncio

from flowfixtures import FakeJobs, FakeServices, flow_of

from d365tool.jobs.execution import LocalRunControl, RunEvent, RunState
from d365tool.jobs.flow_runner import (
    FlowOptions,
    JobResult,
    PrefixedControl,
    run_flow,
)

LOOP = """
flow: loopy
vars: {n: 0}
tasks:
  - {name: before, type: set, var: n, value: 0}
  - name: each
    type: foreach
    over: {items: [a, b, c, d, e]}
    as: item
    tasks:
      - {name: count, type: set, var: n, expression: "@n + 1"}
  - {name: after, type: set, var: n, expression: "@n * 10"}
"""


async def _run(text, base, control, launcher=None):
    return await run_flow(
        flow_of(text),
        control=control,
        options=FlowOptions(base_dir=base, log_root=base / "logs"),
        services=FakeServices(base),
        launcher=launcher or FakeJobs(),
    )


async def _when(cond, timeout=5.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


def _copy(ctl: LocalRunControl) -> LocalRunControl:
    """A fresh control with the same checkpoints (what a restart reads from the store)."""
    new = LocalRunControl(ctl.run_id)
    new._checkpoints = dict(ctl._checkpoints)
    return new


def test_stop_mid_loop_then_resume_local(tmp_path):
    async def go():
        ctl = LocalRunControl("r1", breakpoints=["task:each[2]"])
        task = asyncio.create_task(_run(LOOP, tmp_path, ctl))
        await _when(lambda: ctl.state == RunState.PAUSED)
        hits = [e.node for e in ctl.events if e.kind == "breakpoint_hit"]
        assert hits == ["task:each[2]"]
        ctl.command("stop")
        rep = await task
        assert rep.status == "stopped"
        assert rep.tasks["each[0]/count"].status == "succeeded"
        assert "each[2]/count" not in rep.tasks
        assert ctl.get_checkpoint("task:each[1]")["vars"]["n"] == 2
        assert ctl.get_checkpoint("task:each") is None
        # A restart reads the checkpoints: done iterations are skipped, vars restored.
        ctl2 = _copy(ctl)
        rep2 = await _run(LOOP, tmp_path, ctl2)
        assert rep2.status == "succeeded" and rep2.resumed
        assert rep2.vars["n"] == 50
        skipped = [e.node for e in ctl2.events if e.kind == "node_skipped"]
        assert skipped[:3] == ["task:before", "task:each[0]", "task:each[1]"]
        ran = [e.node for e in ctl2.events if e.kind == "node_started"]
        assert ran[0] == "task:each" and "task:each[2]/count" in ran and "task:before" not in ran

    asyncio.run(go())


def test_pause_and_resume_and_step(tmp_path):
    async def go():
        ctl = LocalRunControl("r2", breakpoints=["task:each/count"])
        task = asyncio.create_task(_run(LOOP, tmp_path, ctl))
        await _when(lambda: ctl.state == RunState.PAUSED)
        # Breakpoints on a task inside a loop use the path without indexes: every iteration.
        ctl.command("resume")
        await _when(lambda: sum(e.kind == "breakpoint_hit" for e in ctl.events) == 2)
        ctl.set_breakpoints([])
        ctl.command("resume")
        rep = await task
        assert rep.status == "succeeded" and rep.vars["n"] == 50

        ctl = LocalRunControl("r3")
        ctl.command("pause")
        task = asyncio.create_task(_run(LOOP, tmp_path, ctl))
        await _when(lambda: ctl.state == RunState.PAUSED)
        assert [e.node for e in ctl.events if e.kind == "paused"] == ["task:before"]
        ctl.command("resume")
        assert (await task).status == "succeeded"

    asyncio.run(go())


def test_failed_tasks_run_again_on_resume(tmp_path):
    flag = tmp_path / "ok.flag"
    text = """
flow: retryable
tasks:
  - {name: a, type: set, var: n, value: 1}
  - {name: needs_flag, type: wait, until_file: ok.flag, poll: 0.01, timeout: 0.2}
  - {name: b, type: set, var: n, value: 2}
vars: {n: 0}
"""

    async def go():
        ctl = LocalRunControl("r4")
        rep = await _run(text, tmp_path, ctl)
        assert rep.status == "failed"
        flag.write_text("")
        ctl2 = _copy(ctl)
        rep2 = await _run(text, tmp_path, ctl2)
        assert rep2.status == "succeeded"
        assert rep2.tasks["a"].status == "done earlier"
        assert rep2.tasks["needs_flag"].status == "succeeded"

    asyncio.run(go())


def test_store_run_control_stop_and_resume(tmp_path):
    from d365tool.jobs.control import StoreRunControl
    from d365tool.store import Store

    store = Store(tmp_path / "store.sqlite")

    async def go():
        ctl = StoreRunControl.start(store, "flow", "loopy", breakpoints=["task:each[3]"])
        run_id = ctl.run_id
        task = asyncio.create_task(_run(LOOP, tmp_path, ctl))
        other = StoreRunControl.attach(Store(tmp_path / "store.sqlite"), run_id)
        await _when(lambda: other.state == RunState.PAUSED)
        other.command("stop")
        rep = await task
        ctl.close()
        assert rep.status == "stopped"
        assert StoreRunControl.attach(store, run_id).get_checkpoint("task:each[2]")
        ctl2 = StoreRunControl(store, run_id, kind="flow", breakpoints=[])
        rep2 = await _run(LOOP, tmp_path, ctl2)
        ctl2.finish(RunState.SUCCEEDED)
        assert rep2.status == "succeeded" and rep2.vars["n"] == 50
        kinds = [e.kind for _, e in ctl2.events(0)]
        assert "breakpoint_hit" in kinds and "run_resumed" in kinds

    asyncio.run(go())
    store.close()


def test_prefixed_control_for_jobs(tmp_path):
    parent = LocalRunControl("f1", breakpoints=["task:loop/load/step:clean"])
    child = PrefixedControl(parent, "task:loop[2]/load/")
    child.emit(RunEvent(run_id=77, kind="run_started"))
    child.emit(RunEvent(run_id=77, kind="node_finished", node="source:people", rows=3))
    child.checkpoint("source:people", {"done": True})
    assert parent.get_checkpoint("task:loop[2]/load/source:people") == {"done": True}
    ev = parent.events[-1]
    assert ev.node == "task:loop[2]/load/source:people" and ev.run_id == "f1"
    assert ev.data["job_run_id"] == 77
    assert parent.events[0].kind == "node_started" and parent.events[0].data["job_run_id"] == 77

    async def go():
        t = asyncio.create_task(child.gate("step:clean"))
        await _when(lambda: parent.state == RunState.PAUSED)
        parent.command("stop")
        try:
            await t
        except Exception as e:  # RunStopped
            return type(e).__name__
        return None

    assert asyncio.run(go()) == "RunStopped"


def test_job_task_resumes_its_job_run(tmp_path):
    (tmp_path / "contacts.yaml").write_text("job: contacts\n")
    text = "flow: j\ntasks: [{name: load, type: job, job: contacts.yaml}]"

    class Stopping(FakeJobs):
        async def __call__(self, req):
            self.calls.append(req)
            req.control.emit(RunEvent(run_id=555, kind="run_started"))
            return JobResult(status="stopped", run_id=555)

    async def go():
        ctl = LocalRunControl("r5")
        jobs = Stopping()
        rep = await _run(text, tmp_path, ctl, jobs)
        assert rep.status == "stopped"
        assert ctl.get_checkpoint("job:load") == {"run_id": 555, "dry_run": False}
        ctl2 = _copy(ctl)
        jobs2 = FakeJobs()
        rep2 = await _run(text, tmp_path, ctl2, jobs2)
        assert rep2.status == "succeeded"
        assert jobs2.calls[0].resume_from == 555

    asyncio.run(go())


def test_events_shape(tmp_path):
    ctl = LocalRunControl("r6")
    asyncio.run(_run(LOOP, tmp_path, ctl))
    kinds = [e.kind for e in ctl.events]
    assert kinds[0] == "run_started" and kinds[-1] == "run_finished"
    prog = [
        (e.rows, e.total) for e in ctl.events if e.kind == "node_progress" and e.node == "task:each"
    ]
    assert prog[0] == (0, 5) and prog[-1] == (5, 5)
    assert ctl.events[-1].data["status"] == "succeeded"
