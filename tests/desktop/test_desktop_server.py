from __future__ import annotations

import io
import socket
from types import SimpleNamespace

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from d365tool.desktop.app import build_ui_app, smoke_test
from d365tool.desktop.server import ServerThread, bind_free_port, free_port, http_get, running_jobs


def test_free_port_is_bindable():
    port = free_port()
    assert 1024 < port < 65536
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


def test_bound_sockets_get_distinct_ports():
    a, b = bind_free_port(), bind_free_port()
    try:
        assert a.getsockname()[1] != b.getsockname()[1]
    finally:
        a.close()
        b.close()


def test_server_thread_serves_and_stops():
    app = Starlette(routes=[Route("/static/app.css", lambda r: PlainTextResponse("ok"))])
    server = ServerThread(app).start()
    try:
        server.wait_ready(timeout=10)
        assert http_get(server.url + "static/app.css") == (200, b"ok")
        assert server.url.startswith("http://127.0.0.1:")
    finally:
        server.stop()
    assert not server.alive


def test_real_ui_app_on_random_port(tmp_path):
    app = build_ui_app(tmp_path / "jobs")
    server = ServerThread(app).start()
    try:
        server.wait_ready(timeout=15)
        status, body = http_get(server.url + "static/app.css")
        assert status == 200 and body
        status, _ = http_get(server.url + "runs")
        assert status < 500
        assert running_jobs(app) == 0
    finally:
        server.stop()
    assert not server.alive


def test_smoke_test_reports(monkeypatch):
    out = io.StringIO()
    code = smoke_test(out=out)
    line = out.getvalue()
    assert "/connections -> " in line
    assert code == (0 if line.startswith("OK") else 1)


def test_running_jobs_counts_unfinished_tasks():
    tasks = {"a": SimpleNamespace(done=False), "b": SimpleNamespace(done=True)}
    app = SimpleNamespace(
        state=SimpleNamespace(designer=SimpleNamespace(tasks=SimpleNamespace(_tasks=tasks)))
    )
    assert running_jobs(app) == 1
    assert running_jobs(SimpleNamespace()) == 0
