from __future__ import annotations

import onboarding_fixtures
import pytest
from conftest import TOKEN

from d365tool.config import (
    DataConnection,
    data_connections_path,
    get_data_connection,
    load_data_connections,
    save_data_connections,
)
from d365tool.ui import dataconn

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}
mem_keyring = onboarding_fixtures.mem_keyring

# kind -> (form fields, expected attributes)
CASES = {
    "sftp": (
        {"host": "sftp.contoso.com", "port": "2222", "user": "loader", "auth": "key",
         "key_file": "~/.ssh/id_ed25519", "passphrase": "pp", "path": "/in"},
        {"host": "sftp.contoso.com", "port": 2222, "auth": "key", "key_file": "~/.ssh/id_ed25519",
         "passphrase": "keychain:d365tool/conn-x-passphrase", "password": None},
    ),
    "ftp": (
        {"host": "ftp.contoso.com", "tls": "explicit", "auth": "password", "user": "u",
         "secret": "pw"},
        {"tls": "explicit", "password": "keychain:d365tool/conn-x"},
    ),
    "azure_blob": (
        {"account": "contosodata", "container": "exports", "auth": "sas", "secret": "sv=1"},
        {"account": "contosodata", "auth": "sas", "password": "keychain:d365tool/conn-x"},
    ),
    "adls": (
        {"account": "lake", "container": "raw", "auth": "entra", "profile": "dev"},
        {"auth": "entra", "profile": "dev", "password": None},
    ),
    "s3": (
        {"container": "bucket", "region": "eu-west-1", "auth": "keys", "user": "AKIA",
         "secret": "s3cr3t"},
        {"container": "bucket", "user": "AKIA", "password": "keychain:d365tool/conn-x"},
    ),
    "sharepoint": (
        {"site": "contoso.sharepoint.com/sites/Finance", "library": "Documents", "auth": "entra"},
        {"site": "contoso.sharepoint.com/sites/Finance", "auth": "entra"},
    ),
    "postgres": (
        {"host": "db", "database": "sales", "user": "u", "secret": "pw",
         "connection": "host=db dbname=sales sslmode=require"},
        {"database": "sales", "connection": "host=db dbname=sales sslmode=require"},
    ),
    "mysql": ({"host": "db", "user": "u", "secret": "pw"}, {"host": "db"}),
    "oracle": ({"host": "db", "database": "ORCLPDB1", "user": "u", "secret": "pw"}, {}),
    "smtp": (
        {"host": "smtp.contoso.com", "tls": "ssl", "auth": "password", "user": "u",
         "secret": "pw", "from_address": "r@contoso.com"},
        {"tls": "ssl", "from_address": "r@contoso.com"},
    ),
    "oauth": (
        {"token_url": "https://login.contoso.com/token", "client_id": "app",
         "auth": "refresh_token", "refresh": "rt", "scope": "api"},
        {"refresh_token": "keychain:d365tool/conn-x-refresh", "password": None},
    ),
}  # fmt: skip


def test_kind_chooser_and_menu(client):
    r = client.get("/data-connections/new")
    assert r.status_code == 200
    for label in ("Files &amp; storage", "Databases", "Web &amp; email", "Amazon S3"):
        assert label in r.text
    page = client.get("/connections").text
    for kind in ("sharepoint", "smtp", "oracle"):
        assert f"/data-connections/new?kind={kind}" in page


