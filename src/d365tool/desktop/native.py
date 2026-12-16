"""Native dialogs and the background status indicator, with no extra dependencies.

macOS uses AppKit (PyObjC ships with pywebview there); Windows uses user32 through ctypes.
Everything falls back to pywebview's own dialogs when the native call is unavailable.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable
from typing import Any

from d365tool.desktop import APP_NAME

log = logging.getLogger("d365tool.desktop")

BACKGROUND, QUIT, CANCEL = "background", "quit", "cancel"

MB_OK = 0x0
MB_YESNOCANCEL = 0x3
MB_ICONINFORMATION = 0x40
MB_ICONWARNING = 0x30
MB_ICONQUESTION = 0x20
MB_SETFOREGROUND = 0x10000
IDYES, IDNO = 6, 7

WEBVIEW2_CLIENT = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
WEBVIEW2_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
WEBVIEW2_MISSING = (
    "The app window needs the Microsoft Edge WebView2 Runtime, which is not installed. "
    f"Install the Evergreen runtime from {WEBVIEW2_URL} and start the app again. "
    "The command line (d365) and the browser UI (d365 ui) work without it."
)


def webview2_version(winreg_mod: Any = None) -> str | None:
    """The installed WebView2 Runtime version on Windows, or None when it is missing.

    Looks where the Evergreen installer registers it: per machine (64- and 32-bit views)
    and per user."""
    if winreg_mod is None:
        import winreg as winreg_mod  # type: ignore[no-redef]
    wr = winreg_mod
    sub = f"Microsoft\\EdgeUpdate\\Clients\\{WEBVIEW2_CLIENT}"
    keys = [
        (wr.HKEY_LOCAL_MACHINE, f"SOFTWARE\\WOW6432Node\\{sub}"),
        (wr.HKEY_LOCAL_MACHINE, f"SOFTWARE\\{sub}"),
        (wr.HKEY_CURRENT_USER, f"Software\\{sub}"),
    ]
    for hive, path in keys:
        try:
            with wr.OpenKey(hive, path) as key:
                value, _ = wr.QueryValueEx(key, "pv")
        except OSError:
            continue
        if value and str(value) != "0.0.0.0":
            return str(value)
    return None


def webview2_problem(platform: str | None = None, winreg_mod: Any = None) -> str | None:
    """A message for the user when the window cannot open on this machine, else None."""
    if (platform or sys.platform) != "win32":
        return None
    try:
        return None if webview2_version(winreg_mod) else WEBVIEW2_MISSING
    except Exception:  # registry unreadable: let pywebview try
        log.exception("WebView2 check failed")
        return None


def _on_main(fn: Callable[[], Any]) -> Any:
    """Run `fn` on the Cocoa main thread and wait for its result."""
    from PyObjCTools import AppHelper

    if threading.current_thread() is threading.main_thread():
        return fn()
    box: dict[str, Any] = {}
    done = threading.Event()

    def call() -> None:
        try:
            box["v"] = fn()
        except Exception as e:  # re-raised in the caller
            box["e"] = e
        finally:
            done.set()

    AppHelper.callAfter(call)
    done.wait()
    if "e" in box:
        raise box["e"]
    return box.get("v")


def _mac_alert(message: str, info: str, buttons: list[str], warning: bool = False) -> int:
    import AppKit

    def show() -> int:
        AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        alert = AppKit.NSAlert.alloc().init()
        alert.setMessageText_(message)
        alert.setInformativeText_(info)
        alert.setAlertStyle_(
            AppKit.NSAlertStyleWarning if warning else AppKit.NSAlertStyleInformational
        )
        for b in buttons:
            alert.addButtonWithTitle_(b)
        return int(alert.runModal()) - int(AppKit.NSAlertFirstButtonReturn)

    return _on_main(show)


def _win_box(text: str, flags: int) -> int:
    import ctypes

    return int(ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, flags | MB_SETFOREGROUND))  # type: ignore[attr-defined]


def ask_close_while_running(count: int, window: Any = None) -> str:
    """BACKGROUND (keep running, no window), QUIT (stop the runs) or CANCEL (keep the window)."""
    what = "A job is" if count == 1 else f"{count} jobs are"
    message = f"{what} still running."
    info = (
        "Keep running in the background? The app quits by itself when the run finishes. "
        "Stopping now interrupts the run; you can resume it later."
    )
    try:
        if sys.platform == "darwin":
            pick = _mac_alert(
                message, info, ["Keep Running", "Stop and Quit", "Cancel"], warning=True
            )
            return [BACKGROUND, QUIT, CANCEL][pick] if 0 <= pick < 3 else CANCEL
        if sys.platform == "win32":
            text = f"{message}\n\n{info}\n\nYes: keep running\nNo: stop and quit\nCancel: go back"
            got = _win_box(text, MB_YESNOCANCEL | MB_ICONQUESTION)
            return {IDYES: BACKGROUND, IDNO: QUIT}.get(got, CANCEL)
    except Exception:  # fall back to pywebview's dialog
        log.exception("native dialog failed")
    if window is not None:
        keep = window.create_confirmation_dialog(
            APP_NAME, f"{message} OK keeps it running in the background; Cancel stops it."
        )
        return BACKGROUND if keep else QUIT
    return QUIT


def show_message(title: str, text: str, window: Any = None, warning: bool = False) -> None:
    try:
        if sys.platform == "darwin":
            _mac_alert(title, text, ["OK"], warning=warning)
            return
        if sys.platform == "win32":
            _win_box(
                f"{title}\n\n{text}", MB_OK | (MB_ICONWARNING if warning else MB_ICONINFORMATION)
            )
            return
    except Exception:
        log.exception("native dialog failed")
    if window is not None:
        window.create_confirmation_dialog(title, text)


class BackgroundIndicator:
    """Shows that the app is still working after its window went away.

    macOS: a menu-bar status item (Show Window / Quit Now). Windows and others: the window is
    minimised to the taskbar with a "running in background" title; a tray icon would need an
    extra dependency.
    """

    def __init__(self, window: Any, on_show: Callable[[], None], on_quit: Callable[[], None]):
        self.window = window
        self.on_show = on_show
        self.on_quit = on_quit
        self._item: Any = None
        self._target: Any = None
        self._count_item: Any = None
        self.mode = ""

    def show(self, count: int) -> None:
        if sys.platform == "darwin":
            try:
                _on_main(lambda: self._mac_show(count))
                self.window.hide()
                self.mode = "statusbar"
                return
            except Exception:
                log.exception("status item unavailable; minimising instead")
        self.window.set_title(f"{APP_NAME} (running in background)")
        self.window.minimize()
        self.mode = "minimized"

    def update(self, count: int) -> None:
        if self.mode == "statusbar" and self._count_item is not None:
            _on_main(lambda: self._count_item.setTitle_(_count_text(count)))

    def hide(self) -> None:
        if self.mode == "statusbar" and self._item is not None:
            item = self._item

            def drop() -> None:
                import AppKit

                AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(item)

            try:
                _on_main(drop)
            except Exception:
                log.exception("could not remove the status item")
            self._item = None
        elif self.mode == "minimized":
            self.window.set_title(APP_NAME)
        self.mode = ""

    def _mac_show(self, count: int) -> None:
        import AppKit

        target = _status_target_class().alloc().init()
        target.callbacks = {"show": self.on_show, "quit": self.on_quit}
        item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(
            AppKit.NSVariableStatusItemLength
        )
        item.button().setTitle_("D365 ●")
        item.button().setToolTip_(f"{APP_NAME}: running in the background")
        menu = AppKit.NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        count_item = menu.addItemWithTitle_action_keyEquivalent_(_count_text(count), None, "")
        count_item.setEnabled_(False)
        menu.addItem_(AppKit.NSMenuItem.separatorItem())
        for title, sel in (("Show Window", "showWindow:"), ("Stop and Quit", "quitNow:")):
            mi = menu.addItemWithTitle_action_keyEquivalent_(title, sel, "")
            mi.setTarget_(target)
        item.setMenu_(menu)
        self._item, self._target, self._count_item = item, target, count_item


def _count_text(count: int) -> str:
    return "1 job running" if count == 1 else f"{count} jobs running"


_TARGET_CLS: Any = None


def _status_target_class() -> Any:
    global _TARGET_CLS
    if _TARGET_CLS is None:
        from Foundation import NSObject

        class D365StatusTarget(NSObject):
            def showWindow_(self, sender: Any) -> None:
                threading.Thread(target=self.callbacks["show"], daemon=True).start()

            def quitNow_(self, sender: Any) -> None:
                threading.Thread(target=self.callbacks["quit"], daemon=True).start()

        _TARGET_CLS = D365StatusTarget
    return _TARGET_CLS
