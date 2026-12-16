from __future__ import annotations

from types import SimpleNamespace

import httpx
import onboarding_fixtures
import pytest
import yaml
from conftest import BASE, TOKEN

from d365tool.config import (
    AuthMode,
    ConfigError,
    DataConnection,
    Profile,
    ProfileKind,
    data_connections_path,
    get_data_connection,
    load_data_connections,
    load_profiles,
    profiles_path,
    save_data_connections,
    save_profiles,
)
from d365tool.connectors import http as httpconn
from d365tool.connectors import sqlserver
from d365tool.ui.onboarding_profiles import parse_headers, writes_log

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}

mem_keyring = onboarding_fixtures.mem_keyring


def add(client, **fields):
    data = {"csrf": TOKEN, "kind": "dataverse", "auth": "browser", **fields}
    return client.post("/connections/add", data=data, follow_redirects=False)


def test_list_groups_by_kind_and_hides_secrets(client):
    save_profiles(
        {
            **load_profiles(),
            "contoso-fo": Profile(
                kind=ProfileKind.FO, url="https://contoso.operations.dynamics.com"
            ),
            "contoso-bc": Profile(
                kind=ProfileKind.BC, tenant="tenant-xyz", environment="production"
            ),
        }
    )
    r = client.get("/connections")
    t = r.text
    main = t.split("<main", 1)[1]  # the top bar's environment switcher lists kinds too
    assert main.index("Dataverse") < main.index("Finance &amp; Operations")
    assert main.index("Finance &amp; Operations") < main.index("Business Central")
    assert "contoso.operations.dynamics.com" in t and "production" in t
    for secret in ("supersecret", "keychain:", "client-xyz", "tenant-xyz"):
        assert secret not in t
    assert "not tested" in t and "Data connections" in t


def test_new_form_renders(client):
    r = client.get("/connections/new?kind=bc")
    assert r.status_code == 200
    assert '<option value="bc" selected>' in r.text
    assert "Use your own app registration" in r.text and "user_impersonation" in r.text
    assert 'name="multiplex" value="dev"' in r.text


