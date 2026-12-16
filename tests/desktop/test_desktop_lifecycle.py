"""Desktop lifecycle: one running copy, startup failures, the engine watchdog, quitting
with runs going, and errors that must reach the log."""

from __future__ import annotations

import asyncio
import logging
import logging.handlers
import os
import sys
import threading
import types
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from d365tool.config import store_path
from d365tool.desktop import app as desktop_app
from d365tool.desktop import desktop_dir, lifecycle, native
from d365tool.desktop.server import ServerThread, http_get
from d365tool.store import SCHEMA_VERSION, Store


class Window:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append((name, *a))


def _tiny_app():
    return Starlette(routes=[Route("/static/app.css", lambda r: PlainTextResponse("ok"))])


@pytest.fixture
def messages(monkeypatch):
    shown = []
    monkeypatch.setattr(native, "show_message", lambda *a, **k: shown.append(a))
    return shown


# one running copy


def test_instance_lock_is_exclusive_and_released(tmp_path):
    a, b = lifecycle.InstanceLock(tmp_path), lifecycle.InstanceLock(tmp_path)
    assert a.acquire()
    assert not b.acquire()
    a.publish("http://127.0.0.1:1234/")
    info = b.read_info()
    assert info["url"] == "http://127.0.0.1:1234/" and info["pid"] == os.getpid()
    assert info["secret"] == a.secret
    a.release()
    assert not a.info_path.exists()
    assert b.acquire()
    b.release()


def test_second_launch_brings_the_running_window_forward(tmp_path):
    activated = threading.Event()
    lock = lifecycle.InstanceLock(tmp_path)
    assert lock.acquire()
    asgi = lifecycle.DesktopASGI(_tiny_app(), lock.secret, activated.set)
    server = ServerThread(asgi).start()
    try:
        server.wait_ready(timeout=10)
        lock.publish(server.url)
        assert lifecycle.activate_running(lifecycle.InstanceLock(tmp_path).read_info())
        assert activated.wait(5)
        assert not lifecycle.activate_running({"url": server.url, "secret": "wrong"})
        assert http_get(server.url + "static/app.css")[0] == 200
    finally:
        server.stop()
        lock.release()
    assert not lifecycle.activate_running({"url": server.url, "secret": lock.secret}, 0.5)
    assert not lifecycle.activate_running(None)


def test_run_hands_over_to_the_open_copy(monkeypatch, messages):
    holder = lifecycle.InstanceLock(desktop_dir())
    assert holder.acquire()
    seen = []
    monkeypatch.setattr(lifecycle, "activate_running", lambda info: seen.append(info) or True)
    started = []
    monkeypatch.setattr(desktop_app.DesktopApp, "run", lambda self: started.append(1))
    try:
        holder.publish("http://127.0.0.1:9/")
        assert desktop_app.run() == 0
        assert seen and seen[0]["url"] == "http://127.0.0.1:9/"
        assert started == [] and messages == []
        monkeypatch.setattr(lifecycle, "activate_running", lambda info: False)
        assert desktop_app.run() == 0
        assert started == [] and "already open" in messages[-1][1]
    finally:
        holder.release()
    assert desktop_app.run() == 0 and started == [1]


# startup failures


def test_startup_failure_is_shown_in_a_dialog_and_logged(monkeypatch, messages):
    def boom(self):
        raise lifecycle.StartupError("The app window could not open (no display).")

    monkeypatch.setattr(desktop_app.DesktopApp, "run", boom)
    assert desktop_app.run() == 1
    title, text = messages[-1][:2]
    assert "could not open" in text and "desktop.log" in text
    log_file = desktop_app.log_path()
    assert log_file is not None and "startup failed" in log_file.read_text(encoding="utf-8")
    assert lifecycle.InstanceLock(desktop_dir()).acquire()  # the lock was released


def test_unexpected_startup_crash_is_shown_too(monkeypatch, messages):
    monkeypatch.setattr(
        desktop_app.DesktopApp, "run", lambda self: (_ for _ in ()).throw(KeyError("x"))
    )
    assert desktop_app.run() == 1
    assert "could not start" in messages[-1][1]


