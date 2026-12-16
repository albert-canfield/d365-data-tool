from __future__ import annotations

import csv
import io

import respx
from conftest import BASE, TOKEN
from engine.fixtures import ENTITY_LIST, mock_contact_metadata

from d365tool.config import load_profiles
from d365tool.store import open_store

H = {"X-CSRF-Token": TOKEN}


def mock_world(mock) -> None:
    mock.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    mock_contact_metadata(mock, BASE)


def contacts_route(mock, n=3) -> None:
    mock.get(url__startswith=BASE + "contacts").respond(
        json={"value": [{"fullname": f"P{i}", "lastname": f"L{i}"} for i in range(n)]}
    )


def test_pages_render(client):
    for path in ("/connections", "/explorer", "/query", "/runs"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "D365 Data Tools" in r.text
    home = client.get("/", follow_redirects=False)
    assert home.status_code == 200
    assert "Current environment" in home.text and "Recent jobs" in home.text
    assert client.get("/static/htmx.min.js").status_code == 200


def test_help_about_has_trademark_note(client):
    r = client.get("/help")
    assert "independent open-source project" in r.text
    assert "not affiliated with, sponsored or endorsed by Microsoft" in r.text


def test_connections_hide_secrets(client):
    r = client.get("/connections")
    assert "org.crm.dynamics.com" in r.text and "read-only" in r.text
    for secret in ("supersecret", "keychain:d365tool", "client-xyz", "tenant-xyz"):
        assert secret not in r.text


def test_add_profile(client):
    data = {"csrf": TOKEN, "name": "uat", "url": "https://uat.crm.dynamics.com", "auth": "azcli"}
    r = client.post("/connections/add", data=data, follow_redirects=False)
    assert r.status_code == 303
    p = load_profiles()["uat"]
    assert p.url == "https://uat.crm.dynamics.com" and p.allow_writes is False
    bad = client.post("/connections/add", data={**data, "url": "nope"})
    assert bad.status_code == 400 and "https://" in bad.text
    dup = client.post("/connections/add", data=data)
    assert dup.status_code == 400 and "already exists" in dup.text


@respx.mock
def test_connection_test(client):
    respx.get(BASE + "WhoAmI").respond(
        json={"UserId": "u1", "BusinessUnitId": "b1", "OrganizationId": "o1"}
    )
    respx.get(BASE + "systemusers(u1)").respond(json={"fullname": "Ada Lovelace"})
    respx.get(BASE + "businessunits(b1)").respond(json={"name": "Root BU"})
    respx.get(BASE + "organizations(o1)").respond(json={"name": "Contoso"})
    r = client.post("/connections/dev/test", headers=H)
    assert "Ada Lovelace" in r.text and "Root BU" in r.text and "Contoso" in r.text


@respx.mock
def test_connection_test_error(client):
    respx.get(BASE + "WhoAmI").respond(401, json={"error": {"code": "x", "message": "denied"}})
    r = client.post("/connections/dev/test", headers=H)
    assert "denied" in r.text and "msg err" in r.text


@respx.mock
def test_explorer(client):
    mock_world(respx)
    lst = client.get("/explorer/entities?profile=dev")
    assert "contact" in lst.text and "account" in lst.text
    filtered = client.get("/explorer/entities?profile=dev&q=acc")
    assert "account" in filtered.text and ">Contact" not in filtered.text
    d = client.get("/explorer/entity/contact?profile=dev")
    assert d.status_code == 200
    assert "fullname" in d.text and "gendercode" in d.text and "Many-to-one" in d.text
    r = client.post("/explorer/entity/contact?profile=dev", headers=H)
    assert "Refresh metadata" in r.text
    r = client.post("/explorer/entities?profile=dev", headers=H)
    assert "refreshed" in r.text
    missing = client.get("/explorer/entity/nope?profile=dev")
    assert "msg err" in missing.text


@respx.mock
def test_explain(client):
    mock_world(respx)
    r = client.post(
        "/query/explain",
        data={"csrf": TOKEN, "profile": "dev", "sql": "SELECT fullname FROM contact"},
    )
    assert "&lt;fetch" in r.text and "contacts?" in r.text


@respx.mock
def test_query_errors(client):
    mock_world(respx)
    r = client.post("/query/explain", data={"csrf": TOKEN, "sql": "SELEC nonsense"})
    assert "msg err" in r.text
    r = client.post("/query/run", data={"csrf": TOKEN, "sql": "SELECT x FROM nosuch"})
    assert "msg err" in r.text
    r = client.post("/query/run", data={"csrf": TOKEN, "sql": " "})
    assert "Enter a SQL" in r.text
    respx.get(url__startswith=BASE + "contacts").respond(
        400, json={"error": {"code": "0x1", "message": "bad fetch"}}
    )
    r = client.post("/query/run", data={"csrf": TOKEN, "sql": "SELECT fullname FROM contact"})
    assert "bad fetch" in r.text


@respx.mock
def test_run_and_download(client):
    mock_world(respx)
    contacts_route(respx, 3)
    data = {"csrf": TOKEN, "profile": "dev", "sql": "SELECT fullname FROM contact"}
    r = client.post("/query/run", data=data)
    assert "P0" in r.text and "3 rows" in r.text
    d = client.post("/query/download?fmt=csv", data=data)
    assert d.headers["content-disposition"].startswith("attachment")
    rows = list(csv.reader(io.StringIO(d.content.decode("utf-8-sig"))))
    assert rows[0] == ["fullname"] and len(rows) == 4
    x = client.post("/query/download?fmt=xlsx", data=data)
    assert x.content[:2] == b"PK"
    assert client.post("/query/download?fmt=exe", data=data).status_code == 400
    with open_store("dev") as s:
        assert any(r["kind"] == "query" for r in s.list_runs())


def make_write_run(tmp_path) -> int:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "operations.csv").write_text("a,b\n1,2\n")
    (logs / "rejected.csv").write_text(
        "row,code,message\n" + "".join(f"{i},E,bad{i}\n" for i in range(60))
    )
    (tmp_path / "secret.txt").write_text("top secret")
    with open_store("dev") as s:
        rid = s.start_run("load", "contact")
        s.start_write_run(rid, "plan1", "dev", "contact", "create", str(logs), 1)
        s.commit_batch(rid, 0, [(0, "create", None, "id1", "ok", 204, None)])
        s.set_write_summary(rid, '{"counts": {"created": 1, "rejected": 60}, "requests": 1}')
        s.finish_run(rid, "ok", rows_read=61, rows_written=1, rows_failed=60)
    return rid


