"""Small JSON files the desktop app keeps in its data folder: window geometry and settings."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from d365tool.desktop import RELEASES_API, desktop_dir
from d365tool.oscompat import atomic_write_text

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 820
MIN_WIDTH = 800
MIN_HEIGHT = 560


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(data, indent=2))


@dataclass
class WindowState:
    width: int = DEFAULT_WIDTH
    height: int = DEFAULT_HEIGHT
    x: int | None = None
    y: int | None = None
    maximized: bool = False
    zoom: float = 1.0

    @classmethod
    def path(cls) -> Path:
        return desktop_dir() / "window.json"

    @classmethod
    def load(cls, path: Path | None = None) -> WindowState:
        raw = _read(path or cls.path())
        st = cls()
        for key in ("width", "height", "x", "y"):
            v = raw.get(key)
            if isinstance(v, int | float) and not isinstance(v, bool):
                setattr(st, key, int(v))
        st.maximized = bool(raw.get("maximized", False))
        z = raw.get("zoom")
        if isinstance(z, int | float) and not isinstance(z, bool):
            st.zoom = clamp_zoom(float(z))
        st.width = max(MIN_WIDTH, st.width)
        st.height = max(MIN_HEIGHT, st.height)
        return st

    def save(self, path: Path | None = None) -> None:
        _write(path or self.path(), asdict(self))

    def fits(self, screens: list[tuple[int, int, int, int]]) -> bool:
        """True when the saved position puts the title bar on one of the screens (x, y, w, h)."""
        if self.x is None or self.y is None:
            return False
        for sx, sy, sw, sh in screens:
            if sx <= self.x + 40 < sx + sw and sy <= self.y + 10 < sy + sh:
                return True
        return False


ZOOM_STEPS = (0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0)


def clamp_zoom(z: float) -> float:
    return min(ZOOM_STEPS[-1], max(ZOOM_STEPS[0], round(z, 2)))


def next_zoom(z: float, direction: int) -> float:
    if direction == 0:
        return 1.0
    if direction > 0:
        return next((s for s in ZOOM_STEPS if s > z + 1e-6), ZOOM_STEPS[-1])
    return next((s for s in reversed(ZOOM_STEPS) if s < z - 1e-6), ZOOM_STEPS[0])


@dataclass
class Settings:
    update_url: str = RELEASES_API
    # Check for a newer version when the packaged app starts (at most once a day).
    check_updates: bool = True
    last_update_check: float = 0.0
    skipped_version: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def path(cls) -> Path:
        return desktop_dir() / "settings.json"

    @classmethod
    def load(cls, path: Path | None = None) -> Settings:
        raw = _read(path or cls.path())
        st = cls()
        if isinstance(raw.get("update_url"), str) and raw["update_url"].strip():
            st.update_url = raw["update_url"].strip()
        st.check_updates = bool(raw.get("check_updates", True))
        if isinstance(raw.get("last_update_check"), int | float):
            st.last_update_check = float(raw["last_update_check"])
        if isinstance(raw.get("skipped_version"), str):
            st.skipped_version = raw["skipped_version"]
        known = {"update_url", "check_updates", "last_update_check", "skipped_version"}
        st.extra = {k: v for k, v in raw.items() if k not in known}
        return st

    def save(self, path: Path | None = None) -> None:
        data = {k: v for k, v in asdict(self).items() if k != "extra"}
        _write(path or self.path(), {**self.extra, **data})
