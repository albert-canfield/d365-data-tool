from __future__ import annotations

import httpx
import pytest
import respx

from d365tool.desktop import RELEASES_API, updates
from d365tool.desktop.state import Settings


@pytest.mark.parametrize(
    ("newer", "older"),
    [
        ("0.2.0", "0.1.0"),
        ("0.1.0", "0.1.0.dev0"),
        ("v1.0.0", "1.0.0rc1"),
        ("1.0.0rc2", "1.0.0rc1"),
        ("1.0.0rc1", "1.0.0b3"),
        ("1.0.0b1", "1.0.0a5"),
        ("1.10.0", "1.9.9"),
        ("2", "1.99"),
    ],
)
def test_version_order(newer, older):
    assert updates.is_newer(newer, older)
    assert not updates.is_newer(older, newer)


def test_equal_versions():
    assert not updates.is_newer("1.0", "1.0.0")
    assert not updates.is_newer("v0.1.0", "0.1.0")


@respx.mock
def test_404_is_skipped_quietly(home):
    respx.get(RELEASES_API).mock(return_value=httpx.Response(404, json={"message": "Not Found"}))
    st = Settings()
    assert updates.check(st, current="0.1.0") is None
    assert st.last_update_check > 0


@respx.mock
def test_network_error_is_skipped(home):
    respx.get(RELEASES_API).mock(side_effect=httpx.ConnectError("offline"))
    assert updates.check(Settings(), force=True, current="0.1.0") is None


@respx.mock
def test_newer_release_found_and_throttled(home):
    route = respx.get(RELEASES_API).mock(
        return_value=httpx.Response(
            200,
            json={"tag_name": "v0.3.0", "html_url": "https://github.com/x/y/releases/v0.3.0"},
        )
    )
    st = Settings()
    rel = updates.check(st, current="0.1.0")
    assert rel is not None and rel.version == "0.3.0" and rel.url.endswith("v0.3.0")
    assert updates.check(st, current="0.1.0") is None  # checked less than a day ago
    assert route.call_count == 1
    assert updates.check(st, force=True, current="0.1.0") is not None
    assert updates.check(Settings.load(), force=True, current="0.3.0") is None


@respx.mock
def test_skipped_version_is_not_shown_again(home):
    respx.get(RELEASES_API).mock(
        return_value=httpx.Response(200, json={"tag_name": "0.3.0", "html_url": "u"})
    )
    st = Settings(skipped_version="0.3.0")
    assert updates.check(st, current="0.1.0") is None


@respx.mock
def test_custom_url_and_disabled(home):
    respx.get("https://example.test/latest").mock(
        return_value=httpx.Response(200, json={"tag_name": "9.0", "html_url": "u", "draft": True})
    )
    st = Settings(update_url="https://example.test/latest")
    assert updates.check(st, force=True, current="0.1.0") is None  # drafts are ignored
    assert not updates.due(Settings(check_updates=False))


def test_launch_checks_when_the_last_check_is_over_an_hour_old(home):
    import time

    st = Settings(last_update_check=time.time() - 2 * 3600)
    assert updates.due(st, interval=updates.LAUNCH_INTERVAL)
    assert not updates.due(st)  # the daily check isn't due yet
    st.last_update_check = time.time() - 600
    assert not updates.due(st, interval=updates.LAUNCH_INTERVAL)
