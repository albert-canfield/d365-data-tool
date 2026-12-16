from __future__ import annotations

import base64

import httpx
import pytest
import respx

from d365tool.config import DataConnection, save_data_connections
from d365tool.connectors import http as hc
from d365tool.jobs.models import HttpAuth, HttpDestination, HttpSource

API = "https://api.contoso.com/v1/"
TOKEN = "https://login.contoso.com/oauth/token"


async def nosleep(s: float) -> None:
    pass


@pytest.fixture
def router(monkeypatch):
    monkeypatch.setenv("CLIENT_SECRET", "s3cret")
    monkeypatch.setenv("REFRESH", "rt-1")
    monkeypatch.setenv("API_KEY", "k-1")
    with respx.mock(assert_all_mocked=True) as r:
        yield r


def _form(req: httpx.Request) -> dict[str, str]:
    from urllib.parse import parse_qsl

    return dict(parse_qsl(req.content.decode()))


async def test_client_credentials_token_cached_per_run_and_refreshed_on_401(router):
    issued = []

    def token(req):
        issued.append(_form(req))
        return httpx.Response(200, json={"access_token": f"t{len(issued)}", "expires_in": 3600})

    router.post(TOKEN).mock(side_effect=token)
    calls = []

    def items(req):
        calls.append(req.headers["Authorization"])
        if req.headers["Authorization"] == "Bearer t1" and len(calls) == 2:
            return httpx.Response(401)
        return httpx.Response(200, json={"items": [{"id": len(calls)}]})

    router.get(API + "items").mock(side_effect=items)
    src = HttpSource.model_validate(
        {
            "type": "http",
            "url": API + "items",
            "records": "items",
            "auth": {
                "type": "oauth_client_credentials",
                "token_url": TOKEN,
                "client_id": "contoso-app",
                "secret_ref": "env:CLIENT_SECRET",
                "scope": "api://contoso/.default",
            },
        }
    )
    tokens = hc.TokenCache()
    await hc.read_http(src, sleep=nosleep, tokens=tokens)
    res = await hc.read_http(src, sleep=nosleep, tokens=tokens)
    assert issued[0] == {
        "grant_type": "client_credentials",
        "scope": "api://contoso/.default",
        "client_id": "contoso-app",
        "client_secret": "s3cret",
    }
    # second read reused t1, got a 401, fetched t2 and retried once
    assert calls == ["Bearer t1", "Bearer t1", "Bearer t2"]
    assert tokens.fetched == 2 and res.rows == [{"id": 3}]


async def test_refresh_token_grant_with_basic_client_auth(router):
    seen = {}

    def token(req):
        seen["form"] = _form(req)
        seen["auth"] = req.headers.get("Authorization")
        return httpx.Response(200, json={"access_token": "at"})

    router.post(TOKEN).mock(side_effect=token)
    sink = router.post(API + "sink").respond(201)
    dest = HttpDestination.model_validate(
        {
            "type": "http",
            "from": "x",
            "url": API + "sink",
            "auth": {
                "type": "oauth_refresh",
                "token_url": TOKEN,
                "client_id": "app",
                "secret_ref": "env:CLIENT_SECRET",
                "refresh_token_ref": "env:REFRESH",
                "client_auth": "basic",
            },
        }
    )
    out = await hc.send_http(dest, [{"id": 1}, {"id": 2}], sleep=nosleep)
    assert out.sent == 2
    assert seen["form"] == {"grant_type": "refresh_token", "refresh_token": "rt-1"}
    assert seen["auth"] == "Basic " + base64.b64encode(b"app:s3cret").decode()
    assert sink.calls.last.request.headers["Authorization"] == "Bearer at"
    assert len(router.calls) == 3  # one token, two rows


async def test_api_key_in_query_and_basic_auth(router):
    route = router.get(API + "items").respond(json=[{"id": 1}])
    src = HttpSource.model_validate(
        {
            "type": "http",
            "url": API + "items",
            "params": {"page": 1},
            "auth": {"type": "api_key", "query": "apikey", "secret_ref": "env:API_KEY"},
        }
    )
    await hc.read_http(src, sleep=nosleep)
    assert route.calls.last.request.url.params["apikey"] == "k-1"
    assert route.calls.last.request.url.params["page"] == "1"
    src2 = src.model_copy(update={"auth": HttpAuth(type="api_key", secret_ref="env:API_KEY")})
    await hc.read_http(src2, sleep=nosleep)
    assert route.calls.last.request.headers["X-API-Key"] == "k-1"
    src3 = src.model_copy(
        update={"auth": HttpAuth(type="basic", user="svc", secret_ref="env:API_KEY")}
    )
    await hc.read_http(src3, sleep=nosleep)
    assert route.calls.last.request.headers["Authorization"].startswith("Basic ")


async def test_oauth_data_connection(router):
    save_data_connections(
        {
            "contoso_oauth": DataConnection.model_validate(
                {
                    "type": "oauth",
                    "base_url": API,
                    "token_url": TOKEN,
                    "client_id": "app",
                    "password": "env:CLIENT_SECRET",
                }
            )
        }
    )
    router.post(TOKEN).respond(json={"access_token": "conn-token", "expires_in": 60})
    route = router.get(API + "items").respond(json=[{"id": 1}])
    src = HttpSource(type="http", url="items", connection="contoso_oauth")
    res = await hc.read_http(src, sleep=nosleep)
    assert res.rows == [{"id": 1}]
    assert route.calls.last.request.headers["Authorization"] == "Bearer conn-token"


async def test_token_error_is_clear(router):
    router.post(TOKEN).respond(400, json={"error": "invalid_client"})
    src = HttpSource.model_validate(
        {
            "type": "http",
            "url": API + "items",
            "auth": {
                "type": "oauth_client_credentials",
                "token_url": TOKEN,
                "client_id": "app",
                "secret_ref": "env:CLIENT_SECRET",
            },
        }
    )
    with pytest.raises(hc.HttpError, match="OAuth token request failed"):
        await hc.read_http(src, sleep=nosleep)


def test_auth_model_checks():
    with pytest.raises(ValueError, match="needs token_url"):
        HttpAuth(type="oauth_client_credentials", client_id="x", secret_ref="env:A")
    with pytest.raises(ValueError, match="keychain"):
        HttpAuth(type="bearer", secret_ref="raw-token")
