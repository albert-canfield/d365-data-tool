"""JavaScript injected into every page, and the Python API it calls through pywebview."""

from __future__ import annotations

import base64
import binascii
import json
import re
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from d365tool.oscompat import safe_name

# Downloads: the embedded browser engines either render CSV inline or re-request the URL
# without the form body, so the page fetches the file itself and hands the bytes to Python,
# which shows a native save dialog. External links open in the system browser.
PAGE_JS = r"""
window.__d365install = window.__d365install || function (force) {
  if (window.__d365desktop && !force) return;
  window.__d365desktop = true;
  var DL = /(\/download(\?|$)|\/runs\/\d+\/files\/)/;
  function api() { return window.pywebview && window.pywebview.api; }
  function filename(resp, url) {
    var cd = resp.headers.get("content-disposition") || "";
    var m = /filename\*=UTF-8''([^;]+)/i.exec(cd) || /filename="?([^";]+)"?/i.exec(cd);
    if (m) { try { return decodeURIComponent(m[1]); } catch (e) { return m[1]; } }
    return url.split("?")[0].split("/").pop() || "download";
  }
  function save(promise, url) {
    document.documentElement.style.cursor = "progress";
    promise.then(function (resp) {
      var cd = resp.headers.get("content-disposition") || "";
      if (!resp.ok || !/attachment/i.test(cd)) {
        return resp.text().then(function (html) {
          document.open(); document.write(html); document.close();
          window.__d365install(true);
        });
      }
      var name = filename(resp, url);
      return resp.blob().then(function (blob) {
        return new Promise(function (ok) {
          var r = new FileReader();
          r.onload = function () { ok(String(r.result).split(",")[1] || ""); };
          r.readAsDataURL(blob);
        });
      }).then(function (b64) { if (api()) return api().save_download(name, b64); });
    }).catch(function (e) {
      if (api()) api().report_error("Download failed: " + e);
    }).finally(function () { document.documentElement.style.cursor = ""; });
  }
  document.addEventListener("click", function (ev) {
    if (ev.defaultPrevented || ev.button !== 0) return;
    var a = ev.target.closest && ev.target.closest("a[href]");
    if (!a) return;
    var url;
    try { url = new URL(a.getAttribute("href"), location.href); } catch (e) { return; }
    var web = url.protocol === "http:" || url.protocol === "https:";
    if (url.protocol === "mailto:" || (web && url.origin !== location.origin)) {
      ev.preventDefault();
      if (api()) api().open_external(url.href);
      return;
    }
    var isFile = a.hasAttribute("download") || DL.test(url.pathname + url.search);
    if (url.origin === location.origin && isFile) {
      ev.preventDefault();
      save(fetch(url.href, { credentials: "same-origin" }), url.href);
    }
  }, true);
  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    var btn = ev.submitter;
    var action = (btn && btn.getAttribute("formaction")) || form.getAttribute("action") ||
      location.href;
    var url = new URL(action, location.href);
    if (url.origin !== location.origin || !DL.test(url.pathname + url.search)) return;
    ev.preventDefault();
    var method = ((btn && btn.getAttribute("formmethod")) || form.method || "get").toUpperCase();
    var data = new FormData(form);
    if (btn && btn.name) data.append(btn.name, btn.value);
    var opts = { method: method, credentials: "same-origin" };
    if (method === "GET") {
      new URLSearchParams(data).forEach(function (v, k) { url.searchParams.append(k, v); });
    } else {
      opts.body = new URLSearchParams(data);
    }
    save(fetch(url.href, opts), url.href);
  }, true);
};
window.__d365install();
"""