def test_port_bind_failure_is_explained(monkeypatch, tmp_path):
    def no_port(app):
        raise OSError(48, "Address already in use")

    monkeypatch.setattr(desktop_app, "ServerThread", no_port)
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    d.asgi = _tiny_app()
    with pytest.raises(lifecycle.StartupError) as ei:
        d.start_server()
    assert "no port is free" in str(ei.value)


def test_server_thread_crash_at_startup_is_explained(monkeypatch, tmp_path):
    class Dies(ServerThread):
        def _run(self):
            self.error = RuntimeError("engine exploded")

    monkeypatch.setattr(desktop_app, "ServerThread", Dies)
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    d.asgi = _tiny_app()
    with pytest.raises(lifecycle.StartupError) as ei:
        d.start_server()
    assert "engine exploded" in str(ei.value)


def test_missing_window_component_is_explained(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "webview", None)
    with pytest.raises(lifecycle.StartupError) as ei:
        desktop_app.DesktopApp(jobs_dir=tmp_path).run()
    assert "window component" in str(ei.value) and "d365 ui" in str(ei.value)


def test_window_start_failure_is_explained(monkeypatch, tmp_path):
    mod = types.ModuleType("webview")
    mod.settings = {}
    mod.screens = []

    class Ev:
        def __iadd__(self, fn):
            return self

    def create_window(*a, **k):
        return SimpleNamespace(
            events=SimpleNamespace(
                **{
                    n: Ev()
                    for n in (
                        "loaded",
                        "closing",
                        "closed",
                        "resized",
                        "moved",
                        "maximized",
                        "restored",
                    )
                }
            )
        )

    def start(*a, **k):
        raise RuntimeError("WebView2 failed to initialise")

    mod.create_window = create_window
    mod.start = start
    monkeypatch.setitem(sys.modules, "webview", mod)
    monkeypatch.setattr(desktop_app.DesktopApp, "menus", lambda self: [])
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    with pytest.raises(lifecycle.StartupError) as ei:
        d.run()
    assert "could not open" in str(ei.value) and "WebView2 failed" in str(ei.value)
    assert not d.server.alive


# a store saved by a newer version, at startup


def test_newer_store_is_found_at_startup_without_touching_it(messages, tmp_path):
    path = store_path("dev")
    with Store(path) as s:
        s.conn.execute("UPDATE schema_version SET version=?", (SCHEMA_VERSION + 1,))
    before = path.read_bytes()
    problems = lifecycle.check_stores()
    assert len(problems) == 1 and "newer version" in str(problems[0])
    assert path.read_bytes() == before
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    d.window = Window()
    d.startup_problems = problems
    d.show_startup_problems()
    assert "newer version of D365 Data Tools" in messages[-1][1]
    assert "untouched" in messages[-1][1]


# the engine stopping


def test_watchdog_shows_restart_page_and_restart_works(tmp_path):
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    d.asgi = _tiny_app()
    d.window = Window()
    d.server = d.start_server()
    first = d.server
    assert not d.check_engine()
    first.server.should_exit = True  # ends without stop(): looks like a crash
    first.thread.join(10)
    assert first.crashed
    assert d.check_engine()
    name, html = d.window.calls[-1][:2]
    assert name == "load_html" and "engine stopped" in html and "restart_engine" in html
    d.restart_engine()
    try:
        assert d.server is not first and d.server.alive
        assert d.window.calls[-1] == ("load_url", d.server.url)
        assert http_get(d.server.url + "static/app.css")[0] == 200
    finally:
        d._quitting = True
        d.server.stop()
    assert not d.server.crashed


def test_watchdog_ignores_a_requested_stop(tmp_path):
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    d.asgi = _tiny_app()
    d.window = Window()
    d.server = d.start_server()
    d.server.stop()
    assert not d.server.crashed and not d.check_engine()


# quitting with runs going


def test_quitting_marks_runs_interrupted_and_resumable(tmp_path):
    from d365tool.jobs.control import StoreRunControl
    from d365tool.ui.runview import RESUMABLE_STATUS

    path = str(tmp_path / "dev.sqlite")
    with Store(path) as s:
        ctl = StoreRunControl.start(s, "job", "people", heartbeat=False)
        rid = ctl.run_id
    left = lifecycle.stop_runs(grace=0.2, live=[(path, rid)])
    assert left == [(path, rid)]
    with Store(path) as s:
        assert s.control_get(rid)["state"] == "interrupted"
        assert s.get_run(rid)["status"] in RESUMABLE_STATUS
        assert any("app was closed" in (e["message"] or "") for e in s.run_events(rid))
    from d365tool.jobs import control

    control._LIVE.discard((path, rid))


