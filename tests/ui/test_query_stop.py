from __future__ import annotations

import asyncio
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from conftest import BASE, TOKEN
from engine.fixtures import ENTITY_LIST, mock_contact_metadata

from d365tool.store import open_store

H = {"X-CSRF-Token": TOKEN}
SQL = "SELECT fullname FROM contact"


@pytest.fixture
def world(offline):
    offline.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    mock_contact_metadata(offline, BASE)
    return offline


def slow_pages(world, delay: float = 0.15, pages: int | None = None):
    """Contacts in pages of three, `delay` seconds each; endless unless `pages` is set."""
    calls: list[int] = []

    async def page(request: httpx.Request) -> httpx.Response:
        calls.append(len(calls) + 1)
        await asyncio.sleep(delay)
        n = len(calls)
        rows = [{"fullname": f"P{n}-{i}"} for i in range(3)]
        more = pages is None or n < pages
        return httpx.Response(
            200, json={"value": rows, "@Microsoft.Dynamics.CRM.morerecords": more}
        )

    world.get(url__startswith=BASE + "contacts").mock(side_effect=page)
    return calls


def task_id(html: str) -> str:
    m = re.search(r'data-task="([0-9a-f]+)"', html)
    assert m, html[:500]
    return m.group(1)


def poll(client, tid: str, until, timeout: float = 10) -> str:
    end = time.time() + timeout
    while time.time() < end:
        r = client.get(f"/query/task/{tid}")
        assert r.status_code == 200
        if until(r.text):
            return r.text
        time.sleep(0.05)
    raise AssertionError("timed out")


def start(client) -> str:
    r = client.post(
        "/query/run", data={"csrf": TOKEN, "profile": "dev", "sql": SQL, "background": "1"}
    )
    assert r.status_code == 200 and "qrunning" in r.text and 'hx-trigger="every 1s"' in r.text
    return task_id(r.text)


def test_stop_cancels_server_side_and_keeps_partial_rows(client, world):
    calls = slow_pages(world)
    tid = start(client)
    poll(client, tid, lambda t: re.search(r'data-status="[^"]* rows"', t) is not None)
    assert client.post(f"/query/cancel/{tid}").status_code == 403
    assert client.post(f"/query/cancel/{tid}", data={"csrf": "nope"}).status_code == 403
    r = client.post(f"/query/cancel/{tid}", headers=H)
    assert r.status_code == 200
    m = re.search(r"Query stopped after (\d+) rows", r.text)
    assert m and int(m.group(1)) >= 3 and "partial" in r.text and "P1-0" in r.text
    assert "data-toast" in r.text and "qrunning" not in r.text
    sent = len(calls)
    time.sleep(0.6)
    assert len(calls) == sent  # no further page requests after the stop
    again = client.post(f"/query/cancel/{tid}", headers=H)  # double-cancel is harmless
    assert again.status_code == 200 and "Query stopped after" in again.text
    assert client.post("/query/cancel/deadbeef", headers=H).status_code == 404
    with open_store("dev") as s:
        assert any(r["kind"] == "query" and r["status"] == "cancelled" for r in s.list_runs())


def test_background_run_finishes(client, world):
    slow_pages(world, delay=0.01, pages=2)
    tid = start(client)
    t = poll(client, tid, lambda t: "every 1s" not in t)
    assert "P1-0" in t and "P2-2" in t and "6 rows" in t and "partial" not in t


def test_background_run_errors_are_shown(client, world):
    world.get(url__startswith=BASE + "contacts").respond(
        400, json={"error": {"code": "0x1", "message": "bad fetch"}}
    )
    tid = start(client)
    t = poll(client, tid, lambda t: "every 1s" not in t)
    assert "msg err" in t and "bad fetch" in t


def test_background_needs_the_token(client, world):
    data = {"profile": "dev", "sql": SQL, "background": "1"}
    assert client.post("/query/run", data=data).status_code == 403


def test_idle_queries_are_cancelled(client, world):
    calls = slow_pages(world, delay=0.05)
    client.app.state.ui.query_tasks.idle_seconds = 0.3
    tid = start(client)
    t = client.app.state.ui.query_tasks.get(tid)
    client.app.state.ui.query_tasks.idle_seconds = 0.3
    t.last_seen -= 1
    t.wait(5)
    assert t.status == "stopped" and "stopped asking" in t.stop_reason
    sent = len(calls)
    time.sleep(0.3)
    assert len(calls) == sent


def test_fetch_paging_through_the_background_run(client, world):
    route = world.get(url__startswith=BASE + "contacts").respond(
        json={
            "value": [{"contactid": "c51", "fullname": "Page Two"}],
            "@Microsoft.Dynamics.CRM.morerecords": True,
            "@Microsoft.Dynamics.CRM.totalrecordcount": 120,
        }
    )
    xml = '<fetch><entity name="contact"><attribute name="fullname" /></entity></fetch>'
    data = {
        "csrf": TOKEN,
        "profile": "dev",
        "fetchxml": xml,
        "page": "2",
        "count": "50",
        "background": "1",
    }
    r = client.post("/fetch/run", data=data)
    assert r.status_code == 200 and "qrunning" in r.text
    t = poll(client, task_id(r.text), lambda t: "every 1s" not in t)
    q = parse_qs(urlparse(str(route.calls.last.request.url)).query)
    root = ET.fromstring(q["fetchXml"][0])
    assert (root.get("page"), root.get("count")) == ("2", "50")
    assert "Page Two" in t and "Rows 51-51 of 120" in t
    assert 'data-fetch-page="3"' in t and 'data-fetch-page="1"' in t
    # without the background flag the page comes back directly, as before
    direct = client.post("/fetch/run", data={**data, "background": "", "page": "3"})
    assert "Rows 101-101 of 120" in direct.text
