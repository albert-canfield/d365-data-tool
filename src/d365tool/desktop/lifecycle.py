"""Desktop app lifecycle: one running copy per data folder, exception logging, checks at
startup, the engine watchdog page, and stopping runs safely on quit."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from d365tool.desktop import APP_NAME
from d365tool.oscompat import atomic_write_text, is_windows, pid_alive, unlink_file

log = logging.getLogger("d365tool.desktop")

ACTIVATE_PATH = "/__desktop/activate"
SECRET_HEADER = "x-d365-instance"
STOP_GRACE_S = 5.0


class StartupError(Exception):
    """The app could not start; `str()` is the message for the user."""


# one running copy


class InstanceLock:
    """An OS file lock held for the app's lifetime, plus `instance.json` telling a second
    launch where the running copy listens. The OS drops the lock when the process ends, so
    a crashed copy never blocks the next start."""

    def __init__(self, directory: Path) -> None:
        self.dir = Path(directory)
        self.lock_path = self.dir / "instance.lock"
        self.info_path = self.dir / "instance.json"
        self.secret = secrets.token_urlsafe(24)
        self._fd: int | None = None

    def acquire(self) -> bool:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if is_windows():
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    @property
    def held(self) -> bool:
        return self._fd is not None

    def publish(self, url: str) -> None:
        data = {"pid": os.getpid(), "url": url, "secret": self.secret, "started": time.time()}
        atomic_write_text(self.info_path, json.dumps(data))
        try:
            os.chmod(self.info_path, 0o600)
        except OSError:
            pass

    def read_info(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.info_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            unlink_file(self.info_path)
        except OSError:
            pass
        try:
            if is_windows():
                import msvcrt

                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(self._fd)
            self._fd = None


def activate_running(info: dict[str, Any] | None, timeout: float = 3.0) -> bool:
    """Ask the running copy to bring its window forward; True when it answered."""
    if not info or not info.get("url") or not info.get("secret"):
        return False
    url = str(info["url"]).rstrip("/") + ACTIVATE_PATH
    req = urllib.request.Request(
        url, data=b"", method="POST", headers={SECRET_HEADER: str(info["secret"])}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status == 200
    except (OSError, urllib.error.URLError):
        return False


def already_running_message(info: dict[str, Any] | None) -> str:
    pid = info.get("pid") if info else None
    which = f" (process {pid})" if pid and pid_alive(int(pid)) else ""
    return (
        f"{APP_NAME} is already open{which}, but its window did not respond. Switch to it, "
        "or quit it (Activity Monitor on a Mac, Task Manager on Windows) and open the app again."
    )


class DesktopASGI:
    """Wraps the UI app: answers the second-launch activation call and makes sure errors in
    the server's background tasks are logged."""

    def __init__(self, app: Any, secret: str, on_activate: Any) -> None:
        self.app = app
        self.secret = secret
        self.on_activate = on_activate
        self._loop: Any = None

    @property
    def state(self) -> Any:
        return self.app.state

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            self._loop = loop
            loop.set_exception_handler(log_loop_exception)
        if scope.get("type") == "http" and scope.get("path") == ACTIVATE_PATH:
            await self._activate(scope, send)
            return
        await self.app(scope, receive, send)

    async def _activate(self, scope: dict[str, Any], send: Any) -> None:
        sent = ""
        for k, v in scope.get("headers") or []:
            if k.decode("latin-1").lower() == SECRET_HEADER:
                sent = v.decode("latin-1")
        ok = scope.get("method") == "POST" and secrets.compare_digest(
            sent.encode(), self.secret.encode()
        )
        if ok:
            threading.Thread(target=self.on_activate, name="activate", daemon=True).start()
        status = 200 if ok else 403
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"text/plain; charset=utf-8")],
            }
        )
        await send({"type": "http.response.body", "body": b"ok" if ok else b"no"})


# logging what would otherwise vanish


def log_loop_exception(loop: Any, context: dict[str, Any]) -> None:
    exc = context.get("exception")
    log.error("background task error: %s", context.get("message") or exc, exc_info=exc)


_hooks_installed = False


def install_exception_hooks() -> None:
    """Uncaught exceptions in any thread, and in the main thread, go to the log (a windowed
    app has no console to print them to)."""
    global _hooks_installed
    if _hooks_installed:
        return
    _hooks_installed = True
    prev_thread_hook = threading.excepthook
    prev_sys_hook = sys.excepthook

    def thread_hook(args: Any) -> None:
        if args.exc_type is SystemExit:
            return
        name = args.thread.name if args.thread is not None else "?"
        log.error(
            "uncaught exception in thread %s",
            name,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )
        if sys.stderr is not None:
            prev_thread_hook(args)

    def sys_hook(exc_type: Any, exc: Any, tb: Any) -> None:
        if not issubclass(exc_type, KeyboardInterrupt):
            log.critical("uncaught exception", exc_info=(exc_type, exc, tb))
        if sys.stderr is not None:
            prev_sys_hook(exc_type, exc, tb)

    threading.excepthook = thread_hook
    sys.excepthook = sys_hook


