from __future__ import annotations

import sys
import threading
import types
from types import SimpleNamespace

import pytest

from d365tool.desktop import app as desktop_app
from d365tool.desktop import native
from d365tool.desktop.server import http_get
from d365tool.desktop.state import WindowState


class FakeEvent:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self


class FakeWindow:
    def __init__(self, title, url, **kwargs):
        self.title, self.url, self.kwargs = title, url, kwargs
        self.events = SimpleNamespace(
            **{
                n: FakeEvent()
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
        self.js = []
        self.destroyed = False

    def run_js(self, script):
        self.js.append(script)

    def destroy(self):
        self.destroyed = True


@pytest.fixture
def fake_webview(monkeypatch):
    real_menu = pytest.importorskip(
        "webview.menu", reason="pywebview (desktop extra) not installed"
    )

    mod = types.ModuleType("webview")
    mod.settings = {}
    mod.screens = []
    mod.menu = real_menu
    mod.FileDialog = SimpleNamespace(SAVE=30)
    mod.created = []
    mod.seen = {}

    def create_window(title, url, **kwargs):
        w = FakeWindow(title, url, **kwargs)
        mod.created.append(w)
        return w

    def start(func=None, menu=(), **kwargs):
        # The server is up while the GUI loop "runs".
        w = mod.created[-1]
        mod.seen["status"] = http_get(w.url + "static/app.css")[0]
        mod.seen["menu"] = [m.title for m in menu]

    mod.create_window = create_window
    mod.start = start
    monkeypatch.setitem(sys.modules, "webview", mod)
    monkeypatch.setattr(desktop_app.updates, "check", lambda *a, **k: None)
    return mod


def test_run_starts_server_and_stops_on_exit(fake_webview, tmp_path):
    d = desktop_app.DesktopApp(jobs_dir=tmp_path / "jobs")
    d.run()
    w = fake_webview.created[0]
    assert w.title == "D365 Data Tools"
    assert w.url.startswith("http://127.0.0.1:")
    assert fake_webview.seen["status"] == 200
    assert fake_webview.settings["ALLOW_DOWNLOADS"] is True
    assert not d.server.alive
    assert WindowState.path().exists()
    expected = ["__app__", "View", "Help"] if sys.platform == "darwin" else ["File", "View", "Help"]
    assert fake_webview.seen["menu"] == expected


def test_window_geometry_restored(fake_webview, tmp_path):
    WindowState(width=1500, height=950, x=10, y=20).save()
    fake_webview.screens = [SimpleNamespace(x=0, y=0, width=3000, height=2000)]
    desktop_app.DesktopApp(jobs_dir=tmp_path).run()
    kw = fake_webview.created[0].kwargs
    assert (kw["width"], kw["height"], kw["x"], kw["y"]) == (1500, 950, 10, 20)


def test_geometry_tracked_and_saved(tmp_path):
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    d.on_resized(1600, 1000)
    d.on_moved(30, 40)
    d.state.maximized = True
    d.on_resized(3000, 2000)
    d.shutdown()
    st = WindowState.load()
    assert (st.width, st.height, st.x, st.y, st.maximized) == (1600, 1000, 30, 40, True)


def _with_jobs(d, n):
    tasks = {str(i): SimpleNamespace(done=False) for i in range(n)}
    d.ui_app = SimpleNamespace(
        state=SimpleNamespace(designer=SimpleNamespace(tasks=SimpleNamespace(_tasks=tasks)))
    )
    d.window = FakeWindow("t", "u")
    return tasks


def test_close_without_jobs_is_allowed(tmp_path):
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    _with_jobs(d, 0)
    assert d.on_closing() is True


def test_close_with_running_job_asks_then_quits(monkeypatch, tmp_path):
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    _with_jobs(d, 1)
    asked = threading.Event()

    def ask(count, window):
        asked.set()
        return native.QUIT

    monkeypatch.setattr(native, "ask_close_while_running", ask)
    assert d.on_closing() is False
    assert asked.wait(5)
    for _ in range(100):
        if d.window.destroyed:
            break
        threading.Event().wait(0.02)
    assert d.window.destroyed and d._quitting
    assert d.on_closing() is True


def test_keep_running_in_background_then_quit_when_done(monkeypatch, tmp_path):
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    tasks = _with_jobs(d, 2)
    shown = []

    class FakeIndicator:
        def __init__(self, window, on_show, on_quit):
            pass

        def show(self, count):
            shown.append(("show", count))

        def update(self, count):
            shown.append(("update", count))

        def hide(self):
            shown.append(("hide",))

    monkeypatch.setattr(native, "BackgroundIndicator", FakeIndicator)
    monkeypatch.setattr(desktop_app, "POLL_SECONDS", 0.01)
    d.go_background(2)
    for t in tasks.values():
        t.done = True
    d._watcher.join(5)
    assert shown[0] == ("show", 2) and ("hide",) in shown
    assert d.window.destroyed


def test_cancel_keeps_window(monkeypatch, tmp_path):
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    _with_jobs(d, 1)
    monkeypatch.setattr(native, "ask_close_while_running", lambda c, w: native.CANCEL)
    d._ask_and_close(1)
    assert not d.window.destroyed and d.indicator is None


def test_update_banner_and_dismiss(tmp_path):
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    d.window = FakeWindow("t", "u")
    d.show_update(desktop_app.updates.Release("9.0.0", "https://example.test/r"))
    assert "9.0.0" in d.window.js[-1]
    d.on_loaded()
    assert any("9.0.0" in js for js in d.window.js[-2:])
    d.dismiss_update("9.0.0")
    assert d.pending_release is None and d.settings.skipped_version == "9.0.0"


def test_zoom_menu(tmp_path):
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    d.window = FakeWindow("t", "u")
    d.menu_zoom(1)
    assert d.state.zoom == 1.1 and d.window.js[-1].endswith("= 1.1;")
    d.menu_zoom(0)
    assert d.state.zoom == 1.0


def test_install_cli_menu_when_not_frozen(monkeypatch, tmp_path):
    msgs = []
    monkeypatch.setattr(native, "show_message", lambda title, text, *a, **k: msgs.append(text))
    monkeypatch.delattr(sys, "frozen", raising=False)
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    d.menu_install_cli()
    assert "already installed" in msgs[0]


def test_install_cli_menu_when_frozen(monkeypatch, tmp_path):
    msgs, calls = [], []
    monkeypatch.setattr(native, "show_message", lambda title, text, *a, **k: msgs.append(text))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        desktop_app.shim,
        "install",
        lambda: calls.append(1) or desktop_app.shim.ShimResult(tmp_path / "d365", True, []),
    )
    desktop_app.DesktopApp(jobs_dir=tmp_path).menu_install_cli()
    assert calls == [1] and "d365" in msgs[0]


def test_save_dialog_path(tmp_path):
    d = desktop_app.DesktopApp(jobs_dir=tmp_path)
    d.window = FakeWindow("t", "u")
    d.window.create_file_dialog = lambda *a, **k: (str(tmp_path / "q.csv"),)
    sys.modules.setdefault("webview", types.SimpleNamespace(FileDialog=SimpleNamespace(SAVE=30)))
    assert d.ask_save_path("q.csv") == str(tmp_path / "q.csv")
