"""Check GitHub Releases for a newer version. Downloading and installing is in installer.py."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from d365tool import __version__
from d365tool.desktop.state import Settings
from d365tool.store.versions import version_key

CHECK_INTERVAL = 24 * 3600
# On launch: check when the last check is older than this.
LAUNCH_INTERVAL = 3600
__all__ = ["Asset", "Release", "check", "fetch_latest", "is_newer", "version_key"]


@dataclass
class Asset:
    name: str
    url: str
    size: int = 0


@dataclass
class Release:
    version: str
    url: str
    name: str = ""
    assets: list[Asset] = field(default_factory=list)


def is_newer(candidate: str, current: str = __version__) -> bool:
    return version_key(candidate) > version_key(current)


def due(settings: Settings, now: float | None = None, interval: float = CHECK_INTERVAL) -> bool:
    """`check_updates` is the "check on start" switch; checks are at least `interval` apart."""
    now = time.time() if now is None else now
    return settings.check_updates and now - settings.last_update_check >= interval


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
        assets=_assets(data.get("assets")),
    )


def _assets(raw: Any) -> list[Asset]:
    out: list[Asset] = []
    for a in raw if isinstance(raw, list) else []:
        if isinstance(a, dict) and a.get("name") and a.get("browser_download_url"):
            size = a.get("size")
            out.append(
                Asset(
                    name=str(a["name"]),
                    url=str(a["browser_download_url"]),
                    size=size if isinstance(size, int) and size > 0 else 0,
                )
            )
    return out


def check(
    settings: Settings,
    *,
    force: bool = False,
    current: str = __version__,
    interval: float = CHECK_INTERVAL,
) -> Release | None:
    """A newer release worth telling the user about, else None. Records the check time."""
    if not force and not due(settings, interval=interval):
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
