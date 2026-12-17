from __future__ import annotations

import httpx
import pytest
import respx

from d365tool.client import DataverseClient, DataverseError

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"


def make(profile, tokens, sleeps=None):
    async def sleep(s: float) -> None:
        if sleeps is not None:
            sleeps.append(s)

    return DataverseClient(profile, token_provider=tokens, sleep=sleep, http2=False)


@respx.mock
async def test_whoami_headers(profile, tokens):
    route = respx.get(BASE + "WhoAmI").respond(json={"UserId": "u"})
    async with make(profile, tokens) as c:
        assert (await c.whoami())["UserId"] == "u"
    h = route.calls[0].request.headers
    assert h["authorization"] == "Bearer tok"
    assert h["odata-version"] == "4.0" and h["odata-maxversion"] == "4.0"
    assert 'odata.include-annotations="*"' in h["prefer"]
    assert "odata.maxpagesize=5000" in h["prefer"]


@respx.mock
async def test_iter_pages_follows_nextlink(profile, tokens):
    route = respx.get(BASE + "accounts").mock(
        side_effect=[
            httpx.Response(
                200,
                json={"value": [{"n": 1}], "@odata.nextLink": BASE + "accounts?$skiptoken=x"},
            ),
            httpx.Response(200, json={"value": [{"n": 2}]}),
        ]
    )
    async with make(profile, tokens) as c:
        pages = [p async for p in c.iter_pages("accounts")]
    assert pages == [[{"n": 1}], [{"n": 2}]]
    assert route.calls[1].request.url.params["$skiptoken"] == "x"


@respx.mock
async def test_429_retry_after(profile, tokens):
    sleeps: list[float] = []
    respx.get(BASE + "WhoAmI").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(503),
            httpx.Response(200, json={"UserId": "u"}),
        ]
    )
    async with make(profile, tokens, sleeps) as c:
        assert (await c.whoami())["UserId"] == "u"
    assert sleeps[0] == 7.0 and 1.6 <= sleeps[1] <= 2.4


@respx.mock
async def test_retries_exhausted(profile, tokens):
    respx.get(BASE + "WhoAmI").respond(429, headers={"Retry-After": "0"})
    async with make(profile, tokens) as c:
        c._max_retries = 2
        with pytest.raises(DataverseError) as ei:
            await c.whoami()
    assert ei.value.status == 429


@respx.mock
async def test_error_parsing(profile, tokens):
    respx.get(BASE + "nope").respond(
        404, json={"error": {"code": "0x80060888", "message": "Resource not found"}}
    )
    async with make(profile, tokens) as c:
        with pytest.raises(DataverseError) as ei:
            await c.get("nope")
    assert ei.value.code == "0x80060888"
    assert "Resource not found" in str(ei.value)
    assert ei.value.status == 404


@respx.mock
async def test_401_refreshes_token_once(profile, tokens):
    respx.get(BASE + "WhoAmI").mock(
        side_effect=[
            httpx.Response(401, json={"error": {"message": "x"}}),
            httpx.Response(200, json={}),
        ]
    )
    async with make(profile, tokens) as c:
        await c.whoami()
    assert tokens.invalidated == 1


@respx.mock
async def test_fetchxml_paging(profile, tokens):
    cookie = '<cookie pagenumber="2" pagingcookie="%253ccookie%2520page%253d%25221%2522%253e" />'
    seen = []
    prefers = []

    def handler(request: httpx.Request) -> httpx.Response:
        fx = request.url.params["fetchXml"]
        seen.append(fx)
        prefers.append(request.headers["Prefer"])
        if 'page="1"' in fx:
            return httpx.Response(
                200,
                json={
                    "value": [{"a": 1}],
                    "@Microsoft.Dynamics.CRM.morerecords": True,
                    "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": cookie,
                },
            )
        return httpx.Response(200, json={"value": [{"a": 2}]})

    respx.get(BASE + "accounts").mock(side_effect=handler)
    async with make(profile, tokens) as c:
        pages = [
            p
            async for p in c.fetchxml(
                "accounts", '<fetch count="1"><entity name="account"/></fetch>'
            )
        ]
    assert pages == [[{"a": 1}], [{"a": 2}]]
    assert 'page="1"' in seen[0] and "paging-cookie" not in seen[0]
    assert 'page="2"' in seen[1]
    assert "paging-cookie=" in seen[1] and "&lt;cookie page=" in seen[1]
    # odata.maxpagesize would make Dataverse ignore page/paging-cookie.
    assert all("maxpagesize" not in p for p in prefers)


@respx.mock
async def test_fetchxml_top_is_single_request_without_page(profile, tokens):
    route = respx.get(BASE + "accounts").respond(
        json={"value": [{"a": 1}], "@Microsoft.Dynamics.CRM.morerecords": True}
    )
    async with make(profile, tokens) as c:
        fx = '<fetch top="1"><entity name="account"/></fetch>'
        pages = [p async for p in c.fetchxml("accounts", fx)]
    assert pages == [[{"a": 1}]]
    assert route.call_count == 1
    assert "page=" not in route.calls[0].request.url.params["fetchXml"]