@pytest.mark.parametrize("kind", sorted(CASES))
def test_every_kind_round_trips(client, mem_keyring, kind):
    fields, expect = CASES[kind]
    r = client.get(f"/data-connections/new?kind={kind}")
    assert r.status_code == 200 and 'name="kind" value="' + kind + '"' in r.text
    auth_name = dataconn.auth_field(kind)
    data = {"csrf": TOKEN, "name": "x", "kind": kind}
    data |= {(auth_name if k == "auth" else k): v for k, v in fields.items()}
    r = client.post("/data-connections/save", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text[-1500:]
    c = get_data_connection("x")
    for attr, value in expect.items():
        assert getattr(c, attr) == value, attr
    text = data_connections_path().read_text()
    for secret in ("pw", "pp", "sv=1", "s3cr3t", "rt"):
        assert f": {secret}\n" not in text
    edit = client.get("/data-connections/x/edit").text
    if c.password or c.passphrase or c.refresh_token:
        assert "stored ✓" in edit
    # saving the edit form unchanged keeps the stored secrets
    values = dataconn.form_values(c)
    again = {"csrf": TOKEN, "name": "x", "editing": "x", **values}
    again = {k: ("" if v is None else v) for k, v in again.items() if not isinstance(v, bool)}
    r = client.post("/data-connections/save", data=again, follow_redirects=False)
    assert r.status_code == 303, r.text[-1500:]
    assert get_data_connection("x").model_dump() == c.model_dump()


def test_sftp_insecure_host_key_warns(client, mem_keyring):
    r = client.get("/data-connections/new?kind=sftp")
    assert "Accept any host key (unsafe)" in r.text and "Not safe outside a test lab" in r.text
    data = {"csrf": TOKEN, "name": "lab", "kind": "sftp", "host": "h", "user": "u",
            "auth": "agent", "host_key": "insecure"}  # fmt: skip
    r = client.post("/data-connections/save", data=data, follow_redirects=False)
    assert r.status_code == 303
    assert get_data_connection("lab").insecure_host_key is True
    assert "host key not checked" in client.get("/connections").text


def test_secret_references_and_errors(client, mem_keyring):
    base = {"csrf": TOKEN, "name": "db", "kind": "postgres", "host": "h", "user": "u"}
    data = {**base, "secret_ref": "env:PGPASS"}
    r = client.post("/data-connections/save", data=data, follow_redirects=False)
    assert r.status_code == 303
    assert get_data_connection("db").password == "env:PGPASS"
    bad = client.post("/data-connections/save", data={**base, "name": "db2", "secret_ref": "plain"})
    assert bad.status_code == 400 and "keychain:service/name or env:NAME" in bad.text
    missing = client.post("/data-connections/save", data={**base, "name": "db3"})
    assert missing.status_code == 400 and "needs" in missing.text and "password" in missing.text


def test_a_value_typed_next_to_a_keychain_reference_is_saved_there(client, mem_keyring):
    base = {
        "csrf": TOKEN,
        "name": "api",
        "kind": "http",
        "base_url": "https://api.contoso.com/",
        "http_auth": "api_key_basic",
        "secret": "k-123",
    }
    r = client.post(
        "/data-connections/save",
        data={**base, "secret_ref": "keychain:svc/api-key"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert get_data_connection("api").password == "keychain:svc/api-key"
    assert mem_keyring.data[("svc", "api-key")] == "k-123"
    env = client.post(
        "/data-connections/save", data={**base, "name": "api2", "secret_ref": "env:K"}
    )
    assert env.status_code == 400 and "clear the reference" in env.text


def test_test_duplicate_and_delete(client, mem_keyring, monkeypatch):
    save_data_connections({"box": DataConnection(kind="sftp", host="h", user="u", auth="agent")})

    async def fake(name, **kw):
        return "SFTP: 3 file(s) in sftp://h/"

    monkeypatch.setattr("d365tool.connectors.datacon.test_data_connection", fake)
    r = client.post("/data-connections/box/test", headers=H)
    assert "msg ok" in r.text and "3 file(s)" in r.text and "data-toast" in r.text
    assert 'title="SFTP: 3 file(s) in sftp://h/"' in client.get("/connections").text
    assert client.post("/data-connections/box/duplicate").status_code == 403
    r = client.post("/data-connections/box/duplicate", headers=HX)
    assert r.headers["HX-Redirect"] == "/data-connections/box-copy/edit"
    assert set(load_data_connections()) == {"box", "box-copy"}
    client.post("/data-connections/box-copy/delete", headers=HX)
    assert set(load_data_connections()) == {"box"}

    async def boom(name, **kw):
        raise RuntimeError("Authentication failed")

    monkeypatch.setattr("d365tool.connectors.datacon.test_data_connection", boom)
    r = client.post("/data-connections/box/test", headers=H)
    assert "msg err" in r.text and "Authentication failed" in r.text
