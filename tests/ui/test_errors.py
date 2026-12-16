"""App-wide error handling: friendly pages and toasts, never a traceback in the browser."""

from __future__ import annotations

import logging
import re
import sqlite3

import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.responses import HTMLResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from d365tool.config import store_path
from d365tool.store import SCHEMA_VERSION, Store, StoreLocked, notices
from d365tool.store.errors import RELEASES_URL
from d365tool.ui import errors

HX = {"HX-Request": "true"}


@pytest.fixture(autouse=True)
def _fresh_notices():
    notices.reset()
    yield
    notices.reset()


def _boom(request):
    raise ValueError("secret internals /Users/someone/.d365tool")


def _locked(request):
    raise StoreLocked("/data/dev.sqlite")


def _missing(request):
    raise HTTPException(404, "No run 42")


def _page(request):
    return HTMLResponse("<!doctype html><html><body><main>hi</main></body></html>")


@pytest.fixture
def small():
    app = Starlette(
        routes=[
            Route("/boom", _boom, methods=["GET", "POST"]),
            Route("/locked", _locked),
            Route("/missing", _missing),
            Route("/page", _page),
        ]
    )
    errors.install(app)
    return TestClient(app)


def test_unhandled_error_gives_a_friendly_page_with_an_id(small, caplog):
    with caplog.at_level(logging.ERROR, logger="d365tool.ui"):
        r = small.get("/boom")
    assert r.status_code == 500
    eid = r.headers[errors.ERROR_ID_HEADER]
    assert re.fullmatch(r"[0-9A-F]{8}", eid)
    assert "Something went wrong" in r.text and eid in r.text and "log" in r.text
    assert "Traceback" not in r.text and "secret internals" not in r.text
    rec = next(x for x in caplog.records if eid in x.getMessage())
    assert rec.exc_info and rec.exc_info[0] is ValueError
    assert "/boom" in rec.getMessage()


def test_unhandled_error_in_htmx_request_is_a_toast(small):
    r = small.post("/boom", headers=HX)
    assert r.status_code == 200
    assert r.headers["HX-Retarget"] == errors.TOAST_TARGET
    assert r.headers["HX-Reswap"] == "beforeend"
    eid = r.headers[errors.ERROR_ID_HEADER]
    assert "data-toast" in r.text and 'data-toast-kind="err"' in r.text and eid in r.text
    assert "<html" not in r.text and "secret internals" not in r.text


def test_store_errors_are_worded_for_the_user(small):
    r = small.get("/locked")
    assert r.status_code == 503 and "busy" in r.text and "another D365 Data Tools" in r.text
    assert errors.ERROR_ID_HEADER not in r.headers
    t = small.get("/locked", headers=HX)
    assert t.status_code == 200 and "busy" in t.text and "data-toast" in t.text


def test_http_exception_keeps_status_and_message(small):
    r = small.get("/missing")
    assert r.status_code == 404 and "No run 42" in r.text


def test_log_file_is_named_when_logging_to_a_file(small, tmp_path):
    h = logging.FileHandler(tmp_path / "desktop.log", encoding="utf-8")
    logging.getLogger().addHandler(h)
    try:
        r = small.get("/boom")
    finally:
        logging.getLogger().removeHandler(h)
        h.close()
    assert "desktop.log" in r.text
    assert r.headers[errors.ERROR_ID_HEADER] in (tmp_path / "desktop.log").read_text(
        encoding="utf-8"
    )


def test_notices_show_once_on_the_next_full_page(small):
    notices.add("k1", "The data file dev.sqlite was damaged & moved aside.")
    assert "damaged" not in small.get("/page", headers=HX).text  # not in fragments
    r = small.get("/page")
    assert r.status_code == 200
    body = r.text
    assert "damaged &amp; moved aside" in body and "data-toast" in body
    assert body.index("data-toast") < body.index("</body>")
    assert int(r.headers["content-length"]) == len(r.content)
    assert "data-toast" not in small.get("/page").text


# the real app


def test_store_saved_by_newer_version_shows_a_full_page(client):
    path = store_path("dev")
    with Store(path) as s:
        s.conn.execute("UPDATE schema_version SET version=?", (SCHEMA_VERSION + 2,))
        s.kv_set("app.newest_version", "9.0.0")
    r = client.get("/?profile=dev")
    assert r.status_code == 409
    assert "This data was saved by a newer version of D365 Data Tools" in r.text
    assert f"store v{SCHEMA_VERSION + 2}" in r.text and "9.0.0" in r.text
    assert RELEASES_URL in r.text and "untouched" in r.text
    assert "Traceback" not in r.text and "RuntimeError" not in r.text
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == (
        SCHEMA_VERSION + 2
    )
    conn.close()


def test_unexpected_error_in_a_real_page(client, monkeypatch):
    def broken(name):
        raise KeyError("boom")

    monkeypatch.setattr("d365tool.ui.shell.open_store", broken)
    r = client.get("/?profile=dev")
    assert r.status_code == 500 and errors.ERROR_ID_HEADER in r.headers
    assert "KeyError" not in r.text


def test_damaged_store_notice_appears_in_the_app(client):
    path = store_path("dev")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a database" * 100)
    r = client.get("/?profile=dev")
    assert r.status_code == 200
    assert "was damaged" in r.text and "data-toast" in r.text
    assert "was damaged" not in client.get("/?profile=dev").text
