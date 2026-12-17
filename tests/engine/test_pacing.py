"""Connection pacing: the model, its YAML round trip, the requests-per-minute limiter, retry
limits and the x-ms-dop-hint header on the Dataverse and OData clients."""

from __future__ import annotations

import pytest
import respx
import yaml
from typer.testing import CliRunner

from d365tool import pacing as pc
from d365tool.cli import app
from d365tool.client import DataverseClient, DataverseError, RetryPolicy
from d365tool.config import (
    PACING_MAX_BATCH,
    PACING_MAX_PARALLEL,
    DataConnection,
    Pacing,
    Profile,
    ProfileKind,
    load_data_connections,
    load_profiles,
    profiles_path,
    save_data_connections,
    save_profiles,
)
from d365tool.connectors.fo.client import FOClient
from d365tool.write import aimd, spec

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
FO = "https://contoso.operations.dynamics.com/data/"


def paced(**kw) -> Profile:
    return Profile(url="https://org.crm.dynamics.com", pacing=Pacing(**kw))


class Clock:
    """A fake clock that the fake sleep moves forward."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s


# the model


def test_limits_match_the_write_engine():
    assert PACING_MAX_PARALLEL == spec.MAX_CONCURRENCY
    assert PACING_MAX_BATCH == spec.MAX_BATCH_SIZE


@pytest.mark.parametrize(
    "bad",
    [
        {"max_parallel": 0},
        {"max_parallel": 53},
        {"batch_size": 0},
        {"batch_size": 1001},
        {"requests_per_minute": 0},
        {"max_retries": -1},
        {"max_throttle_retries": 51},
        {"max_backoff": 0},
        {"outage_wait": -1},
        {"unknown": 1},
    ],
)
def test_out_of_range_values_are_refused(bad):
    with pytest.raises(ValueError):
        Pacing(**bad)


def test_fields_a_kind_does_not_use_are_refused():
    with pytest.raises(ValueError, match="pacing.max_parallel doesn't apply to a fo"):
        Profile(
            kind=ProfileKind.FO,
            url="https://contoso.operations.dynamics.com",
            pacing=Pacing(max_parallel=4),
        )
    with pytest.raises(ValueError, match="doesn't apply to a sftp"):
        DataConnection(
            kind="sftp",
            host="sftp.contoso.com",
            user="u",
            password="keychain:d365tool/x",
            pacing=Pacing(max_retries=2),
        )
    DataConnection(
        kind="postgres", host="db", user="u", password="env:PW", pacing=Pacing(batch_size=500)
    )


def test_unset_pacing_is_not_written(home):
    save_profiles({"dev": Profile(url="https://org.crm.dynamics.com")})
    text = profiles_path().read_text(encoding="utf-8")
    assert "pacing" not in text
    # an all-empty block counts as unset
    assert Profile(url="https://org.crm.dynamics.com", pacing=Pacing()).pacing is None
    save_data_connections(
        {"api": DataConnection(kind="http", base_url="https://api.contoso.com", pacing={})}
    )
    assert "pacing" not in (home / "connections.yaml").read_text(encoding="utf-8")


def test_pacing_round_trips_through_yaml(home):
    p = paced(max_parallel=8, adaptive=False, requests_per_minute=600, outage_wait=0)
    save_profiles({"prod": p})
    raw = yaml.safe_load(profiles_path().read_text(encoding="utf-8"))
    assert raw["profiles"]["prod"]["pacing"] == {
        "max_parallel": 8,
        "adaptive": False,
        "requests_per_minute": 600,
        "outage_wait": 0.0,
    }
    assert load_profiles()["prod"].pacing == p.pacing
    dc = DataConnection(
        kind="http", base_url="https://api.contoso.com", pacing=Pacing(requests_per_minute=30)
    )
    save_data_connections({"api": dc})
    raw = yaml.safe_load((home / "connections.yaml").read_text(encoding="utf-8"))
    assert raw["connections"]["api"]["pacing"] == {"requests_per_minute": 30}
    assert load_data_connections()["api"].pacing == dc.pacing


# retry policy


def test_retry_policy_from_pacing():
    assert RetryPolicy.from_pacing(None) == RetryPolicy()
    p = RetryPolicy.from_pacing(
        Pacing(max_retries=2, max_throttle_retries=3, max_backoff=12, outage_wait=0)
    )
    assert (p.max_retries, p.max_throttle_retries, p.max_delay, p.outage_wait) == (2, 3, 12, 0)
    assert p.outage_delays() == []
    assert RetryPolicy.from_pacing(Pacing(outage_wait=60)).outage_delays() == [15.0, 30.0, 15.0]


def test_client_builds_its_retry_policy_from_the_profile(tokens):
    c = DataverseClient(paced(max_retries=1, outage_wait=30), token_provider=tokens)
    assert c.retry.max_retries == 1 and c.retry.outage_wait == 30
    assert c.retry.max_throttle_retries == 10
    # an explicit max_retries wins; 0 means no retries and no outage wait at all
    c = DataverseClient(paced(max_retries=1, outage_wait=30), token_provider=tokens, max_retries=0)
    assert c.retry.max_retries == 0 and c.retry.outage_wait == 0
    assert c._max_throttle_retries() == 0
    assert DataverseClient(
        Profile(url="https://x.crm.dynamics.com"), token_provider=tokens
    ).retry == (RetryPolicy())


@respx.mock
async def test_throttle_retries_come_from_pacing(tokens):
    route = respx.get(BASE + "WhoAmI").respond(429, headers={"Retry-After": "2"})
    clock = Clock()
    c = DataverseClient(
        paced(max_throttle_retries=2), token_provider=tokens, sleep=clock.sleep, http2=False
    )
    async with c:
        with pytest.raises(DataverseError) as ei:
            await c.whoami()
    assert ei.value.status == 429
    assert route.call_count == 3 and clock.slept == [2.0, 2.0]


# requests per minute


def test_rate_limiter_spaces_requests_evenly():
    clock = Clock()
    lim = pc.RateLimiter(120, clock=clock)
    assert [lim.reserve() for _ in range(3)] == [0.0, 0.5, 1.0]
    clock.now = 10.0
    assert lim.reserve() == 0.0
    assert lim.waits == 2 and lim.waited == 1.5
    with pytest.raises(ValueError):
        pc.RateLimiter(0)


@respx.mock
async def test_requests_per_minute_cap_spaces_client_requests(tokens):
    route = respx.get(BASE + "WhoAmI").respond(json={"UserId": "u"})
    clock = Clock()
    c = DataverseClient(
        paced(requests_per_minute=60), token_provider=tokens, sleep=clock.sleep, http2=False
    )
    assert c.limiter is not None and c.limiter.per_minute == 60
    c.limiter = pc.RateLimiter(60, clock=clock)
    async with c:
        for _ in range(3):
            await c.whoami()
    assert route.call_count == 3
    assert clock.slept == [1.0, 1.0]


def test_no_limiter_without_a_cap(tokens):
    assert DataverseClient(paced(max_retries=3), token_provider=tokens).limiter is None


@respx.mock
async def test_read_only_profile_still_refuses_writes_with_pacing(tokens):
    prof = Profile(
        url="https://org.crm.dynamics.com",
        allow_writes=False,
        pacing=Pacing(requests_per_minute=6000, max_retries=9),
    )
    route = respx.post(BASE + "accounts").respond(204)
    async with DataverseClient(prof, token_provider=tokens, http2=False) as c:
        with pytest.raises(DataverseError) as ei:
            await c.request("POST", "accounts", json={"name": "Contoso"})
    assert ei.value.status == 403 and not route.called


# x-ms-dop-hint


@respx.mock
async def test_dop_hint_is_recorded_and_reported(profile, tokens):
    respx.get(BASE + "WhoAmI").respond(json={"UserId": "u"}, headers={"x-ms-dop-hint": "6"})
    seen: list[int] = []
    async with DataverseClient(profile, token_provider=tokens, http2=False) as c:
        c.on_dop_hint = seen.append
        await c.whoami()
    assert c.dop_hint == 6 and seen == [6]


def test_dop_hint_caps_automatic_concurrency():
    a = aimd.AIMD.from_option("auto", ceiling=8)
    assert a.maximum == 8 and a.limit == 4
    assert a.set_hint(3) and a.maximum == 3 and a.limit == 3
    for _ in range(20):
        a.on_success()
    assert a.limit == 3
    # a higher hint lifts the cap again, never above the configured ceiling
    assert a.set_hint(20) and a.maximum == 8
    for _ in range(40):
        a.on_success()
    assert a.limit == 8
    fixed = aimd.AIMD.from_option(6)
    assert not fixed.set_hint(2) and fixed.limit == 6


# write options


def test_write_options_precedence():
    default = spec.WriteOptions()
    # nothing set anywhere: the defaults
    assert pc.paced_write_options(default, None) is default
    o = pc.paced_write_options(default, Pacing(batch_size=200, max_parallel=8))
    assert (o.batch_size, o.concurrency, o.max_concurrency) == (200, "auto", 8)
    o = pc.paced_write_options(default, Pacing(adaptive=False, max_parallel=6))
    assert (o.batch_size, o.concurrency, o.max_concurrency) == (100, 6, None)
    o = pc.paced_write_options(default, Pacing(adaptive=False))
    assert o.concurrency == pc.AUTO_START
    # what the destination sets wins
    mine = spec.WriteOptions(batch_size=50, concurrency=2)
    o = pc.paced_write_options(mine, Pacing(batch_size=200, max_parallel=8, adaptive=False))
    assert (o.batch_size, o.concurrency, o.max_concurrency) == (50, 2, None)
    # an explicit auto still gets the connection's ceiling
    o = pc.paced_write_options(spec.WriteOptions(concurrency="auto"), Pacing(max_parallel=5))
    assert (o.concurrency, o.max_concurrency) == ("auto", 5)


def test_describe():
    assert pc.describe(concurrency="auto", batch_size=100) == (
        "pace: auto from 4 up to 52 parallel, batches of 100"
    )
    assert pc.describe(
        concurrency="auto", max_concurrency=8, batch_size=200, requests_per_minute=600
    ) == ("pace: auto from 4 up to 8 parallel, batches of 200, at most 600 requests a minute")
    assert pc.describe(concurrency=6, batch_size=100) == "pace: 6 parallel (fixed), batches of 100"
    assert "service recommends 2 parallel" in pc.describe(concurrency="auto", dop_hint=2)


# Finance & Operations / Business Central


@respx.mock
async def test_odata_client_uses_the_profile_pacing(tokens):
    prof = Profile(
        kind=ProfileKind.FO,
        url="https://contoso.operations.dynamics.com",
        pacing=Pacing(max_throttle_retries=1, max_retries=0, requests_per_minute=30),
    )
    clock = Clock()
    c = FOClient(prof, token_provider=tokens, sleep=clock.sleep)
    assert c.retry.max_retries == 0 and c.retry.max_throttle_retries == 1
    c.limiter = pc.RateLimiter(30, clock=clock)
    route = respx.get(FO + "Customers").respond(429, headers={"Retry-After": "1"})
    async with c:
        with pytest.raises(DataverseError) as ei:
            await c.get("Customers")
    assert ei.value.status == 429 and route.call_count == 2
    # the 1 s Retry-After, then what is left of the 2 s gap between two requests
    assert clock.slept == [1.0, 1.0]


# d365 profile set


def test_profile_set_pacing_flags():
    runner = CliRunner()
    url = "https://org.crm.dynamics.com"
    assert runner.invoke(app, ["profile", "add", "dev", "--url", url]).exit_code == 0
    r = runner.invoke(
        app,
        ["profile", "set", "dev", "--max-parallel", "6", "--fixed", "--batch-size", "200"],
    )
    assert r.exit_code == 0, r.output
    assert "Pacing: max_parallel=6, adaptive=False, batch_size=200" in r.output
    r = runner.invoke(app, ["profile", "set", "dev", "--requests-per-minute", "600"])
    assert r.exit_code == 0, r.output
    p = load_profiles()["dev"].pacing
    assert p is not None
    assert (p.max_parallel, p.adaptive, p.batch_size, p.requests_per_minute) == (6, False, 200, 600)
    r = runner.invoke(app, ["profile", "set", "dev", "--max-parallel", "99"])
    assert r.exit_code == 1 and "less than or equal to 52" in r.output
    r = runner.invoke(app, ["profile", "set", "dev", "--clear-pacing", "--outage-wait", "0"])
    assert r.exit_code == 0, r.output
    p = load_profiles()["dev"].pacing
    assert p is not None and p.model_dump(exclude_none=True) == {"outage_wait": 0.0}
    assert runner.invoke(app, ["profile", "set", "dev", "--clear-pacing"]).exit_code == 0
    assert load_profiles()["dev"].pacing is None
