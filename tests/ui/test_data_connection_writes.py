"""The writes switch of a data connection: off by default, on only after typing its name,
and shown where jobs and flows would send through it."""

from __future__ import annotations

from conftest import TOKEN

from d365tool.config import DataConnection, load_data_connections, save_data_connections

HX = {"X-CSRF-Token": TOKEN, "HX-Request": "true"}


def _api(allow_writes: bool = False) -> None:
    save_data_connections(
        {
            "contoso-api": DataConnection(
                kind="http", base_url="https://api.contoso.com/v1/", allow_writes=allow_writes
            )
        }
    )


def _writes() -> bool:
    return load_data_connections()["contoso-api"].allow_writes


def test_the_switch_needs_the_name_to_turn_writes_on(client):
    _api()
    page = client.get("/connections").text
    assert "/data-connections/contoso-api/writes/confirm" in page
    assert "Writes off · read-only" in page
    r = client.get("/data-connections/contoso-api/writes/confirm")
    assert "Type <strong>contoso-api</strong> to confirm" in r.text
    assert 'hx-post="/data-connections/contoso-api/writes"' in r.text
    r = client.post(
        "/data-connections/contoso-api/writes",
        data={"csrf": TOKEN, "state": "on", "confirm_name": "contoso"},
    )
    assert "doesn&#39;t match" in r.text and _writes() is False
    r = client.post(
        "/data-connections/contoso-api/writes",
        data={"csrf": TOKEN, "state": "on", "confirm_name": "contoso-api"},
        headers={"HX-Request": "true"},
    )
    assert r.headers["HX-Redirect"] == "/connections#data" and _writes() is True
    assert 'hx-post="/data-connections/contoso-api/writes"' in client.get("/connections").text
    r = client.post(
        "/data-connections/contoso-api/writes",
        data={"csrf": TOKEN, "state": "off", "next": "/data-connections/contoso-api/edit"},
        headers={"HX-Request": "true"},
    )
    assert r.headers["HX-Redirect"] == "/data-connections/contoso-api/edit"
    assert _writes() is False


def test_the_page_showing_the_switch_reloads_after_it_changes(client):
    _api()
    on_page = {"HX-Request": "true", "HX-Current-URL": "http://testserver/connections"}
    r = client.post(
        "/data-connections/contoso-api/writes",
        data={"csrf": TOKEN, "state": "on", "confirm_name": "contoso-api"},
        headers=on_page,
    )
    assert r.headers.get("HX-Refresh") == "true" and "HX-Redirect" not in r.headers
    assert _writes() is True
    edit = {**on_page, "HX-Current-URL": "http://testserver/data-connections/contoso-api/edit"}
    r = client.post(
        "/data-connections/contoso-api/writes",
        data={"csrf": TOKEN, "state": "off", "next": "/data-connections/contoso-api/edit"},
        headers=edit,
    )
    assert r.headers.get("HX-Refresh") == "true" and _writes() is False


def test_the_switch_needs_csrf_and_a_known_connection(client):
    _api()
    r = client.post(
        "/data-connections/contoso-api/writes", data={"state": "on", "confirm_name": "contoso-api"}
    )
    assert r.status_code == 403 and _writes() is False
    r = client.post("/data-connections/nope/writes", data={"csrf": TOKEN, "state": "off"})
    assert r.status_code == 404


def test_editing_keeps_the_switch_and_a_copy_starts_read_only(client):
    _api(allow_writes=True)
    assert "Writes on" in client.get("/data-connections/contoso-api/edit").text
    data = {
        "csrf": TOKEN,
        "name": "contoso-api",
        "editing": "contoso-api",
        "kind": "http",
        "base_url": "https://api.contoso.com/v2/",
        "http_auth": "none",
    }
    r = client.post("/data-connections/save", data=data, follow_redirects=False)
    assert r.status_code == 303
    c = load_data_connections()["contoso-api"]
    assert c.base_url == "https://api.contoso.com/v2/" and c.allow_writes is True
    client.post("/data-connections/contoso-api/duplicate", headers=HX)
    assert load_data_connections()["contoso-api-copy"].allow_writes is False


JOB = """job: send
profile: dev
sources:
  orders: {type: csv, path: orders.csv}
destinations:
  - {type: http, name: sent, from: orders, connection: contoso-api, url: orders}
"""


def test_the_designer_shows_a_destination_on_a_read_only_connection(client, jobs_dir):
    _api()
    (jobs_dir / "send.yaml").write_text(JOB, encoding="utf-8")
    page = client.get("/jobs/edit?job=send.yaml&profile=dev").text
    assert "data-conn-note" in page and "contoso-api&#39; is read-only" in page
    assert ">read-only</text>" in page
    _api(allow_writes=True)
    assert "data-conn-note" not in client.get("/jobs/edit?job=send.yaml&profile=dev").text


def test_the_flow_designer_shows_a_task_on_a_read_only_connection(client, jobs_dir):
    _api()
    (jobs_dir / "push.flow.yaml").write_text(
        "flow: push\ntasks:\n"
        "  - {name: post, type: http, method: POST, connection: contoso-api, url: load}\n",
        encoding="utf-8",
    )
    page = client.get("/flows/edit?flow=push.flow.yaml").text
    assert "data-conn-note" in page and "read-only connection" in page
    _api(allow_writes=True)
    assert "data-conn-note" not in client.get("/flows/edit?flow=push.flow.yaml").text