def test_add_service_principal_secret_goes_to_keyring(client, mem_keyring):
    r = add(
        client,
        name="contoso-sp",
        url="https://contoso.crm.dynamics.com",
        auth="service-principal",
        tenant="tid-contoso",
        client_id="app-contoso",
        client_secret="s3cret-value",
    )
    assert r.status_code == 303
    p = load_profiles()["contoso-sp"]
    assert p.secret_ref == "keychain:d365tool/profile-contoso-sp"
    assert mem_keyring.data[("d365tool", "profile-contoso-sp")] == "s3cret-value"
    assert "s3cret-value" not in profiles_path().read_text()
    edit = client.get("/connections/contoso-sp/edit")
    assert "stored ✓" in edit.text and "s3cret-value" not in edit.text
    # saving again with an empty secret keeps the stored one
    r = client.post(
        "/connections/contoso-sp/edit",
        data={
            "csrf": TOKEN,
            "kind": "dataverse",
            "auth": "service-principal",
            "url": "https://contoso2.crm.dynamics.com",
            "tenant": "tid-contoso",
            "client_id": "app-contoso",
            "client_secret": "",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    p = load_profiles()["contoso-sp"]
    assert p.url == "https://contoso2.crm.dynamics.com"
    assert p.secret_ref == "keychain:d365tool/profile-contoso-sp"
    assert mem_keyring.data[("d365tool", "profile-contoso-sp")] == "s3cret-value"


def test_add_validation_errors(client, mem_keyring):
    r = add(
        client,
        name="sp",
        url="https://c.crm.dynamics.com",
        auth="service-principal",
        tenant="t",
        client_id="c",
    )
    assert r.status_code == 400 and "Enter the client secret" in r.text
    r = add(
        client,
        name="sp",
        url="https://c.crm.dynamics.com",
        auth="service-principal",
        client_secret="x",
    )
    assert r.status_code == 400 and "tenant id and the app" in r.text
    assert "x" not in r.text.split('name="client_secret"')[1][:80]
    assert mem_keyring.data == {}
    r = add(client, name="bc", kind="bc", auth="browser")
    assert r.status_code == 400 and "tenant and environment" in r.text
    r = add(client, name="dev", url="https://c.crm.dynamics.com")
    assert r.status_code == 400 and "already exists" in r.text
    assert set(load_profiles()) == {"dev"}


def test_add_bc_fo_and_certificate(client, mem_keyring):
    assert (
        add(
            client,
            name="contoso-bc",
            kind="bc",
            tenant="tid-contoso",
            environment="production",
            company="CRONUS",
            fo_company="ignored",
        ).status_code
        == 303
    )
    p = load_profiles()["contoso-bc"]
    assert p.kind == ProfileKind.BC and p.company == "CRONUS" and p.url.endswith("dynamics.com")
    assert (
        add(
            client,
            name="contoso-fo",
            kind="fo",
            url="https://contoso.operations.dynamics.com",
            fo_company="usmf",
            company="ignored",
            cross_company="1",
            auth="service-principal-cert",
            tenant="t",
            client_id="c",
            cert_path="/certs/contoso.pfx",
            cert_password="pfx-pass",
        ).status_code
        == 303
    )
    p = load_profiles()["contoso-fo"]
    assert p.company == "usmf" and p.cross_company and p.cert_path == "/certs/contoso.pfx"
    assert p.cert_password_ref == "keychain:d365tool/profile-contoso-fo-cert"
    assert mem_keyring.data[("d365tool", "profile-contoso-fo-cert")] == "pfx-pass"
    assert "pfx-pass" not in profiles_path().read_text()


def test_multiplex_and_retention(client):
    data = {
        "csrf": TOKEN,
        "name": "pool",
        "kind": "dataverse",
        "auth": "azcli",
        "url": "https://org.crm.dynamics.com",
        "retention_days": "30",
        "multiplex": ["dev", "nosuch", "pool"],
    }
    assert client.post("/connections/add", data=data, follow_redirects=False).status_code == 303
    p = load_profiles()["pool"]
    assert p.multiplex == ["dev"] and p.retention_days == 30
    # a multiplex member can't be deleted while it's used
    r = client.post("/connections/dev/delete", headers=H)
    assert "multiplex" in r.text and "dev" in load_profiles()
    assert "+1 identities" in client.get("/connections").text


def test_duplicate_and_delete(client):
    r = client.post("/connections/dev/duplicate", headers=H, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/connections/dev-copy/edit"
    assert load_profiles()["dev-copy"].url == load_profiles()["dev"].url
    confirm = client.get("/connections/dev-copy/confirm-delete")
    assert (
        "Delete the connection" in confirm.text and "/connections/dev-copy/delete" in confirm.text
    )
    r = client.post("/connections/dev-copy/delete", headers=HX)
    assert r.headers["HX-Redirect"] == "/connections"
    assert "dev-copy" not in load_profiles()
    assert client.post("/connections/nosuch/delete", headers=H).status_code == 404


def test_writes_switch(client):
    r = client.get("/connections/dev/writes/confirm")
    assert "Type <strong>dev</strong> to confirm" in r.text
    r = client.post(
        "/connections/dev/writes", data={"csrf": TOKEN, "state": "on", "confirm_name": "de"}
    )
    assert "doesn&#39;t match" in r.text and load_profiles()["dev"].allow_writes is False
    r = client.post(
        "/connections/dev/writes",
        data={"csrf": TOKEN, "state": "on", "confirm_name": "dev"},
        headers={"HX-Request": "true"},
    )
    assert r.headers["HX-Redirect"] == "/connections"
    assert load_profiles()["dev"].allow_writes is True
    log = writes_log("dev")
    assert log[-1]["on"] is True and log[-1]["by"] and log[-1]["at"]
    for path in ("/connections", "/explorer", "/query", "/runs"):
        assert "writes enabled" in client.get(path).text, path
    r = client.post("/connections/dev/writes", data={"csrf": TOKEN, "state": "off"})
    assert load_profiles()["dev"].allow_writes is False
    assert writes_log("dev")[-1]["on"] is False
    assert "writes enabled" not in client.get("/explorer").text


def test_post_routes_require_csrf(client):
    for path in (
        "/connections/dev/edit",
        "/connections/dev/duplicate",
        "/connections/dev/delete",
        "/connections/dev/writes",
        "/data-connections/save",
        "/data-connections/x/test",
        "/data-connections/x/delete",
    ):
        assert client.post(path, data={"state": "on", "confirm_name": "dev"}).status_code == 403, (
            path
        )
        assert client.post(path, data={"csrf": "nope"}).status_code == 403, path
    assert load_profiles()["dev"].allow_writes is False


def test_env_profiles_are_read_only(client, monkeypatch):
    monkeypatch.setenv("D365TOOL_PROFILE_CI_URL", "https://ci.crm.dynamics.com")
    t = client.get("/connections").text
    assert "from environment" in t and "/connections/ci/edit" not in t
    assert client.get("/connections/ci/edit").status_code == 400
    r = client.post("/connections/ci/writes", data={"csrf": TOKEN, "state": "off"})
    assert "environment variables" in r.text


def test_connection_test_records_status(client, offline):
    offline.get(BASE + "WhoAmI").respond(
        json={"UserId": "u1", "BusinessUnitId": "b1", "OrganizationId": "o1"}
    )
    offline.get(BASE + "systemusers(u1)").respond(json={"fullname": "Ada Lovelace"})
    offline.get(BASE + "businessunits(b1)").respond(json={"name": "Root"})
    offline.get(BASE + "organizations(o1)").respond(json={"name": "Contoso"})
    assert "Ada Lovelace" in client.post("/connections/dev/test", headers=H).text
    t = client.get("/connections").text
    assert 'badge ok" title="Connected as Ada Lovelace"' in t


def test_fo_and_bc_connection_test(client):
    save_profiles(
        {
            **load_profiles(),
            "contoso-fo": Profile(
                kind=ProfileKind.FO, url="https://contoso.operations.dynamics.com"
            ),
            "contoso-bc": Profile(kind=ProfileKind.BC, tenant="t", environment="production"),
        }
    )
    calls = []

    class FakeOData:
        def __init__(self, prof):
            self.prof = prof

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def get(self, path, params=None):
            calls.append(path)
            if path == "companies":
                return {"value": [{"name": "CRONUS"}]}
            if self.prof.url.startswith("https://contoso.operations"):
                return {"value": []}
            raise ConfigError("nope")

    client.app.state.connections.odata_factory = FakeOData
    assert "companies: CRONUS" in client.post("/connections/contoso-bc/test", headers=H).text
    assert "Finance" in client.post("/connections/contoso-fo/test", headers=H).text
    assert calls == ["companies", "DataAreas"]


# data connections


def test_sql_data_connection_round_trip(client, mem_keyring):
    r = client.get("/data-connections/new?kind=sqlserver")
    assert r.status_code == 200 and "Connection string" in r.text
    data = {
        "csrf": TOKEN,
        "name": "contoso-wh",
        "kind": "sqlserver",
        "connection": "Driver={ODBC Driver 18 for SQL Server};"
        "Server=tcp:contoso.database.windows.net;Database=sales",
        "sql_auth": "sql",
        "user": "loader",
        "secret": "Pa55word!",
        "timeout": "15",
    }
    r = client.post("/data-connections/save", data=data, follow_redirects=False)
    assert r.status_code == 303
    c = get_data_connection("contoso-wh")
    assert (
        c.password == "keychain:d365tool/conn-contoso-wh" and c.user == "loader" and c.timeout == 15
    )
    assert mem_keyring.data[("d365tool", "conn-contoso-wh")] == "Pa55word!"
    text = data_connections_path().read_text()
    assert "Pa55word!" not in text and "keychain:d365tool/conn-contoso-wh" in text
    page = client.get("/connections").text
    assert "contoso-wh" in page and "secret stored" in page and "Pa55word" not in page
    edit = client.get("/data-connections/contoso-wh/edit").text
    assert "stored ✓" in edit and "Pa55word" not in edit
    # the job side resolves the name into a full connection string
    cs = sqlserver.connection_string(
        SimpleNamespace(
            connection="contoso-wh", auth="connection_string", user=None, password=None, timeout=30
        )
    )
    assert cs.endswith(";UID=loader;PWD={Pa55word!}") or cs.endswith(";UID=loader;PWD=Pa55word!")
    assert "Server=tcp:contoso.database.windows.net" in cs
    eff = sqlserver.effective(
        SimpleNamespace(
            connection="contoso-wh", auth="connection_string", user=None, password=None, timeout=30
        )
    )
    assert eff.auth == "sql" and eff.timeout == 15
    dup = client.post("/data-connections/save", data=data)
    assert dup.status_code == 400 and "already exists" in dup.text
    r = client.post("/data-connections/contoso-wh/delete", headers=HX)
    assert r.headers["HX-Redirect"] == "/connections#data"
    assert load_data_connections() == {} and mem_keyring.data == {}


def test_sql_test_reports_missing_driver(client, monkeypatch):
    save_data_connections(
        {
            "wh": DataConnection(
                kind="sqlserver", connection="Driver={ODBC Driver 18 for SQL Server};Server=x"
            )
        }
    )

    class FakeOdbc:
        class Error(Exception):
            pass

        def connect(self, *a, **kw):
            raise self.Error(
                "('IM002', '[IM002] Data source name not found and no default driver')"
            )

    monkeypatch.setattr(sqlserver, "_pyodbc", lambda: FakeOdbc())
    r = client.post("/data-connections/wh/test", headers=H)
    assert "msg err" in r.text and "ODBC Driver 18" in r.text and "IM002" in r.text

    class OkOdbc(FakeOdbc):
        def connect(self, *a, **kw):
            return SimpleNamespace(cursor=lambda: Cur(), close=lambda: None)

    class Cur:
        description = [("ok",), ("version",)]

        def execute(self, *a):
            pass

        def fetchall(self):
            return [(1, "Microsoft SQL Server 2022\nmore")]

        def close(self):
            pass

    monkeypatch.setattr(sqlserver, "_pyodbc", lambda: OkOdbc())
    r = client.post("/data-connections/wh/test", headers=H)
    assert "msg ok" in r.text and "Microsoft SQL Server 2022" in r.text


def test_http_data_connection(client, mem_keyring, offline):
    data = {
        "csrf": TOKEN,
        "name": "contoso-api",
        "kind": "http",
        "base_url": "https://api.contoso.com/v1",
        "http_auth": "bearer",
        "secret": "tok-123",
        "test_url": "status",
        "headers": "x-tenant: contoso",
    }
    assert (
        client.post("/data-connections/save", data=data, follow_redirects=False).status_code == 303
    )
    route = offline.get("https://api.contoso.com/v1/status").respond(
        json={"ok": True}, headers={"content-type": "application/json"}
    )
    r = client.post("/data-connections/contoso-api/test", headers=H)
    assert "HTTP 200" in r.text and "application/json" in r.text
    sent = route.calls.last.request.headers
    assert sent["authorization"] == "Bearer tok-123" and sent["x-tenant"] == "contoso"
    offline.get("https://api.contoso.com/v1/status").respond(500)
    assert "HTTP 500" in client.post("/data-connections/contoso-api/test", headers=H).text
    # plain secrets in headers are refused
    bad = client.post(
        "/data-connections/save",
        data={**data, "name": "x", "headers": "Authorization: Bearer abc"},
    )
    assert bad.status_code == 400 and "looks secret" in bad.text


def test_http_connection_resolution(mem_keyring):
    mem_keyring.data[("d365tool", "conn-api")] = "pw"
    save_data_connections(
        {
            "api": DataConnection(
                kind="http",
                base_url="https://api.contoso.com/v1/",
                auth="basic",
                user="svc",
                password="keychain:d365tool/conn-api",
                headers={"x-app": "tool"},
            )
        }
    )
    url, headers = httpconn.resolve_target("connection:api/items?x=1", {"x-app": "job"})
    assert url == "https://api.contoso.com/v1/items?x=1"
    assert headers["x-app"] == "job" and headers["Authorization"] == "Basic c3ZjOnB3"
    url, _ = httpconn.resolve_target("orders", {}, connection="api")
    assert url == "https://api.contoso.com/v1/orders"
    assert httpconn.resolve_target("https://other.example.com/x", {"a": "b"}) == (
        "https://other.example.com/x",
        {"a": "b"},
    )
    with pytest.raises(ConfigError):
        httpconn.resolve_target("connection:nosuch/x", {})


async def test_read_http_uses_named_connection(mem_keyring):
    save_data_connections(
        {"api": DataConnection(kind="http", base_url="https://api.contoso.com", headers={"k": "v"})}
    )
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["k"] = request.headers.get("k")
        return httpx.Response(200, json=[{"id": 1}])

    src = SimpleNamespace(
        url="connection:api/accounts",
        headers={},
        params={},
        pagination=None,
        timeout=5,
        method="GET",
        body=None,
        records=None,
        retries=0,
        flatten=True,
        separator="_",
        max_depth=None,
        columns=[],
    )
    res = await httpconn.read_http(src, transport=httpx.MockTransport(handler))
    assert seen == {"url": "https://api.contoso.com/accounts", "k": "v"} and res.rows == [{"id": 1}]


def test_odbc_string_is_not_a_name():
    cfg = SimpleNamespace(connection="Driver=x;Server=y", auth="connection_string")
    assert sqlserver.effective(cfg) is cfg
    with pytest.raises(ConfigError):
        sqlserver.effective(SimpleNamespace(connection="nosuch", auth="connection_string"))


def test_data_connection_model_rules():
    with pytest.raises(ValueError):
        DataConnection(kind="sqlserver", connection="x", auth="sql", user="u", password="plain")
    with pytest.raises(ValueError):
        DataConnection(kind="http", base_url="ftp://x")
    assert parse_headers("a: b\n\nc: ${keychain:d365tool/c}") == {
        "a": "b",
        "c": "${keychain:d365tool/c}",
    }
    with pytest.raises(ValueError):
        parse_headers("no colon")
    save_data_connections({"h": DataConnection(kind="http", base_url="https://x")})
    assert yaml.safe_load(data_connections_path().read_text()) == {
        "connections": {"h": {"kind": "http", "base_url": "https://x"}}
    }
    assert AuthMode.BROWSER in [AuthMode(m) for m in ("browser",)]