def test_quitting_leaves_runs_that_stopped_by_themselves(tmp_path):
    from d365tool.jobs.control import StoreRunControl
    from d365tool.jobs.execution import RunState

    path = str(tmp_path / "dev.sqlite")
    with Store(path) as s:
        ctl = StoreRunControl.start(s, "job", "people", heartbeat=False)
        ctl.finish(RunState.SUCCEEDED)
        rid = ctl.run_id
    assert lifecycle.stop_runs(grace=0.1, live=[(path, rid)]) == []
    with Store(path) as s:
        assert s.control_get(rid)["state"] == "succeeded"


def test_shutdown_stops_runs_before_the_server(monkeypatch, tmp_path):
    order = []
    monkeypatch.setattr(lifecycle, "stop_runs", lambda: order.append("runs"))
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    d.server = SimpleNamespace(stop=lambda: order.append("server"))
    d.shutdown()
    assert order == ["runs", "server"] and d._quitting


# nothing vanishes


def test_uncaught_thread_exceptions_are_logged(caplog, monkeypatch):
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    monkeypatch.setattr(sys, "excepthook", lambda *a: None)
    lifecycle.install_exception_hooks()
    with caplog.at_level(logging.ERROR, logger="d365tool.desktop"):
        t = threading.Thread(target=lambda: 1 / 0, name="worker-x")
        t.start()
        t.join()
        sys.excepthook(ValueError, ValueError("main thread"), None)
    msgs = [r.getMessage() for r in caplog.records]
    assert any("worker-x" in m for m in msgs)
    rec = next(r for r in caplog.records if "worker-x" in r.getMessage())
    assert rec.exc_info[0] is ZeroDivisionError
    assert any(r.levelno == logging.CRITICAL for r in caplog.records)


def test_server_loop_errors_are_logged(caplog):
    seen = []
    asgi = lifecycle.DesktopASGI(_tiny_app(), "s", lambda: None)

    async def go():
        async def receive():
            return {"type": "http.request"}

        async def send(m):
            seen.append(m)

        await asgi({"type": "http", "path": "/nope", "method": "GET", "headers": []}, receive, send)
        loop = asyncio.get_running_loop()
        with caplog.at_level(logging.ERROR, logger="d365tool.desktop"):
            loop.call_exception_handler(
                {"message": "Task exception was never retrieved", "exception": OSError("x")}
            )

    asyncio.run(go())
    assert any("Task exception" in r.getMessage() for r in caplog.records)


def test_log_is_size_capped_and_set_up_once(tmp_path):
    root = logging.getLogger()
    before = list(root.handlers)
    path = tmp_path / "desktop.log"
    try:
        desktop_app.setup_logging(path)
        desktop_app.setup_logging(path)
        mine = [h for h in root.handlers if getattr(h, "baseFilename", "") == str(path.resolve())]
        assert len(mine) == 1
        h = mine[0]
        assert isinstance(h, logging.handlers.RotatingFileHandler)
        assert h.maxBytes == desktop_app.LOG_MAX_BYTES and h.backupCount == desktop_app.LOG_BACKUPS
    finally:
        for h in list(root.handlers):
            if h not in before:
                root.removeHandler(h)
                h.close()


def test_restart_bridge_call():
    from d365tool.desktop.bridge import Api

    calls = []
    assert Api(ask_save_path=lambda n: None).restart_engine() is False
    assert Api(
        ask_save_path=lambda n: None, on_restart_engine=lambda: calls.append(1)
    ).restart_engine()
    assert calls == [1]


@pytest.fixture(autouse=True)
def _restore_global_hooks(monkeypatch):
    """`run()` installs process-wide logging and exception hooks; undo them per test."""
    monkeypatch.setattr(lifecycle, "_hooks_installed", False)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    root = logging.getLogger()
    before = list(root.handlers)
    level = root.level
    yield
    for h in list(root.handlers):
        if h not in before:
            root.removeHandler(h)
            h.close()
    root.setLevel(level)
