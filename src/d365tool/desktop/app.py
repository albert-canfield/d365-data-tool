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
    REPO_URL,
    TAGLINE,
    TRADEMARK_NOTE,
    default_jobs_dir,
    desktop_dir,
    is_frozen,
    logs_dir,
    native,
    shim,
    updates,
)
from d365tool.desktop.bridge import PAGE_JS, Api, banner_js, zoom_js
from d365tool.desktop.server import ServerThread, http_get, running_jobs
from d365tool.desktop.state import Settings, WindowState, next_zoom

log = logging.getLogger("d365tool.desktop")
POLL_SECONDS = 2.0


def setup_logging() -> Path:
    path = logs_dir() / "desktop.log"
    handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    return path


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
    def __init__(self, jobs_dir: Path | None = None, profile: str | None = None) -> None:
        self.jobs_dir = jobs_dir or default_jobs_dir()
        self.profile = profile
        self.state = WindowState.load()
        self.settings = Settings.load()
        self.server: ServerThread | None = None
        self.window: Any = None
        self.ui_app: Any = None
        self.indicator: native.BackgroundIndicator | None = None
        self.pending_release: updates.Release | None = None
        self._quitting = False
        self._closing_asked = False
        self._watcher: threading.Thread | None = None

    # lifecycle

    def run(self) -> None:
        import webview

        self.ui_app = build_ui_app(self.jobs_dir, self.profile)
        self.server = ServerThread(self.ui_app).start()
        self.server.wait_ready()
        log.info("UI server at %s (jobs folder %s)", self.server.url, self.jobs_dir)

        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        webview.settings["ALLOW_DOWNLOADS"] = True
        api = Api(
            ask_save_path=self.ask_save_path,
            on_dismiss_update=self.dismiss_update,
            on_error=lambda m: native.show_message(APP_NAME, m, self.window, warning=True),
            ask_open_path=self.ask_open_path,
            jobs_dir=Path(self.jobs_dir),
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
            webview.start(
                self.after_start,
                menu=self.menus(),
                private_mode=False,
                storage_path=str(desktop_dir() / "webview"),
            )
        finally:
            self.shutdown()

    def after_start(self) -> None:
        threading.Thread(target=self.check_updates, name="update-check", daemon=True).start()

    def shutdown(self) -> None:
        if self.indicator is not None:
            self.indicator.hide()
        try:
            self.state.save()
        except OSError:
            log.exception("could not save the window state")
        if self.server is not None:
            self.server.stop()
            log.info("UI server stopped")

    # window events

    def on_loaded(self) -> None:
        try:
            self.window.run_js(PAGE_JS)
            if abs(self.state.zoom - 1.0) > 1e-6:
                self.window.run_js(zoom_js(self.state.zoom))
            if self.pending_release is not None:
                r = self.pending_release
                self.window.run_js(banner_js(r.version, r.url))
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

        app_items = [
            MenuAction("Check for Updates…", self.menu_check_updates),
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

    # updates

    def check_updates(self) -> None:
        try:
            release = updates.check(self.settings)
        except Exception:
            log.exception("update check failed")
            return
        if release is not None:
            self.show_update(release)

    def show_update(self, release: updates.Release) -> None:
        self.pending_release = release
        try:
            self.window.run_js(banner_js(release.version, release.url))
        except Exception:
            log.exception("could not show the update banner")

    def dismiss_update(self, version: str) -> None:
        self.pending_release = None
        self.settings.skipped_version = version
        try:
            self.settings.save()
        except OSError:
            pass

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


def run(jobs_dir: Path | None = None, profile: str | None = None) -> None:
    setup_logging()
    log.info("starting %s %s (frozen=%s)", APP_NAME, __version__, is_frozen())
    DesktopApp(jobs_dir, profile).run()
