import asyncio

import pytest

from d365tool.jobs.execution import LocalRunControl, RunState, RunStopped


async def test_pause_resume_and_stop():
    rc = LocalRunControl(1)
    await rc.gate("source:a")
    rc.command("pause")
    waiter = asyncio.create_task(rc.gate("step:b"))
    await asyncio.sleep(0.01)
    assert rc.state == RunState.PAUSED and not waiter.done()
    rc.command("resume")
    await asyncio.wait_for(waiter, 1)
    rc.command("stop")
    with pytest.raises(RunStopped):
        await rc.gate("dest:c")
    assert rc.state == RunState.STOPPED
    assert [e.kind for e in rc.events] == ["paused", "resumed", "stopping", "stopped"]


async def test_breakpoint_and_step():
    rc = LocalRunControl(2, breakpoints=["step:b"])
    waiter = asyncio.create_task(rc.gate("step:b"))
    await asyncio.sleep(0.01)
    assert rc.state == RunState.PAUSED and rc.events[-1].kind == "breakpoint_hit"
    rc.command("step")
    await asyncio.wait_for(waiter, 1)
    await rc.gate("step:c")
    assert rc.state == RunState.RUNNING


def test_checkpoints_are_copies():
    rc = LocalRunControl(3)
    data = {"page": 4}
    rc.checkpoint("source:a", data)
    data["page"] = 9
    assert rc.get_checkpoint("source:a") == {"page": 4}
    assert rc.get_checkpoint("missing") is None
