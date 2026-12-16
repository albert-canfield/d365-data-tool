from __future__ import annotations

import json

import httpx
import pytest
import respx

from d365tool.connectors import http as hc
from d365tool.jobs.models import HttpDestination, HttpSource

API = "https://api.contoso.com/v1/"


async def nosleep(s: float) -> None:
    pass


@pytest.fixture
def router():
    with respx.mock(assert_all_mocked=True) as r:
        yield r


async def test_next_link_pagination_with_secret_header(router, monkeypatch):
    monkeypatch.setattr("d365tool.connectors.secrets.resolve_secret", lambda ref: "tok-123")
    pages = {
        None: {"items": [{"id": 1, "a": {"b": 1}}], "next": API + "items?cursor=2"},
        "2": {"items": [{"id": 2, "a": {"b": 2}}], "next": None},
    }
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=pages[request.url.params.get("cursor")])

    router.get(API + "items").mock(side_effect=handler)
    src = HttpSource.model_validate(
        {
            "type": "http",
            "url": API + "items",
            "params": {"limit": 1},
            "headers": {"Authorization": "Bearer ${keychain:contoso/api}"},
            "records": "items",
            "pagination": {"kind": "next_link", "next_link": "next"},
        }
    )
    res = await hc.read_http(src, sleep=nosleep)
    assert res.pages == 2
    assert res.columns == ["id", "a_b"] and [r["a_b"] for r in res.rows] == [1, 2]
    assert seen[0].headers["authorization"] == "Bearer tok-123"
    assert seen[0].url.params["limit"] == "1" and "limit" not in seen[1].url.params


async def test_page_and_offset_pagination(router):
    data = [{"n": i} for i in range(5)]

    def by_page(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        size = int(request.url.params["per_page"])
        return httpx.Response(200, json=data[(page - 1) * size : page * size])

    router.get(API + "paged").mock(side_effect=by_page)
    src = HttpSource.model_validate(
        {
            "type": "http",
            "url": API + "paged",
            "pagination": {"kind": "page", "param": "page", "size": 2, "size_param": "per_page"},
        }
    )
    res = await hc.read_http(src, sleep=nosleep)
    assert [r["n"] for r in res.rows] == [0, 1, 2, 3, 4] and res.pages == 3

    def by_offset(request: httpx.Request) -> httpx.Response:
        off = int(request.url.params["skip"])
        return httpx.Response(200, json={"rows": data[off : off + 2]})

    router.post(API + "search").mock(side_effect=by_offset)
    src = HttpSource.model_validate(
        {
            "type": "http",
            "method": "POST",
            "body": {"q": "x"},
            "url": API + "search",
            "records": "rows",
            "pagination": {"kind": "offset", "param": "skip", "start": 0, "size": 2},
        }
    )
    res = await hc.read_http(src, sleep=nosleep)
    assert len(res.rows) == 5
    assert json.loads(router.calls[-1].request.content) == {"q": "x"}


async def test_retries_then_fails(router):
    route = router.get(API + "flaky").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(200, json=[{"x": 1}]),
        ]
    )
    src = HttpSource.model_validate({"type": "http", "url": API + "flaky"})
    res = await hc.read_http(src, sleep=nosleep)
    assert res.rows == [{"x": 1}] and route.call_count == 2

    router.get(API + "down").mock(return_value=httpx.Response(503, text="busy"))
    src = HttpSource.model_validate({"type": "http", "url": API + "down", "retries": 1})
    with pytest.raises(hc.HttpError, match="HTTP 503"):
        await hc.read_http(src, sleep=nosleep)


async def test_send_batches_and_errors(router):
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if any(r.get("name") == "bad" for r in body["records"]):
            return httpx.Response(400, text="rejected")
        return httpx.Response(201)

    router.post(API + "contacts").mock(side_effect=handler)
    dest = HttpDestination.model_validate(
        {
            "type": "http",
            "from": "t",
            "url": API + "contacts",
            "batch_size": 2,
            "wrap": "records",
            "nest": True,
            "errors": "ignore",
        }
    )
    rows = [{"name": "a", "addr.city": "Leeds"}, {"name": "b"}, {"name": "bad"}]
    out = await hc.send_http(dest, rows, sleep=nosleep)
    assert bodies[0] == {"records": [{"name": "a", "addr": {"city": "Leeds"}}, {"name": "b"}]}
    assert out.sent == 2 and out.failed == 1 and out.requests == 2
    assert out.rows[2][0] == "failed" and out.rows[2][1] == 400
