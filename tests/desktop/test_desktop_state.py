from __future__ import annotations

import json

from d365tool.desktop.state import (
    DEFAULT_WIDTH,
    MIN_WIDTH,
    Settings,
    WindowState,
    clamp_zoom,
    next_zoom,
)


def test_window_state_round_trip(home):
    st = WindowState(width=1400, height=900, x=50, y=60, maximized=True, zoom=1.25)
    st.save()
    assert WindowState.path().parent.parent == home / "data"
    got = WindowState.load()
    assert (got.width, got.height, got.x, got.y, got.maximized, got.zoom) == (
        1400,
        900,
        50,
        60,
        True,
        1.25,
    )


def test_window_state_defaults_and_bad_file(tmp_path):
    p = tmp_path / "window.json"
    assert WindowState.load(p).width == DEFAULT_WIDTH
    p.write_text("not json", encoding="utf-8")
    assert WindowState.load(p).x is None
    p.write_text(json.dumps({"width": 10, "height": "x", "zoom": 99}), encoding="utf-8")
    st = WindowState.load(p)
    assert st.width == MIN_WIDTH and st.zoom == 2.0


def test_window_fits_screen():
    screens = [(0, 0, 1440, 900), (1440, 0, 1920, 1080)]
    assert WindowState(x=100, y=100).fits(screens)
    assert WindowState(x=2000, y=50).fits(screens)
    assert not WindowState(x=5000, y=50).fits(screens)
    assert not WindowState().fits(screens)


def test_zoom_steps():
    assert next_zoom(1.0, 1) == 1.1
    assert next_zoom(1.0, -1) == 0.9
    assert next_zoom(1.3, 0) == 1.0
    assert next_zoom(2.0, 1) == 2.0
    assert clamp_zoom(0.1) == 0.67


def test_settings_keep_unknown_keys(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"update_url": "https://example.test/r", "theme": "dark"}))
    st = Settings.load(p)
    assert st.update_url == "https://example.test/r"
    st.skipped_version = "1.2.0"
    st.save(p)
    raw = json.loads(p.read_text())
    assert raw["theme"] == "dark" and raw["skipped_version"] == "1.2.0"