# The update panel, drawn from a view the app keeps (see DesktopApp.set_update_view):
# {stage: offer|downloading|installing|error, title, message, url, percent, version, install}.
UPDATE_JS = r"""
(function (v) {
  var old = document.getElementById("d365-update");
  if (old) old.remove();
  if (!v || !document.body) return;
  var api = function () { return window.pywebview && window.pywebview.api; };
  var bar = document.createElement("div");
  bar.id = "d365-update";
  bar.setAttribute("role", v.stage === "error" ? "alert" : "status");
  bar.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:9999;width:340px;" +
    "max-width:calc(100vw - 32px);box-sizing:border-box;padding:12px 14px;border-radius:8px;" +
    "font:13px/1.4 system-ui,sans-serif;background:#1f2937;color:#fff;" +
    "border:1px solid rgba(255,255,255,.12);box-shadow:0 4px 16px rgba(0,0,0,.25)";
  var title = document.createElement("div");
  title.style.cssText = "font-weight:600;margin-bottom:4px;" +
    (v.stage === "error" ? "color:#fca5a5" : "");
  title.textContent = v.title || "";
  var text = document.createElement("div");
  text.style.cssText = "color:#e5e7eb;white-space:pre-line";
  text.textContent = v.message || "";
  bar.append(title, text);
  if (v.stage === "downloading" || v.stage === "installing") {
    var meter = document.createElement("progress");
    meter.max = 100;
    if (v.stage === "downloading" && v.percent != null) meter.value = v.percent;
    meter.style.cssText = "width:100%;margin-top:8px";
    bar.append(meter);
  }
  var row = document.createElement("div");
  row.style.cssText = "display:flex;gap:8px;justify-content:flex-end;margin-top:10px;" +
    "flex-wrap:wrap";
  function button(label, primary, onclick) {
    var b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    b.style.cssText = "cursor:pointer;border-radius:5px;padding:4px 10px;font:inherit;" +
      (primary ? "border:0;background:#3b82f6;color:#fff"
               : "border:1px solid rgba(255,255,255,.25);background:transparent;color:#e5e7eb");
    b.onclick = onclick;
    row.append(b);
  }
  function page() { if (api() && v.url) api().open_external(v.url); }
  if (v.stage === "offer") {
    button("Skip this version", false, function () { api().dismiss_update(v.version); });
    button("Later", false, function () { api().update_later(); });
    if (v.install) button("Update and restart", true, function () { api().install_update(); });
    else button("Open release page", true, page);
  } else if (v.stage === "error") {
    button("Close", false, function () { api().update_later(); });
    button("Open release page", true, page);
  }
  if (row.childNodes.length) bar.append(row);
  document.body.appendChild(bar);
})(__VIEW__);
"""

ZOOM_JS = "document.documentElement.style.zoom = %s;"


PATTERN_RE = re.compile(r"^\*\.[A-Za-z0-9]{1,10}$")


def update_js(view: dict[str, Any] | None) -> str:
    """Draw (or, for None, remove) the update panel."""
    return UPDATE_JS.replace("__VIEW__", json.dumps(view))


def zoom_js(zoom: float) -> str:
    return ZOOM_JS % json.dumps(round(zoom, 2))


def safe_filename(name: str) -> str:
    name = Path(str(name).replace("\\", "/")).name
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(" .")
    return safe_name(name, default="download", max_len=200)


def reveal_folder(p: Path) -> None:
    """Open a folder in Finder, Explorer or the desktop's file manager; for a file, its
    folder with the file selected (where the system can)."""
    import subprocess
    import sys

    if sys.platform == "darwin":
        cmd = ["open", "-R", str(p)] if p.is_file() else ["open", str(p)]
    elif sys.platform == "win32":
        cmd = ["explorer", f"/select,{p}"] if p.is_file() else ["explorer", str(p)]
    else:
        cmd = ["xdg-open", str(p.parent if p.is_file() else p)]
    subprocess.Popen(cmd)  # noqa: S603


def is_external(url: str) -> bool:
    p = urlparse(url)
    return p.scheme in ("http", "https", "mailto")


