"""A profile's pacing in job runs. Field by field: the job's own setting (destination
options, `resilience:`) wins, then the profile's pacing, then the defaults."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import respx
from relfixtures import FakeServer, job_yaml, metadata

from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Pacing, Profile
from d365tool.jobs import journal, load_job
from d365tool.jobs.runner import RunOptions, run_job

N = 120
EXPLICIT = "  options:\n    batch_size: 10\n    concurrency: 1\n"


class Tokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


class HintingServer(FakeServer):
    """Answers every create with x-ms-dop-hint and records the batch sizes."""

    def __init__(self, n: int, hint: int | None = None):
        super().__init__(n)
        self.hint = hint
        self.sizes: list[int] = []

    def create(self, request: httpx.Request) -> httpx.Response:
        self.sizes.append(len(json.loads(request.content)["Targets"]))
        resp = super().create(request)
        if self.hint:
            resp.headers["x-ms-dop-hint"] = str(self.hint)
        return resp


@pytest.fixture
def server():
    fake = HintingServer(N)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        fake.install(router)
        yield fake


def prof(**pacing) -> Profile:
    return Profile(
        url="https://org.crm.dynamics.com",
        auth=AuthMode.AZCLI,
        allow_writes=True,
        pacing=Pacing(**pacing) if pacing else None,
    )


async def go(yaml_text: str, profile: Profile, store, tmp_path, slept: list[float]):
    async def sleep(s: float) -> None:
        slept.append(s)

    client = DataverseClient(profile, token_provider=Tokens(), sleep=sleep, http2=False)
    try:
        return await run_job(
            load_job(yaml_text),
            profile_name="dev",
            profile=profile,
            store=store,
            client=client,
            options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
            metadata=metadata(),
        )
    finally:
        await client.aclose()


def run_log(rep) -> str:
    return (Path(rep.log_dir) / "run.log").read_text(encoding="utf-8")


def events(rep) -> list[dict]:
    path = Path(rep.log_dir) / journal.EVENTS
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def unavailable(status: int) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": "0x80072321", "message": "busy"}})


# batch size and concurrency


async def test_defaults_without_pacing(store, tmp_path, server):
    rep = await go(job_yaml().replace(EXPLICIT, ""), prof(), store, tmp_path, [])
    assert rep.status == "ok", rep.errors
    assert server.sizes == [100, 20]
    assert "load: pace: auto from 4 up to 52 parallel, batches of 100" in run_log(rep)


async def test_profile_pacing_fills_what_the_job_leaves_unset(store, tmp_path, server):
    p = prof(batch_size=50, max_parallel=3, adaptive=False, requests_per_minute=6000)
    rep = await go(job_yaml().replace(EXPLICIT, ""), p, store, tmp_path, [])
    assert rep.status == "ok", rep.errors
    assert server.sizes == [50, 50, 20]
    assert (
        "load: pace: 3 parallel (fixed), batches of 50, at most 6000 requests a minute"
        in run_log(rep)
    )


async def test_the_destinations_own_settings_win(store, tmp_path, server):
    p = prof(batch_size=50, max_parallel=3, adaptive=False)
    rep = await go(job_yaml(batch=40, concurrency=2), p, store, tmp_path, [])
    assert rep.status == "ok", rep.errors
    assert server.sizes == [40, 40, 40]
    assert "load: pace: 2 parallel (fixed), batches of 40" in run_log(rep)


async def test_auto_concurrency_gets_the_profile_ceiling(store, tmp_path, server):
    yaml_text = job_yaml().replace(EXPLICIT, "  options:\n    concurrency: auto\n")
    rep = await go(yaml_text, prof(max_parallel=8, batch_size=10), store, tmp_path, [])
    assert rep.status == "ok", rep.errors
    assert set(server.sizes) == {10}
    assert "load: pace: auto from 4 up to 8 parallel, batches of 10" in run_log(rep)


async def test_dop_hint_caps_auto_concurrency_and_is_logged(store, tmp_path, server):
    server.hint = 2
    yaml_text = job_yaml().replace(EXPLICIT, "  options:\n    batch_size: 10\n")
    rep = await go(yaml_text, prof(max_parallel=8), store, tmp_path, [])
    assert rep.status == "ok", rep.errors
    write_log = "\n".join(
        p.read_text(encoding="utf-8") for p in Path(rep.log_dir).glob("*/run.log")
    )
    assert "Dataverse recommends 2 parallel requests (x-ms-dop-hint)" in write_log
    assert "concurrency limit 2" in write_log
    assert "concurrency limit 3" not in write_log.split("Dataverse recommends")[1]


# retries: job resilience > profile pacing > defaults


async def test_retry_limits_from_the_profile_and_outage_wait_zero_fails_fast(
    store, tmp_path, server
):
    server.before_read = lambda page: unavailable(502) if page == 2 else None
    slept: list[float] = []
    rep = await go(job_yaml(), prof(max_retries=1, outage_wait=0), store, tmp_path, slept)
    assert rep.status == "failed"
    assert "HTTP 502" in rep.errors[0]
    assert server.reads == [1, 2, 2]
    assert not [e for e in events(rep) if e["kind"] == "outage_wait"]
    assert all(s <= 30 for s in slept)


async def test_job_resilience_wins_field_by_field(store, tmp_path, server):
    server.before_read = lambda page: unavailable(502) if page == 2 else None
    yaml_text = job_yaml() + "resilience:\n  max_retries: 2\n"
    rep = await go(yaml_text, prof(max_retries=1, outage_wait=0), store, tmp_path, [])
    assert rep.status == "failed"
    # the job's max_retries, the profile's outage_wait (0: no outage retries)
    assert server.reads == [1, 2, 2, 2]


async def test_profile_outage_wait_is_used(store, tmp_path, server):
    left = {"n": 3}

    def flaky(page: int):
        if page == 2 and left["n"]:
            left["n"] -= 1
            return unavailable(503)
        return None

    server.before_read = flaky
    slept: list[float] = []
    rep = await go(job_yaml(), prof(max_retries=0, outage_wait=60), store, tmp_path, slept)
    assert rep.status == "ok", rep.errors
    waits = [e["delay_s"] for e in events(rep) if e["kind"] == "outage_wait"]
    assert waits == [15.0, 30.0, 15.0]


def test_runs_restore_the_clients_policy(store, tmp_path, server):
    profile = prof(max_retries=1)
    client = DataverseClient(profile, token_provider=Tokens(), http2=False)
    yaml_text = job_yaml() + "resilience:\n  max_retries: 4\n"
    asyncio.run(
        run_job(
            load_job(yaml_text),
            profile_name="dev",
            profile=profile,
            store=store,
            client=client,
            options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
            metadata=metadata(),
        )
    )
    assert client.retry.max_retries == 1
