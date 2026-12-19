"""The desktop window: UI server in a thread, a pywebview window, menus and the close flow."""

from __future__ import annotations

import logging
import logging.handlers
import os
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from d365tool import __version__
from d365tool.desktop import (
    APP_NAME,
    DOCS_URL,
    ISSUES_URL,
    RELEASES_URL,
    REPO_URL,
    TAGLINE,
    TRADEMARK_NOTE,
    default_jobs_dir,
    desktop_dir,
    installer,
    is_frozen,
    lifecycle,
    logs_dir,
    native,
    shim,
    updates,
)
from d365tool.desktop.bridge import PAGE_JS, Api, update_js, zoom_js
from d365tool.desktop.server import ServerThread, http_get, running_jobs
from d365tool.desktop.state import Settings, WindowState, next_zoom
from d365tool.store import notices

log = logging.getLogger("d365tool.desktop")
POLL_SECONDS = 2.0
WATCHDOG_SECONDS = 2.0
LOG_MAX_BYTES = 1_000_000
LOG_BACKUPS = 3


def setup_logging(path: Path | None = None) -> Path:
    """Log to desktop.log (size-capped: 1 MB, three old files kept)."""
    path = path or logs_dir() / "desktop.log"
    root = logging.getLogger()
    for h in root.handlers:
        if getattr(h, "baseFilename", None) == str(path.resolve()):
            return path
    handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    return path


def log_path() -> Path | None:
    from d365tool.ui.errors import log_file

    found = log_file()
    return Path(found) if found else None


def build_ui_app(jobs_dir: Path, profile: str | None = None) -> Any:
    from d365tool.ui.app import create_app

    return create_app(
        default_profile=profile,
        allowed_hosts=["127.0.0.1"],
        jobs_dir=jobs_dir,
        logs_dir=logs_dir(),
    )


def open_path(path: Path) -> None:
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    elif sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])


def smoke_test(jobs_dir: Path | None = None, out: Any = None) -> int:
    """Start the server on a random port, fetch /connections, stop. No window."""
    import tempfile

    out = out or sys.stdout
    with tempfile.TemporaryDirectory(prefix="d365-smoke-") as tmp:
        app = build_ui_app(jobs_dir or Path(tmp))
        server = ServerThread(app).start()
        try:
            server.wait_ready()
            status, body = http_get(server.url + "connections")
            ok = status == 200 and b"<html" in body.lower()
            print(f"{'OK' if ok else 'FAIL'} {server.url}connections -> {status}", file=out)
            return 0 if ok else 1
        finally:
            server.stop()


