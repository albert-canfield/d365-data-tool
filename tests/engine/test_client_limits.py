"""Retries stay bounded: Retry-After is honoured but capped, 5xx and transport errors give
up after the retries, and a token that can't be had is a clear error."""

from __future__ import annotations

import email.utils
import time

import httpx
import pytest
import respx

from d365tool.client import MAX_RETRY_AFTER, DataverseClient, DataverseError, TokenError
from d365tool.config import ConfigError

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"


def make(profile, tokens, sleeps):
    async def sleep(s: float) -> None:
        sleeps.append(s)

    return DataverseClient(profile, token_provider=tokens, sleep=sleep, http2=False, timeout=5)


@respx.mock
async def test_retry_after_is_capped_and_read_as_a_date(profile, tokens):
    later = email.utils.formatdate(time.time() + 30, usegmt=True)
    respx.get(BASE + "WhoAmI").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "86400"}),
            httpx.Response(503, headers={"Retry-After": later}),
            httpx.Response(429, headers={"Retry-After": "soon"}),
            httpx.Response(200, json={"UserId": "u"}),
        ]
    )
    sleeps: list[float] = []
    async with make(profile, tokens, sleeps) as c:
        assert (await c.whoami())["UserId"] == "u"
    assert sleeps[0] == MAX_RETRY_AFTER
    assert 25 <= sleeps[1] <= 31
    assert 3.2 <= sleeps[2] <= 4.8  # unreadable: the backoff for the third attempt


@respx.mock
async def test_a_5xx_storm_gives_up_after_the_retries(profile, tokens):
    route = respx.get(BASE + "WhoAmI").respond(502, json={"error": {"message": "bad gateway"}})
    sleeps: list[float] = []
    async with make(profile, tokens, sleeps) as c:
        with pytest.raises(DataverseError) as e:
            await c.whoami()
    assert e.value.status == 502 and route.call_count == 6
    # Exponential backoff with +/- 20 % jitter.
    for got, base in zip(sleeps, [1.0, 2.0, 4.0, 8.0, 16.0], strict=True):
        assert base * 0.8 <= got <= base * 1.2


@respx.mock
async def test_transport_errors_give_up_after_the_retries(profile, tokens):
    route = respx.get(BASE + "WhoAmI").mock(side_effect=httpx.ReadTimeout("slow"))
    sleeps: list[float] = []
    async with make(profile, tokens, sleeps) as c:
        assert c._http.timeout.read == 5
        with pytest.raises(DataverseError, match="TransportError") as e:
            await c.whoami()
    assert e.value.status == 0 and route.call_count == 6 and max(sleeps) <= 30


class BrokenTokens:
    def __init__(self, exc: BaseException, fail: int = 99):
        self.exc, self.fail, self.calls = exc, fail, 0

    async def get_token(self) -> str:
        self.calls += 1
        if self.calls <= self.fail:
            raise self.exc
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


@respx.mock
async def test_a_token_failure_is_a_clear_error(profile):
    route = respx.get(BASE + "WhoAmI").respond(json={"UserId": "u"})
    tokens = BrokenTokens(RuntimeError("AADSTS50173: the grant has expired\nTrace ID: x"))
    sleeps: list[float] = []
    async with make(profile, tokens, sleeps) as c:
        with pytest.raises(TokenError) as e:
            await c.whoami()
    msg = str(e.value)
    assert "could not get an access token for org.crm.dynamics.com" in msg
    assert "AADSTS50173: the grant has expired" in msg and "Trace ID" not in msg
    assert "resume" in msg and e.value.status == 401 and e.value.code == "TokenError"
    assert tokens.calls == 2 and route.call_count == 0


@respx.mock
async def test_a_passing_token_hiccup_is_retried(profile):
    respx.get(BASE + "WhoAmI").respond(json={"UserId": "u"})
    tokens = BrokenTokens(OSError("network is unreachable"), fail=1)
    async with make(profile, tokens, []) as c:
        assert (await c.whoami())["UserId"] == "u"


@respx.mock
async def test_profile_errors_are_not_wrapped(profile):
    tokens = BrokenTokens(ConfigError("service-principal needs tenant"))
    async with make(profile, tokens, []) as c:
        with pytest.raises(ConfigError):
            await c.whoami()
