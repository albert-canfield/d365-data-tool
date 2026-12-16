"""The UI's event loop stays free: slow work runs in threads, slow services time out, and
slow or stuck requests are logged."""

from __future__ import annotations

import asyncio
import logging
import threading
import time

import httpx
import pytest
from conftest import BASE, TOKEN
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from d365tool.ui import cloud, limits, timing
from d365tool.ui.workspace import Workspace

JOB = "job: contoso-load\nprofile: dev\nsources: {}\nsteps: []\ndestinations: []\n"


def _app(*routes: Route) -> Starlette:
    return Starlette(routes=list(routes), middleware=[Middleware(timing.RequestTiming)])


# timing log and watchdog


def test_requests_are_timed_and_slow_ones_warned(caplog, monkeypatch):
    async def fast(request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    async def slow(request: Request) -> PlainTextResponse:
        await asyncio.sleep(0.15)
        return PlainTextResponse("ok")

    monkeypatch.setattr(timing, "SLOW_SECONDS", 0.1)
    app = Starlette(
        routes=[Route("/fast", fast), Route("/slow", slow)],
        middleware=[Middleware(timing.RequestTiming, slow=0.1)],
    )
    caplog.set_level(logging.DEBUG, logger="d365tool.ui.timing")
    c = TestClient(app)
    assert c.get("/fast").status_code == 200
    assert c.get("/slow").status_code == 200
    msgs = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("GET /fast 200") for m in msgs)
    assert any("slow request: GET /slow took" in m and "status 200" in m for m in msgs)
    assert not any("slow request: GET /fast" in m for m in msgs)