# startup checks


def store_paths() -> list[Path]:
    from d365tool.config import data_dir
    from d365tool.store.db import mcp_store_path

    found = [p for p in sorted(data_dir().glob("*.sqlite")) if ".corrupt-" not in p.name]
    mcp = mcp_store_path()
    if mcp.is_file():
        found.append(mcp)
    return found


def check_stores(paths: list[Path] | None = None) -> list[Exception]:
    """Stores saved by a newer version (read-only check: nothing is changed)."""
    from d365tool.store import NewerDataError, inspect_store

    problems: list[Exception] = []
    for p in store_paths() if paths is None else paths:
        try:
            inspect_store(p)
        except NewerDataError as e:
            log.warning("%s", e)
            problems.append(e)
        except Exception:
            log.exception("could not check %s", p)
    return problems


def newer_data_message(problems: list[Exception]) -> str:
    first = problems[0]
    detail = getattr(first, "detail", str(first))
    more = (
        f"\n\n{len(problems) - 1} more data file(s) have the same problem."
        if len(problems) > 1
        else ""
    )
    return f"{detail}{more}"


# the engine stopped


ENGINE_STOPPED_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>{app}</title><style>
:root {{ color-scheme: light dark; }}
body {{ margin: 0; min-height: 100vh; display: grid; place-items: center;
  font: 14px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif;
  background: #f5f6f8; color: #1b1d22; }}
@media (prefers-color-scheme: dark) {{ body {{ background: #131417; color: #e7e8ec; }}
  main {{ background: #1b1c20 !important; border-color: #2d2f35 !important; }} }}
main {{ max-width: 520px; margin: 24px; padding: 28px 32px; border-radius: 10px; background: #fff;
  border: 1px solid #e2e4e9; }}
h1 {{ font-size: 19px; margin: 0 0 10px; }}
button {{ font: inherit; font-weight: 600; padding: 6px 14px; border-radius: 6px; cursor: pointer;
  border: 1px solid rgba(127,127,127,.4); background: transparent; color: inherit; }}
.muted {{ opacity: .75; font-size: 13px; }}
</style></head><body><main role="alert">
<h1>The app's engine stopped</h1>
<p>The part of {app} that runs pages and jobs stopped unexpectedly. Your saved jobs and run
history are safe.</p>
<p><button type="button" id="restart">Restart</button></p>
<p class="muted" id="msg">{detail}</p>
</main><script>
document.getElementById("restart").addEventListener("click", function () {{
  var m = document.getElementById("msg");
  m.textContent = "Restarting…";
  try {{ window.pywebview.api.restart_engine(); }}
  catch (e) {{ m.textContent = "Quit the app and open it again."; }}
}});
</script></body></html>"""


def engine_stopped_html(log_path: Path | str | None) -> str:
    detail = f"Details are in the log: {log_path}" if log_path else "Details are in the log."
    return ENGINE_STOPPED_HTML.format(app=html.escape(APP_NAME), detail=html.escape(detail))


# quitting with runs going


def live_runs() -> list[tuple[str, int]]:
    """(store path, run id) of the runs this process is executing now."""
    from d365tool.jobs import control

    return sorted(getattr(control, "_LIVE", set()))


def stop_runs(
    grace: float = STOP_GRACE_S, live: list[tuple[str, int]] | None = None
) -> list[tuple[str, int]]:
    """Ask every run this process is executing to stop, wait up to `grace` seconds, and mark
    the ones still going INTERRUPTED so they can be resumed from Runs. Returns those."""
    from d365tool.jobs.control import ACTIVE, StoreRunControl
    from d365tool.jobs.execution import RunState
    from d365tool.store import Store

    runs = live_runs() if live is None else live
    if not runs:
        return []
    log.info("stopping %d run(s) before quitting", len(runs))
    for path, run_id in runs:
        try:
            with Store(path, busy_timeout=2) as s:
                StoreRunControl.attach(s, run_id).command("stop")
        except Exception:
            log.exception("could not ask run %s to stop", run_id)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and set(runs) & set(live_runs()):
        time.sleep(0.1)
    left: list[tuple[str, int]] = []
    for path, run_id in runs:
        try:
            with Store(path, busy_timeout=2) as s:
                row = s.control_get(run_id)
                if row is None or RunState(row["state"]) not in ACTIVE:
                    continue  # it stopped by itself
                left.append((path, run_id))
                s.control_update(run_id, state=RunState.INTERRUPTED.value)
                run = s.get_run(run_id)
                if run is not None and run["status"] in ("running", "paused"):
                    s.set_run_status(run_id, RunState.INTERRUPTED.value)
                s.add_events(
                    [
                        (
                            run_id,
                            time.time(),
                            "warning",
                            None,
                            None,
                            None,
                            "the app was closed while this run was going; resume it from Runs",
                            None,
                        )
                    ]
                )
            log.info("run %s marked interrupted", run_id)
        except Exception:
            log.exception("could not mark run %s interrupted", run_id)
    return left
