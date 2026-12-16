"""Check GitHub Releases for a newer version. Never downloads or installs anything."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

import httpx

from d365tool import __version__
from d365tool.desktop.state import Settings

CHECK_INTERVAL = 24 * 3600
_PRE_ORDER = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "rc": 3, "c": 3}
_VERSION_RE = re.compile(
    r"^\s*v?(?P<rel>\d+(?:\.\d+)*)"
    r"(?:[-_.]?(?P<pre>dev|alpha|beta|rc|a|b|c)[-_.]?(?P<pren>\d*))?"
    r"(?:[-_.]?dev[-_.]?(?P<devn>\d*))?",
    re.IGNORECASE,
)


@dataclass
class Release:
    version: str
    url: str
    name: str = ""


def version_key(text: str) -> tuple:
    """Sortable key for 1.2, v1.2.3, 0.1.0rc1, 0.1.0.dev0 (dev < a < b < rc < final)."""
    m = _VERSION_RE.match(text or "")
    if not m:
        return ((0,), -1, 0)
    rel = tuple(int(p) for p in m.group("rel").split("."))
    while len(rel) > 1 and rel[-1] == 0:
        rel = rel[:-1]
    pre, devn = m.group("pre"), m.group("devn")
    if pre:
        stage = _PRE_ORDER[pre.lower()]
        num = int(m.group("pren") or 0)
        if devn is not None:
            num -= 0.5
    elif devn is not None or (text and ".dev" in text.lower()):
        stage, num = -1, int(devn or 0)
    else:
        stage, num = 9, 0
    return (rel, stage, num)


def is_newer(candidate: str, current: str = __version__) -> bool:
    return version_key(candidate) > version_key(current)


def due(settings: Settings, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return settings.check_updates and now - settings.last_update_check >= CHECK_INTERVAL


def fetch_latest(url: str, timeout: float = 8.0) -> Release | None:
    """Latest release from a GitHub Releases API URL; None when unavailable (404, offline...)."""
    try:
        resp = httpx.get(
            url,
            timeout=timeout,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "d365tool-desktop"},
            follow_redirects=True,
        )
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if isinstance(data, list):
        data = next((r for r in data if not r.get("draft") and not r.get("prerelease")), None)
    if not isinstance(data, dict) or data.get("draft") or not data.get("tag_name"):
        return None
    return Release(
        version=str(data["tag_name"]).lstrip("vV"),
        url=str(data.get("html_url") or ""),
        name=str(data.get("name") or data["tag_name"]),
    )


def check(settings: Settings, *, force: bool = False, current: str = __version__) -> Release | None:
    """A newer release worth telling the user about, else None. Records the check time."""
    if not force and not due(settings):
        return None
    release = fetch_latest(settings.update_url)
    settings.last_update_check = time.time()
    try:
        settings.save()
    except OSError:
        pass
    if release is None or not is_newer(release.version, current):
        return None
    if not force and settings.skipped_version == release.version:
        return None
    return release