def test_the_watchdog_reports_a_blocked_loop_with_its_stack(caplog, monkeypatch):
    monkeypatch.setattr(timing, "BLOCKED_SECONDS", 0.2)
    monkeypatch.setattr(timing, "HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(timing, "WATCHDOG", timing.LoopWatchdog())

    async def blocking_handler(request: Request) -> PlainTextResponse:
        time.sleep(0.7)  # what a synchronous read of a cloud-only file does
        return PlainTextResponse("ok")

    caplog.set_level(logging.WARNING, logger="d365tool.ui.timing")
    c = TestClient(_app(Route("/stuck", blocking_handler)))
    assert c.get("/stuck").status_code == 200
    for _ in range(40):
        if any("running again" in r.getMessage() for r in caplog.records):
            break
        time.sleep(0.05)
    msgs = [r.getMessage() for r in caplog.records]
    blocked = [m for m in msgs if "UI event loop blocked" in m]
    assert blocked, msgs
    assert "GET /stuck" in blocked[0] and "blocking_handler" in blocked[0]
    assert any("running again" in m for m in msgs)


def test_the_watchdog_is_quiet_for_awaiting_handlers(caplog, monkeypatch):
    monkeypatch.setattr(timing, "BLOCKED_SECONDS", 0.2)
    monkeypatch.setattr(timing, "HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(timing, "WATCHDOG", timing.LoopWatchdog())

    async def waiting(request: Request) -> PlainTextResponse:
        await asyncio.to_thread(time.sleep, 0.5)
        return PlainTextResponse("ok")

    caplog.set_level(logging.WARNING, logger="d365tool.ui.timing")
    c = TestClient(_app(Route("/wait", waiting)))
    assert c.get("/wait").status_code == 200
    assert not any("blocked" in r.getMessage() for r in caplog.records)


# time limits


def test_remote_gives_up_with_a_clear_message():
    async def go() -> None:
        await limits.remote(asyncio.sleep(5), "Dataverse", seconds=0.05)

    with pytest.raises(limits.RemoteTimeout, match="Dataverse did not answer within 0 s"):
        asyncio.run(go())


def test_pages_have_a_deadline():
    async def slow(request: Request) -> PlainTextResponse:
        await asyncio.sleep(2)
        return PlainTextResponse("late")

    async def post(request: Request) -> PlainTextResponse:
        await asyncio.sleep(0.1)
        return PlainTextResponse("done")

    routes = limits.page_deadline(
        [Route("/slow", slow), Route("/post", post, methods=["POST"])], seconds=0.05
    )
    c = TestClient(Starlette(routes=routes))
    r = c.get("/slow")
    assert r.status_code == 504 and "took longer than" in r.text
    r = c.get("/slow", headers={"HX-Request": "true"})
    assert r.status_code == 200 and 'class="msg err"' in r.text
    assert c.post("/post").text == "done"  # form posts are not cut off


def test_off_loop_runs_in_a_worker_and_times_out():
    def where() -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return True
        return False

    assert asyncio.run(cloud.off_loop(where)) is True

    async def go() -> None:
        await cloud.off_loop(time.sleep, 0.5, timeout=0.05)

    with pytest.raises(HTTPException) as e:
        asyncio.run(go())
    assert e.value.status_code == 504


def test_a_slow_environment_answers_with_a_message(client, offline, monkeypatch):
    async def never(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={"value": []})

    offline.get(url__startswith=BASE).mock(side_effect=never)
    monkeypatch.setattr(limits, "REMOTE_SECONDS", 0.1)
    t0 = time.monotonic()
    r = client.get("/explorer/entities", params={"profile": "dev"})
    assert time.monotonic() - t0 < 3
    assert r.status_code == 200
    assert "did not answer within" in r.text


# blocking work leaves the loop


def _record_thread(monkeypatch, obj, name: str) -> list[bool]:
    seen: list[bool] = []
    real = getattr(obj, name)

    def wrapped(*a, **kw):
        try:
            asyncio.get_running_loop()
            seen.append(False)
        except RuntimeError:
            seen.append(True)
        return real(*a, **kw)

    monkeypatch.setattr(obj, name, wrapped)
    return seen


def test_jobs_listing_runs_off_the_event_loop(client, jobs_dir, monkeypatch):
    (jobs_dir / "a.yaml").write_text(JOB, encoding="utf-8")
    seen = _record_thread(monkeypatch, Workspace, "jobs")
    assert client.get("/jobs").status_code == 200
    assert client.get("/").status_code == 200
    assert client.get("/api/nav/jobs").json()["jobs"][0]["name"] == "contoso-load"
    assert seen and all(seen), seen


def test_runs_pages_read_the_store_off_the_loop(client, monkeypatch):
    from d365tool.ui import app as app_mod
    from d365tool.ui import runview

    seen = _record_thread(monkeypatch, app_mod, "list_context")
    assert client.get("/runs", params={"profile": "dev"}).status_code == 200
    seen2 = _record_thread(monkeypatch, runview, "list_context")
    assert client.get("/runs/live", params={"profile": "dev"}).status_code == 200
    assert seen == [True] and seen2 == [True]


def test_stopping_a_query_does_not_hold_the_loop(client, monkeypatch):
    from d365tool.ui.querytasks import QueryTasks

    seen = _record_thread(monkeypatch, QueryTasks, "cancel")
    r = client.post("/query/cancel/nope", data={"csrf": TOKEN})
    assert r.status_code == 404
    assert seen == [True]


def test_the_ui_answers_while_a_file_read_is_stuck(client, jobs_dir, monkeypatch):
    """A listing stuck in a worker thread (as a cloud-only read would be) leaves other
    pages working."""
    (jobs_dir / "a.yaml").write_text(JOB, encoding="utf-8")
    release = threading.Event()
    real = Workspace.jobs

    def stuck(self, *a, **kw):
        release.wait(10)
        return real(self, *a, **kw)

    monkeypatch.setattr(Workspace, "jobs", stuck)
    with TestClient(client.app) as c:
        done: list[int] = []
        t = threading.Thread(target=lambda: done.append(c.get("/jobs").status_code))
        t.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        assert c.get("/help").status_code == 200
        assert time.monotonic() - t0 < 2
        assert not done
        release.set()
        t.join(10)
    assert done == [200]


def test_a_slow_ssis_scan_does_not_hold_up_the_jobs_page(client, monkeypatch):
    from d365tool.ui import designer

    monkeypatch.setattr(designer, "SSIS_PICKER_SECONDS", 0.1)
    ui = client.app.state.ui
    monkeypatch.setitem(ui.templates.env.globals, "ssis_picker", lambda: time.sleep(1) or {})
    with TestClient(client.app) as c:  # one event loop, as in the app
        t0 = time.monotonic()
        r = c.get("/jobs")
        took = time.monotonic() - t0
    assert r.status_code == 200 and "Import SSIS project" in r.text
    assert took < 0.9