class DesktopApp:
    def __init__(
        self,
        jobs_dir: Path | None = None,
        profile: str | None = None,
        instance: lifecycle.InstanceLock | None = None,
    ) -> None:
        self.jobs_dir = jobs_dir or default_jobs_dir()
        self.profile = profile
        self.instance = instance
        self.state = WindowState.load()
        self.settings = Settings.load()
        self.server: ServerThread | None = None
        self.window: Any = None
        self.ui_app: Any = None
        self.asgi: Any = None
        self.indicator: native.BackgroundIndicator | None = None
        self.pending_release: updates.Release | None = None
        self.update_view: dict[str, Any] | None = None
        self._updating = False
        # Set on shutdown: stops the background update checks.
        self._stop_checks = threading.Event()
        self._catching_up: str | None = None
        self.startup_problems: list[Exception] = []
        self._quitting = False
        self._closing_asked = False
        self._watcher: threading.Thread | None = None
        self._watchdog: threading.Thread | None = None
        self._restart_lock = threading.Lock()

    # lifecycle

    def start_server(self) -> ServerThread:
        """Start the UI server; raises StartupError with a message for the user."""
        try:
            server = ServerThread(self.asgi)
        except OSError as e:
            raise lifecycle.StartupError(
                f"{APP_NAME} could not start its local engine: no port is free on 127.0.0.1 "
                f"({e.strerror or e}). A firewall or security tool may be blocking local "
                "connections."
            ) from e
        server.start()
        try:
            server.wait_ready()
        except (RuntimeError, TimeoutError) as e:
            server.stop(timeout=2)
            raise lifecycle.StartupError(f"{APP_NAME} could not start its local engine: {e}") from e
        return server

    def run(self) -> None:
        try:
            import webview
        except Exception as e:
            raise lifecycle.StartupError(
                f"The app window could not open: its window component is missing or broken "
                f"({e}). The command line (d365) and the browser UI (d365 ui) still work."
            ) from e

        self.startup_problems = lifecycle.check_stores()
        self.ui_app = build_ui_app(self.jobs_dir, self.profile)
        secret = self.instance.secret if self.instance else ""
        self.asgi = lifecycle.DesktopASGI(self.ui_app, secret, self.activate)
        self.server = self.start_server()
        if self.instance is not None:
            self.instance.publish(self.server.url)
        log.info("UI server at %s (jobs folder %s)", self.server.url, self.jobs_dir)

        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        webview.settings["ALLOW_DOWNLOADS"] = True
        api = Api(
            ask_save_path=self.ask_save_path,
            on_dismiss_update=self.dismiss_update,
            on_error=lambda m: native.show_message(APP_NAME, m, self.window, warning=True),
            ask_open_path=self.ask_open_path,
            jobs_dir=Path(self.jobs_dir),
            logs_dir=logs_dir(),
            on_restart_engine=self.restart_engine,
            on_install_update=self.install_update,
            on_update_later=self.update_later,
        )
        kwargs: dict[str, Any] = {
            "width": self.state.width,
            "height": self.state.height,
            "min_size": (640, 480),
            "js_api": api,
            "text_select": True,
            "maximized": self.state.maximized,
        }
        if self.state.fits(_screens(webview)):
            kwargs["x"], kwargs["y"] = self.state.x, self.state.y
        self.window = webview.create_window(APP_NAME, self.server.url, **kwargs)
        ev = self.window.events
        ev.loaded += self.on_loaded
        ev.closing += self.on_closing
        ev.closed += self.on_closed
        ev.resized += self.on_resized
        ev.moved += self.on_moved
        ev.maximized += lambda: setattr(self.state, "maximized", True)
        ev.restored += lambda: setattr(self.state, "maximized", False)
        try:
            try:
                webview.start(
                    self.after_start,
                    menu=self.menus(),
                    private_mode=False,
                    storage_path=str(desktop_dir() / "webview"),
                )
            except Exception as e:
                raise lifecycle.StartupError(
                    f"The app window could not open ({type(e).__name__}: {e}). "
                    + (native.WEBVIEW2_MISSING if sys.platform == "win32" else "")
                ) from e
        finally:
            self.shutdown()

    def after_start(self) -> None:
        if is_frozen():
            notices.subscribe(self.on_notice)
            threading.Thread(target=self.update_checks, name="update-check", daemon=True).start()
        self.start_watchdog()
        if self.startup_problems:
            threading.Thread(
                target=self.show_startup_problems, name="startup-problems", daemon=True
            ).start()

    def show_startup_problems(self) -> None:
        native.show_message(
            APP_NAME,
            lifecycle.newer_data_message(self.startup_problems),
            self.window,
            warning=True,
        )

    def shutdown(self) -> None:
        self._quitting = True
        self._stop_checks.set()
        notices.unsubscribe(self.on_notice)
        if self.indicator is not None:
            self.indicator.hide()
        try:
            self.state.save()
        except OSError:
            log.exception("could not save the window state")
        try:
            lifecycle.stop_runs()
        except Exception:
            log.exception("could not stop the runs in progress")
        if self.server is not None:
            self.server.stop()
            log.info("UI server stopped")

    # the engine (UI server) stopping unexpectedly

    def start_watchdog(self) -> None:
        if self._watchdog is not None and self._watchdog.is_alive():
            return
        self._watchdog = threading.Thread(target=self._watch_engine, name="watchdog", daemon=True)
        self._watchdog.start()

    def _watch_engine(self) -> None:
        while not self._quitting:
            time.sleep(WATCHDOG_SECONDS)
            if self.check_engine():
                return

    def check_engine(self) -> bool:
        """True (and the window shows the restart page) when the server died."""
        server = self.server
        if self._quitting or server is None or not server.crashed:
            return False
        log.error("the UI server stopped unexpectedly: %r", server.error, exc_info=server.error)
        try:
            self.window.load_html(lifecycle.engine_stopped_html(log_path()))
        except Exception:
            log.exception("could not show the engine-stopped page")
        return True

    def restart_engine(self) -> None:
        with self._restart_lock:
            if self.server is not None and self.server.alive:
                self.window.load_url(self.server.url)
                return
            try:
                self.server = self.start_server()
            except lifecycle.StartupError as e:
                log.exception("restart failed")
                native.show_message(APP_NAME, str(e), self.window, warning=True)
                return
            if self.instance is not None:
                self.instance.publish(self.server.url)
            log.info("UI server restarted at %s", self.server.url)
            self.window.load_url(self.server.url)
        self.start_watchdog()

    def activate(self) -> None:
        """A second launch asked for this window."""
        log.info("brought forward by a second launch")
        try:
            if self.indicator is not None:
                self.come_back()
            else:
                self.window.restore()
                self.window.show()
        except Exception:
            log.exception("could not bring the window forward")

    # window events

    def on_loaded(self) -> None:
        try:
            self.window.run_js(PAGE_JS)
            if abs(self.state.zoom - 1.0) > 1e-6:
                self.window.run_js(zoom_js(self.state.zoom))
            if self.update_view is not None:
                self.window.run_js(update_js(self.update_view))
        except Exception:
            log.exception("page script failed")

    def on_resized(self, width: int, height: int) -> None:
        if not self.state.maximized:
            self.state.width, self.state.height = int(width), int(height)

    def on_moved(self, x: int, y: int) -> None:
        if not self.state.maximized:
            self.state.x, self.state.y = int(x), int(y)

    def on_closing(self) -> bool:
        """Runs on the GUI thread; returning False keeps the window open."""
        if self._quitting:
            return True
        count = running_jobs(self.ui_app)
        if count == 0:
            return True
        if not self._closing_asked:
            self._closing_asked = True
            threading.Thread(target=self._ask_and_close, args=(count,), daemon=True).start()
        return False

    def on_closed(self) -> None:
        self._quitting = True

    def _ask_and_close(self, count: int) -> None:
        try:
            choice = native.ask_close_while_running(count, self.window)
        finally:
            self._closing_asked = False
        if choice == native.QUIT:
            self.quit(force=True)
        elif choice == native.BACKGROUND:
            self.go_background(count)

    def go_background(self, count: int) -> None:
        self.indicator = native.BackgroundIndicator(
            self.window, on_show=self.come_back, on_quit=lambda: self.quit(force=True)
        )
        self.indicator.show(count)
        log.info("continuing %d run(s) in the background", count)
        self._watcher = threading.Thread(target=self._watch, name="bg-watch", daemon=True)
        self._watcher.start()

    def _watch(self) -> None:
        while not self._quitting and self.indicator is not None:
            count = running_jobs(self.ui_app)
            if count == 0:
                log.info("background runs finished; quitting")
                self.quit(force=True)
                return
            self.indicator.update(count)
            time.sleep(POLL_SECONDS)

    def come_back(self) -> None:
        if self.indicator is not None:
            self.indicator.hide()
            self.indicator = None
        self.window.restore()
        self.window.show()

    def quit(self, force: bool = False) -> None:
        if not force and running_jobs(self.ui_app):
            self.on_closing()
            return
        self._quitting = True
        if self.indicator is not None:
            self.indicator.hide()
            self.indicator = None
        self.window.destroy()

    # menus

    def menus(self) -> list[Any]:
        from webview.menu import Menu, MenuAction, MenuSeparator

        # Updates are for the packaged app only; a copy run from source is updated by hand.
        updates_item = [MenuAction("Check for Updates…", self.menu_check_updates)]
        app_items = [
            *(updates_item if is_frozen() else []),
            MenuAction("Install Command-Line Tool…", self.menu_install_cli),
            MenuAction("Open Data Folder", self.menu_open_data),
            MenuAction("Open Jobs Folder", lambda: open_path(self.jobs_dir)),
        ]
        view = Menu(
            "View",
            [
                MenuAction("Reload", self.menu_reload),
                MenuSeparator(),
                MenuAction("Zoom In", lambda: self.menu_zoom(1)),
                MenuAction("Zoom Out", lambda: self.menu_zoom(-1)),
                MenuAction("Actual Size", lambda: self.menu_zoom(0)),
            ],
        )
        help_menu = Menu(
            "Help",
            [
                MenuAction("Documentation", lambda: webbrowser.open(DOCS_URL)),
                MenuAction("Report a Problem", lambda: webbrowser.open(ISSUES_URL)),
            ],
        )
        if sys.platform == "darwin":
            # Cocoa adds About (version from Info.plist) and Quit to the app menu itself.
            return [Menu("__app__", app_items), view, help_menu]
        file_menu = Menu(
            "File",
            [
                MenuAction(f"About {APP_NAME}", self.menu_about),
                MenuSeparator(),
                *app_items,
                MenuSeparator(),
                MenuAction("Quit", self.quit),
            ],
        )
        help_menu.items = [*help_menu.items, MenuSeparator(), MenuAction("About", self.menu_about)]
        return [file_menu, view, help_menu]

    def menu_about(self) -> None:
        native.show_message(
            APP_NAME,
            f"Version {__version__}\n{TAGLINE}\n"
            f"Free software under the GNU AGPL v3 or later.\n"
            f"Source code: {REPO_URL}\n\n{TRADEMARK_NOTE}",
            self.window,
        )

    def menu_reload(self) -> None:
        self.window.run_js("location.reload()")

    def menu_zoom(self, direction: int) -> None:
        self.state.zoom = next_zoom(self.state.zoom, direction)
        self.window.run_js(zoom_js(self.state.zoom))

    def menu_open_data(self) -> None:
        from d365tool.config import data_dir

        open_path(data_dir())

    def menu_install_cli(self) -> None:
        if not is_frozen():
            native.show_message(
                APP_NAME,
                "This copy runs from a Python environment, where the d365 command is "
                "already installed.",
                self.window,
            )
            return
        try:
            result = shim.install()
        except Exception as e:
            log.exception("command-line tool install failed")
            native.show_message(APP_NAME, f"Could not install the d365 command: {e}", self.window)
            return
        native.show_message("Command-line tool installed", result.message(), self.window)

    def menu_check_updates(self) -> None:
        if not is_frozen() or self._updating:
            return
        release = updates.check(self.settings, force=True)
        if release is None:
            native.show_message(
                APP_NAME,
                f"You have the latest version ({__version__}), or the update server could not "
                "be reached.",
                self.window,
            )
            return
        self.show_update(release)

    # updates (packaged app only; never installs without the user's click)

    def check_updates(self, interval: float = updates.CHECK_INTERVAL) -> None:
        if not is_frozen():
            return
        try:
            release = updates.check(self.settings, interval=interval)
        except Exception:
            log.exception("update check failed")
            return
        if release is not None:
            self.show_update(release)

    def update_checks(self) -> None:
        """On launch when the last check is over an hour old, then once a day while open."""
        self.check_updates(interval=updates.LAUNCH_INTERVAL)
        while not self._stop_checks.wait(updates.CHECK_INTERVAL):
            self.check_updates()

    # A store last used by a newer version: the local web app is updated first, so the
    # release is on its way. Check now, and every 10 minutes for 2 hours until it's out.
    CATCH_UP_EVERY = 600
    CATCH_UP_TRIES = 12

    def on_notice(self, n: notices.Notice) -> None:
        if not n.key.startswith(notices.NEWER_APP):
            return
        version = n.key[len(notices.NEWER_APP) :].split(":", 1)[0]
        if not version or not updates.is_newer(version) or self._catching_up:
            return
        self._catching_up = version
        threading.Thread(
            target=self.catch_up, args=(version,), name="update-catch-up", daemon=True
        ).start()

    def catch_up(self, version: str) -> None:
        try:
            for i in range(self.CATCH_UP_TRIES):
                if i and self._stop_checks.wait(self.CATCH_UP_EVERY):
                    return
                try:
                    release = updates.check(self.settings, force=True)
                except Exception:
                    log.exception("update check failed")
                    release = None
                if release is not None:
                    note = None
                    if not updates.is_newer(version, release.version):
                        note = "The local web app already uses it."
                    self.show_update(release, note=note)
                    return
            log.info("version %s used the store, but no newer release was published", version)
        finally:
            self._catching_up = None

    def show_update(self, release: updates.Release, note: str | None = None) -> None:
        if not is_frozen() or self._updating:
            return
        self.pending_release = release
        reason = installer.unsupported_reason()
        message = f"Version {release.version} is available (you have {__version__})."
        if note:
            message += f" {note}"
        if reason:
            message += f"\n{reason}"
        else:
            message += " Update now? The app restarts when it's done."
        self.set_update_view(
            {
                "stage": "offer",
                "title": "Update available",
                "message": message,
                "version": release.version,
                "url": release.url or RELEASES_URL,
                "install": reason is None,
            }
        )

    def set_update_view(self, view: dict[str, Any] | None) -> None:
        self.update_view = view
        try:
            self.window.run_js(update_js(view))
        except Exception:
            log.exception("could not show the update panel")

    def update_later(self) -> None:
        if not self._updating:
            self.pending_release = None
            self.set_update_view(None)

    def dismiss_update(self, version: str) -> None:
        self.update_later()
        self.settings.skipped_version = version
        try:
            self.settings.save()
        except OSError:
            pass

    def install_update(self) -> None:
        """Update and restart: download, verify and install in a thread, then quit."""
        release = self.pending_release
        if release is None or self._updating or not is_frozen():
            return
        count = running_jobs(self.ui_app)
        if count:
            what = "A job is" if count == 1 else f"{count} jobs are"
            self.update_failed(release, f"{what} still running. Update when it has finished.")
            return
        self._updating = True
        threading.Thread(
            target=self._install_update, args=(release,), name="update-install", daemon=True
        ).start()

    def _install_update(self, release: updates.Release) -> None:
        url = release.url or RELEASES_URL
        shown: list[int | None] = [-1]

        def progress(done: int, total: int) -> None:
            pct = min(100, done * 100 // total) if total else None
            if pct == shown[0]:
                return
            shown[0] = pct
            mb = done / 1_000_000
            self.set_update_view(
                {
                    "stage": "downloading",
                    "title": f"Downloading version {release.version}",
                    "message": f"{pct}% of {total / 1_000_000:.0f} MB"
                    if pct is not None
                    else f"{mb:.0f} MB",
                    "percent": pct,
                    "url": url,
                }
            )

        try:
            path = installer.fetch_release(release, progress)
            self.set_update_view(
                {
                    "stage": "installing",
                    "title": f"Installing version {release.version}",
                    "message": f"{APP_NAME} closes and opens again by itself.",
                    "url": url,
                }
            )
            installer.install(path)
        except Exception as e:
            log.exception("update to %s failed", release.version)
            self._updating = False
            msg = str(e) if isinstance(e, installer.UpdateError) else f"{type(e).__name__}: {e}"
            self.update_failed(release, msg)
            return
        log.info("installing %s; quitting so the installer can replace the app", release.version)
        self.quit(force=True)

    def update_failed(self, release: updates.Release, reason: str) -> None:
        self.set_update_view(
            {
                "stage": "error",
                "title": "The update did not finish",
                "message": f"{reason}\nThis copy is unchanged. You can download version "
                f"{release.version} from the release page.",
                "url": release.url or RELEASES_URL,
            }
        )

    # downloads

    def ask_open_path(self, kind: str, filters: list[str]) -> str | None:
        import webview

        return _open_dialog(self.window, webview, kind, filters)

    def ask_save_path(self, name: str) -> str | None:
        import webview

        downloads = Path.home() / "Downloads"
        picked = self.window.create_file_dialog(
            webview.FileDialog.SAVE,
            directory=str(downloads if downloads.is_dir() else Path.home()),
            save_filename=name,
        )
        if not picked:
            return None
        return picked if isinstance(picked, str) else picked[0]


def _open_dialog(window: Any, webview_mod: Any, kind: str, filters: list[str]) -> str | None:
    if kind == "folder":
        picked = window.create_file_dialog(webview_mod.FileDialog.FOLDER)
    else:
        types = (f"SSIS files ({';'.join(filters)})", "All files (*.*)") if filters else ()
        picked = window.create_file_dialog(
            webview_mod.FileDialog.OPEN, allow_multiple=False, file_types=types
        )
    if not picked:
        return None
    return picked if isinstance(picked, str) else picked[0]


def _screens(webview_mod: Any) -> list[tuple[int, int, int, int]]:
    try:
        screens = webview_mod.screens
        screens = screens() if callable(screens) else screens
        return [(s.x, s.y, s.width, s.height) for s in screens]
    except Exception:
        return []


def run(jobs_dir: Path | None = None, profile: str | None = None) -> int:
    """Open the app; 0 when it ran (or handed over to a copy already open), 1 when it
    could not start (the user was told why in a dialog)."""
    from d365tool import auth

    path = setup_logging()
    lifecycle.install_exception_hooks()
    auth.allow_interactive(False)
    log.info("starting %s %s (frozen=%s)", APP_NAME, __version__, is_frozen())
    instance = lifecycle.InstanceLock(desktop_dir())
    try:
        got = instance.acquire()
    except OSError:
        log.exception("could not take the single-instance lock; starting anyway")
        got = True
    if not got:
        info = instance.read_info()
        if lifecycle.activate_running(info):
            log.info("already running; brought the open window forward")
            return 0
        native.show_message(APP_NAME, lifecycle.already_running_message(info), warning=True)
        return 0
    try:
        DesktopApp(jobs_dir, profile, instance=instance if instance.held else None).run()
        return 0
    except lifecycle.StartupError as e:
        log.error("startup failed: %s", e, exc_info=e)
        native.show_message(APP_NAME, f"{e}\n\nDetails are in {path}.", warning=True)
        return 1
    except Exception as e:
        log.exception("startup failed")
        native.show_message(
            APP_NAME,
            f"{APP_NAME} could not start ({type(e).__name__}: {e}).\n\nDetails are in {path}.",
            warning=True,
        )
        return 1
    finally:
        instance.release()
