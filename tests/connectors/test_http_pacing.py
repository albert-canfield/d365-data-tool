"""Pacing of HTTP connections (retries, Retry-After, the requests-per-minute cap, outage
wait) and the connection defaults for database batch sizes and source parallelism."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
import respx

from d365tool import pacing as pc
from d365tool.config import DataConnection, Pacing, save_data_connections
from d365tool.connectors import http as hc
from d365tool.jobs.models import (
    DataverseAuditSource,
    DbDestination,
    HttpDestination,
    HttpSource,
    ODataDestination,
)

API = "https://api.contoso.com/v1/"


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s


@pytest.fixture
def router():
    with respx.mock(assert_all_mocked=True) as r:
        yield r


def connect(name: str, **pacing) -> None:
    save_data_connections(
        {
            name: DataConnection(
                kind="http", base_url=API, pacing=Pacing(**pacing) or None, allow_writes=True
            )
        }
    )


def source(conn: str, **kw) -> HttpSource:
    return HttpSource.model_validate({"type": "http", "url": "items", "connection": conn, **kw})


def test_pace_comes_from_the_step_then_the_connection():
    connect("api-a", max_retries=7, max_throttle_retries=4, max_backoff=5, outage_wait=30)
    p = hc.HttpPace.of(source("api-a"))
    assert (p.retries, p.throttle_retries, p.max_backoff, p.outage_wait) == (7, 4, 5, 30)
    assert p.limiter is None
    # the step's own retries win
    assert hc.HttpPace.of(source("api-a", retries=1)).retries == 1
    # no connection: the step's settings and the defaults
    bare = HttpSource.model_validate({"type": "http", "url": API + "items"})
    assert hc.HttpPace.of(bare) == hc.HttpPace(retries=3)
    # connection:<name>/path in the URL counts too
    via_url = HttpSource.model_validate({"type": "http", "url": "connection:api-a/items"})
    assert hc.HttpPace.of(via_url).retries == 7


async def test_retry_after_and_throttle_retries(router):
    connect("api-b", max_retries=0, max_throttle_retries=2)
    route = router.get(API + "items").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "4"}),
            httpx.Response(429, headers={"Retry-After": "6"}),
            httpx.Response(200, json=[{"id": 1}]),
        ]
    )
    clock = Clock()
    res = await hc.read_http(source("api-b"), sleep=clock.sleep)
    assert res.rows == [{"id": 1}]
    assert route.call_count == 3 and clock.slept == [4.0, 6.0]


async def test_throttle_retries_run_out(router):
    connect("api-c", max_retries=5, max_throttle_retries=1)
    router.get(API + "items").respond(429, headers={"Retry-After": "1"})
    clock = Clock()
    with pytest.raises(hc.HttpError, match="HTTP 429"):
        await hc.read_http(source("api-c"), sleep=clock.sleep)
    assert clock.slept == [1.0]


async def test_requests_per_minute_cap(router, monkeypatch):
    connect("api-d", requests_per_minute=30)
    clock = Clock()
    monkeypatch.setattr(pc, "_shared", {("http:api-d", 30): pc.RateLimiter(30, clock=clock)})
    route = router.post(API + "items").respond(201)
    dest = HttpDestination.model_validate(
        {"type": "http", "from": "t", "url": "items", "connection": "api-d"}
    )
    out = await hc.send_http(dest, [{"n": i} for i in range(3)], sleep=clock.sleep)
    assert out.sent == 3 and route.call_count == 3
    assert clock.slept == [2.0, 2.0]


async def test_outage_wait_keeps_trying(router):
    connect("api-e", max_retries=1, outage_wait=45)
    route = router.get(API + "items").mock(
        side_effect=[httpx.Response(503)] * 3 + [httpx.Response(200, json=[{"id": 1}])]
    )
    clock = Clock()
    res = await hc.read_http(source("api-e"), sleep=clock.sleep)
    assert res.rows == [{"id": 1}] and route.call_count == 4
    # one retry (1 s), then the first outage wait (15 s) and a fresh retry (1 s)
    assert clock.slept == [1.0, 15.0, 1.0]


async def test_without_outage_wait_it_fails_after_the_retries(router):
    connect("api-f", max_retries=1)
    router.get(API + "items").respond(503)
    clock = Clock()
    with pytest.raises(hc.HttpError, match="HTTP 503"):
        await hc.read_http(source("api-f"), sleep=clock.sleep)
    assert clock.slept == [1.0]


def test_database_batch_size_from_the_connection():
    save_data_connections(
        {
            "sales": DataConnection(
                kind="postgres", host="db", user="u", password="env:PW", pacing={"batch_size": 250}
            )
        }
    )
    d = DbDestination.model_validate(
        {"type": "postgres", "from": "t", "table": "x", "connection": "sales"}
    )
    assert pc.paced_batch_size(d, pc.connection_pacing(d.connection)) == 250
    mine = DbDestination.model_validate(
        {"type": "postgres", "from": "t", "table": "x", "connection": "sales", "batch_size": 5}
    )
    assert pc.paced_batch_size(mine, pc.connection_pacing(mine.connection)) == 5
    # not a named connection (a DSN), or none at all: the default
    assert pc.connection_pacing("postgresql://db/sales") is None
    assert pc.connection_pacing("nosuch") is None


def test_odata_batch_size_is_capped_at_the_target_limit():
    d = ODataDestination.model_validate(
        {"type": "fo", "from": "t", "entity": "CustomersV3", "action": "create"}
    )
    assert pc.paced_batch_size(d, None, 100) == 50
    assert pc.paced_batch_size(d, Pacing(batch_size=500), 100) == 100
    assert pc.paced_batch_size(d, Pacing(batch_size=80), 100) == 80


def test_source_parallelism_is_capped_by_max_parallel():
    src = DataverseAuditSource.model_validate({"type": "dataverse_audit", "entity": "account"})
    assert pc.paced_concurrency(src, None) == 4
    assert pc.paced_concurrency(src, Pacing(max_parallel=2)) == 2
    assert pc.paced_concurrency(src, Pacing(max_parallel=20)) == 4
    own = DataverseAuditSource.model_validate(
        {"type": "dataverse_audit", "entity": "account", "concurrency": 8}
    )
    assert pc.paced_concurrency(own, Pacing(max_parallel=2)) == 8
    assert pc.paced_concurrency(SimpleNamespace(concurrency=3), Pacing(max_parallel=1)) == 1
