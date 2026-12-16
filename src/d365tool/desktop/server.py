"""Run the UI server on a loopback port in a background thread."""

from __future__ import annotations

import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any

HOST = "127.0.0.1"


def bind_free_port(host: str = HOST) -> socket.socket:
    """A listening socket on a free port chosen by the OS (no race between pick and bind)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind((host, 0))
    sock.listen(128)
    return sock


def free_port(host: str = HOST) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


class ServerThread:
    """uvicorn serving an ASGI app from a daemon thread; `stop()` shuts it down gracefully."""

    def __init__(self, app: Any, host: str = HOST, log_config: dict | None = None) -> None:
        import uvicorn

        self.app = app
        self.host = host
        self._sock = bind_free_port(host)
        self.port: int = self._sock.getsockname()[1]
        config = uvicorn.Config(
            app,
            host=host,
            port=self.port,
            log_level="warning",
            lifespan="off",
            log_config=log_config,
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self._run, name="d365-ui-server", daemon=True)
        self.error: BaseException | None = None
        self.stopping = False

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    def _run(self) -> None:
        try:
            self.server.run(sockets=[self._sock])
        except BaseException as e:  # reported by wait_ready
            self.error = e

    def start(self) -> ServerThread:
        self.thread.start()
        return self

    def wait_ready(self, timeout: float = 20.0, path: str = "static/app.css") -> None:
        deadline = time.monotonic() + timeout
        last: Exception | None = None
        while time.monotonic() < deadline:
            if self.error is not None:
                raise RuntimeError(f"UI server failed to start: {self.error}") from self.error
            if not self.thread.is_alive():
                raise RuntimeError("UI server stopped while starting")
            if self.server.started:
                try:
                    status = http_get(self.url + path, timeout=2)[0]
                    if status < 500:
                        return
                except OSError as e:
                    last = e
            time.sleep(0.05)
        raise TimeoutError(f"UI server did not answer within {timeout:.0f}s ({last})")

    def stop(self, timeout: float = 10.0) -> None:
        self.stopping = True
        self.server.should_exit = True
        if self.thread.is_alive():
            self.thread.join(timeout)
        if not self.thread.is_alive():
            try:
                self._sock.close()
            except OSError:
                pass

    @property
    def alive(self) -> bool:
        return self.thread.is_alive()

    @property
    def crashed(self) -> bool:
        """The server ended although nobody asked it to stop."""
        return self.thread.ident is not None and not self.thread.is_alive() and not self.stopping


def http_get(url: str, timeout: float = 5.0) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": "d365tool-desktop"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def running_jobs(app: Any) -> int:
    """How many job runs / dry runs the UI has in progress."""
    designer = getattr(getattr(app, "state", None), "designer", None)
    tasks = getattr(designer, "tasks", None)
    items = getattr(tasks, "_tasks", None)
    if not isinstance(items, dict):
        return 0
    return sum(1 for t in list(items.values()) if not getattr(t, "done", True))
