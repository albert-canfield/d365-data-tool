"""One real run of a flow at a time (per flow file, profile, environment and vars)."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest
from flowfixtures import FakeJobs, FakeServices, flow_of

from d365tool.jobs import control as control_mod
from d365tool.jobs.execution import RunState
from d365tool.jobs.flow_runner import (
    FlowLocked,
    FlowOptions,
    FlowRun,
    execute_flow,
    flow_lock,
)

FLOW = """
flow: contoso-nightly
params:
  region: {type: str, default: north}
tasks:
  - {name: one, type: set, var: n, value: 1}
  - {name: two, type: set, var: n, value: 2}
vars: {n: 0}
"""


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(control_mod, "POLL_S", 0.0)
    monkeypatch.setattr(control_mod, "PAUSED_POLL_S", 0.01)


@pytest.fixture
def flow_file(tmp_path):
    p = tmp_path / "flows" / "nightly.flow.yaml"
    p.parent.mkdir(parents=True)
    p.write_text(FLOW, encoding="utf-8")
    return p


def _run(path, *, profile="dev", breakpoints=(), holder=None, **opts):
    base = path.parent
    return execute_flow(
        flow_of(FLOW),
        FlowRun(
            path=path,
            options=FlowOptions(base_dir=base, log_root=base / "logs", **opts),
            profile_name=profile,
            breakpoints=list(breakpoints),
            launcher=FakeJobs(),
            services=FakeServices(base),
            on_control=(lambda c: holder.__setitem__("c", c)) if holder is not None else None,
        ),
    )


async def _until(cond, timeout=5.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


def test_a_second_run_of_a_running_flow_is_refused(flow_file):
    async def go():
        holder: dict = {}
        first = asyncio.create_task(_run(flow_file, breakpoints=["task:two"], holder=holder))
        await _until(lambda: "c" in holder and holder["c"].state == RunState.PAUSED)
        run_id = holder["c"].run_id
        with pytest.raises(FlowLocked, match=rf"already running on profile 'dev' as run {run_id} "
                           r"\(pid \d+ on .+\); wait"):  # fmt: skip
            await _run(flow_file)
        # Dry runs don't lock; another profile, environment or set of vars is another lock.
        assert (await _run(flow_file, dry_run=True)).status == "succeeded"
        assert (await _run(flow_file, profile="test")).status == "succeeded"
        assert (await _run(flow_file, vars={"region": "south"})).status == "succeeded"
        holder["c"].command("resume")
        assert (await asyncio.wait_for(first, 10)).status == "succeeded"
        # Released when the run ends.
        assert (await _run(flow_file)).status == "succeeded"

    asyncio.run(go())


def test_the_lock_is_released_on_stop_and_on_error(flow_file):
    async def stopped():
        holder: dict = {}
        task = asyncio.create_task(_run(flow_file, breakpoints=["task:two"], holder=holder))
        await _until(lambda: "c" in holder and holder["c"].state == RunState.PAUSED)
        holder["c"].command("stop")
        assert (await asyncio.wait_for(task, 10)).status == "stopped"

    asyncio.run(stopped())
    assert flow_lock(flow_file, "dev", FlowOptions()).acquire()

    class Boom(BaseException):
        pass

    async def crash():
        def explode(_c):
            raise Boom("interrupted")

        base = flow_file.parent
        await execute_flow(
            flow_of(FLOW),
            FlowRun(path=flow_file, options=FlowOptions(base_dir=base, log_root=base / "logs"),
                    profile_name="other", launcher=FakeJobs(), on_control=explode),
        )  # fmt: skip

    with pytest.raises(Boom):
        asyncio.run(crash())
    lock = flow_lock(flow_file, "other", FlowOptions())
    assert lock.acquire()
    lock.release()


def test_a_cancelled_run_releases_the_lock(flow_file):
    async def go():
        holder: dict = {}
        task = asyncio.create_task(_run(flow_file, breakpoints=["task:two"], holder=holder))
        await _until(lambda: "c" in holder and holder["c"].state == RunState.PAUSED)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await _run(flow_file)).status == "succeeded"

    asyncio.run(go())


def test_a_flow_locked_by_another_process(flow_file, tmp_path):
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from d365tool.jobs.flow_runner import FlowOptions, _lock_note, flow_lock\n"
        "lock = flow_lock(Path(sys.argv[1]), 'dev', FlowOptions())\n"
        "assert lock.acquire(_lock_note(4242))\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(flow_file)],
        stdout=subprocess.PIPE,
        text=True,
        env={**__import__("os").environ, "D365TOOL_HOME": str(tmp_path / "home")},
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "held"
        with pytest.raises(FlowLocked, match=rf"as run 4242 \(pid {child.pid} on "):
            asyncio.run(_run(flow_file))
    finally:
        child.kill()
        child.wait()
        if child.stdout:
            child.stdout.close()
    # The operating system dropped the lock with the process.
    assert asyncio.run(_run(flow_file)).status == "succeeded"