def test_runs(client, tmp_path):
    rid = make_write_run(tmp_path)
    lst = client.get("/runs?profile=dev")
    assert f"/runs/{rid}" in lst.text and "contact" in lst.text
    d = client.get(f"/runs/{rid}?profile=dev")
    assert d.status_code == 200
    assert "Operations (1)" in d.text and "Rejected rows (60)" in d.text and "bad0" in d.text
    assert "bad55" not in d.text
    assert "bad55" in client.get(f"/runs/{rid}?profile=dev&rej_page=2").text
    f = client.get(f"/runs/{rid}/files/rejected.csv?profile=dev")
    assert f.status_code == 200 and f.text.startswith("row,code")
    assert client.get("/runs/999?profile=dev").status_code == 404


def test_download_path_traversal(client, tmp_path):
    rid = make_write_run(tmp_path)
    for name in ("..%2Fsecret.txt", "..%5Csecret.txt", "secret.txt", "%2e%2e/secret.txt"):
        r = client.get(f"/runs/{rid}/files/{name}?profile=dev")
        assert r.status_code == 404 and "top secret" not in r.text
    (tmp_path / "logs" / "operations.csv").unlink()
    (tmp_path / "logs" / "operations.csv").symlink_to(tmp_path / "secret.txt")
    r = client.get(f"/runs/{rid}/files/operations.csv?profile=dev")
    assert r.status_code == 404


def test_post_requires_token(client):
    cases = [
        ("/connections/add", {"name": "x", "url": "https://x.crm.dynamics.com"}),
        ("/connections/dev/test", {}),
        ("/query/run", {"sql": "SELECT 1"}),
        ("/query/explain", {"sql": "SELECT 1"}),
        ("/query/download", {"sql": "SELECT 1"}),
        ("/explorer/entities?profile=dev", {}),
        ("/explorer/entity/contact?profile=dev", {}),
    ]
    for path, data in cases:
        assert client.post(path, data=data).status_code == 403, path
        assert client.post(path, data={**data, "csrf": "wrong"}).status_code == 403, path
    assert "x" not in load_profiles()


def test_rejects_foreign_host(client):
    assert client.get("/connections", headers={"host": "evil.example.com"}).status_code == 400