class Api:
    """Methods callable from the page as `window.pywebview.api.<name>(...)`.

    Attributes are private so pywebview does not try to expose them.
    """

    def __init__(
        self,
        ask_save_path: Callable[[str], str | None],
        on_dismiss_update: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        open_url: Callable[[str], Any] = webbrowser.open,
        ask_open_path: Callable[[str, list[str]], str | None] | None = None,
        jobs_dir: Path | None = None,
        open_folder: Callable[[Path], Any] | None = None,
        on_restart_engine: Callable[[], Any] | None = None,
        on_install_update: Callable[[], Any] | None = None,
        on_update_later: Callable[[], Any] | None = None,
        logs_dir: Path | None = None,
    ) -> None:
        self._on_restart_engine = on_restart_engine
        self._on_install_update = on_install_update
        self._on_update_later = on_update_later
        self._ask_save_path = ask_save_path
        self._on_dismiss_update = on_dismiss_update
        self._on_error = on_error
        self._open_url = open_url
        self._ask_open_path = ask_open_path
        self._jobs_dir = jobs_dir
        self._logs_dir = logs_dir
        self._open_folder = open_folder or reveal_folder
        self._picked: set[str] = set()

    def save_download(self, name: str, b64: str) -> str | None:
        try:
            data = base64.b64decode(b64 or "", validate=False)
        except (binascii.Error, ValueError):
            self.report_error("The download was damaged.")
            return None
        target = self._ask_save_path(safe_filename(name))
        if not target:
            return None
        Path(target).write_bytes(data)
        return str(target)

    def open_external(self, url: str) -> bool:
        if not is_external(str(url)):
            return False
        self._open_url(str(url))
        return True

    def dismiss_update(self, version: str) -> None:
        """Skip this version: no more notices until a newer one."""
        if self._on_dismiss_update:
            self._on_dismiss_update(str(version))

    def install_update(self) -> None:
        if self._on_install_update:
            self._on_install_update()

    def update_later(self) -> None:
        if self._on_update_later:
            self._on_update_later()

    def report_error(self, message: str) -> None:
        if self._on_error:
            self._on_error(str(message))

    def restart_engine(self) -> bool:
        """From the "engine stopped" page: start the UI server again."""
        if self._on_restart_engine is None:
            return False
        self._on_restart_engine()
        return True

    # native file pickers (the SSIS import panel)

    def pick_file(self, filters: list[str] | None = None) -> str | None:
        """Show the native open dialog; returns the absolute path picked, or None."""
        return self._pick("file", [str(f) for f in filters or [] if PATTERN_RE.match(str(f))])

    def pick_folder(self) -> str | None:
        return self._pick("folder", [])

    def _pick(self, kind: str, filters: list[str]) -> str | None:
        if self._ask_open_path is None:
            return None
        path = self._ask_open_path(kind, filters)
        if not path:
            return None
        path = str(Path(path).resolve())
        self._picked.add(path)
        return path

    # project folders

    def pick_project_folder(self) -> str | None:
        """Native folder dialog for project folders and path maps; the folder picked may then
        be used as an import destination or added to the project list."""
        from d365tool import projects

        path = self._pick("folder", [])
        if path:
            projects.grant(path)
        return path

    def reveal(self, path: str) -> bool:
        """Show a folder or file inside the jobs folder, a listed project or the run logs in
        Finder / Explorer / the file manager (a file: selected in its folder); others are
        refused."""
        from d365tool import projects

        try:
            p = Path(str(path)).expanduser().resolve()
        except (OSError, ValueError):
            return False
        roots = [Path(e.path).resolve() for e in projects.Registry().list()]
        roots += [Path(d).resolve() for d in (self._jobs_dir, self._logs_dir) if d is not None]
        known = any(p == r or p.is_relative_to(r) for r in roots)
        if not known or not (p.is_dir() or p.is_file()):
            return False
        self._open_folder(p)
        return True

    def stage_ssis(self, path: str) -> dict[str, str]:
        """Copy a file or folder just picked into the jobs folder's SSIS upload area;
        returns its ref for the import panel (only paths picked in a dialog are copied)."""
        from d365tool.ui.ssisimport import PickError, stage_local

        resolved = str(Path(str(path)).resolve())
        if resolved not in self._picked or self._jobs_dir is None:
            return {"error": "Pick the file again with Browse."}
        try:
            staged = stage_local(Path(resolved), self._jobs_dir)
        except (PickError, OSError) as e:
            return {"error": str(e)}
        rel = staged.resolve().relative_to(self._jobs_dir.resolve()).as_posix()
        return {"ref": f"jobs:{rel}", "name": staged.name}
