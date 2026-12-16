"""Business logic switched off for a load comes back on however the load ends: an error,
a cancellation (even a second one while switching back on), or the process being killed
(the next run restores it)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap

import httpx
import pytest
import respx

from d365tool.write import logic
from d365tool.write.logic import Toggle, restore_open, switched_off

from .conftest import BASE

S1 = "51515151-0000-0000-0000-000000000001"
S2 = "51515151-0000-0000-0000-000000000002"


def step(i: str) -> Toggle:
    return Toggle(kind="plugin_step", entity="account", object_id=i, name=f"step {i[-1]}")


def states(route) -> list[int]:
    return [json.loads(c.request.content)["statecode"] for c in route.calls]


@respx.mock
async def test_restore_finishes_through_a_second_cancellation(client, store):
    """Ctrl+C during the load, and again while the steps are being switched back on: both
    steps still end up on, and the run ends cancelled."""
    restoring = asyncio.Event()
    release = asyncio.Event()

    async def slow_on(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["statecode"] == 0:
            restoring.set()
            await release.wait()
        return httpx.Response(204)

    r1 = respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})").mock(side_effect=slow_on)
    r2 = respx.patch(f"{BASE}sdkmessageprocessingsteps({S2})").mock(side_effect=slow_on)
    loading = asyncio.Event()

    async def load() -> None:
        async with switched_off(client, store, [step(S1), step(S2)], owner="job a, run 1"):
            loading.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(load())
    await loading.wait()
    task.cancel()
    await restoring.wait()
    task.cancel()  # the second Ctrl+C
    await asyncio.sleep(0.05)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert states(r1) == [1, 0] and states(r2) == [1, 0]
    assert store.open_logic_toggles() == []


@respx.mock
async def test_cancelled_while_switching_off_is_switched_back_on(client, store):
    """Cancelled while the switch-off request is out: whether it went off is unknown, so it
    is switched on to be sure."""
    sent = asyncio.Event()

    async def hang_off(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["statecode"] == 1:
            sent.set()
            await asyncio.sleep(60)
        return httpx.Response(204)

    route = respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})").mock(side_effect=hang_off)
    ran = False

    async def load() -> None:
        nonlocal ran
        async with switched_off(client, store, [step(S1)], owner="job a, run 1"):
            ran = True

    task = asyncio.create_task(load())
    await sent.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not ran and sent.is_set()
    # (respx records a call when it completes; the cancelled switch-off never did.)
    assert states(route) == [0]
    assert store.open_logic_toggles() == []


@respx.mock
async def test_a_killed_load_is_restored_by_the_next_run(client, store, tmp_path):
    """A real process records a step as switched off and is killed (no clean-up runs); the
    next run sees its process is gone and switches the step back on."""
    child = textwrap.dedent(
        f"""
        import os, time
        from d365tool.store import Store
        from d365tool.write import logic
        s = Store({store.path!r})
        s.add_logic_toggle(owner="job a, run 9", run_id=9, kind="plugin_step",
                           entity="account", object_id={S1!r}, name="Set region",
                           host=logic._HOST, pid=os.getpid())
        s.close()
        print("off", flush=True)
        time.sleep(120)
        """
    )
    proc = subprocess.Popen([sys.executable, "-c", child], stdout=subprocess.PIPE, text=True)
    route = respx.patch(f"{BASE}sdkmessageprocessingsteps({S1})").mock(httpx.Response(204))
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "off"
        held = await restore_open(client, store)
        assert held.held == ["plug-in step 'Set region'"] and route.call_count == 0
    finally:
        proc.kill()
        proc.wait()
        if proc.stdout:
            proc.stdout.close()
    res = await restore_open(client, store)
    assert res.restored == ["plug-in step 'Set region'"]
    assert states(route) == [0]
    assert store.open_logic_toggles() == []
    assert logic._HELD == set()
