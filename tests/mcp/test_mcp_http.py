from __future__ import annotations

import httpx
import pytest
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.config import MCP_HTTP_PORT, McpSettings, save_mcp_settings
from d365tool.mcp.http import GuardMiddleware, load_token, new_token
from d365tool.mcp.server import build_server

PORT = 8766


async def inner(scope, receive, send):
    if scope["type"] != "http":
        return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


@pytest.fixture
def fake_keyring():
    import keyring
    from keyring.backend import KeyringBackend

    class Memory(KeyringBackend):
        priority = 1

        def __init__(self):
            self.d = {}

        def get_password(self, service, username):
            return self.d.get((service, username))

        def set_password(self, service, username, password):
            self.d[(service, username)] = password

        def delete_password(self, service, username):
            self.d.pop((service, username), None)

    old = keyring.get_keyring()
    keyring.set_keyring(Memory())
    yield
    keyring.set_keyring(old)


async def request(headers, token="s3cret"):
    app_ = GuardMiddleware(inner, port=PORT, token=lambda: token)
    transport = httpx.ASGITransport(app=app_)
    async with httpx.AsyncClient(transport=transport, base_url=f"http://127.0.0.1:{PORT}") as c:
        return await c.post("/mcp", headers=headers)


GOOD = {"Host": f"127.0.0.1:{PORT}", "Authorization": "Bearer s3cret"}


def test_default_port():
    assert MCP_HTTP_PORT == 8766


async def test_good_token_passes():
    assert (await request(GOOD)).status_code == 200
    assert (await request({**GOOD, "Host": f"localhost:{PORT}"})).status_code == 200
    ok = {**GOOD, "Origin": "http://localhost:3000"}
    assert (await request(ok)).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": f"127.0.0.1:{PORT}"},
        {"Host": f"127.0.0.1:{PORT}", "Authorization": "Bearer nope"},
        {"Host": f"127.0.0.1:{PORT}", "Authorization": "Basic s3cret"},
    ],
)
async def test_missing_or_wrong_token_is_401(headers):
    assert (await request(headers)).status_code == 401


async def test_no_stored_token_refuses_everything():
    assert (await request(GOOD, token=None)).status_code == 401


async def test_bad_origin_and_host_are_403():
    assert (await request({**GOOD, "Origin": "https://evil.example"})).status_code == 403
    assert (await request({**GOOD, "Host": "evil.example"})).status_code == 403
    assert (await request({**GOOD, "Host": "127.0.0.1:9999"})).status_code == 403


def test_cli_http_gating(profiles, fake_keyring):
    r = CliRunner()
    save_mcp_settings(McpSettings(active=True))
    out = r.invoke(app, ["mcp", "--transport", "http"])
    assert out.exit_code != 0 and "HTTP access is off" in out.output
    save_mcp_settings(McpSettings(active=True, http_access=True))
    out = r.invoke(app, ["mcp", "--transport", "http"])
    assert out.exit_code != 0 and "bearer token" in out.output


def test_token_roundtrip_and_rotation(fake_keyring):
    assert load_token() is None
    a = new_token()
    assert load_token() == a
    assert new_token() != a


def test_streamable_app_is_wrapped(profiles, ctx, fake_keyring):
    from d365tool.mcp.http import build_http_app

    wrapped = build_http_app(build_server(ctx), host="127.0.0.1", port=PORT, token=lambda: "t")
    assert isinstance(wrapped, GuardMiddleware)
