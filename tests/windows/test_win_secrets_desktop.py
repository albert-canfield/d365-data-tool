"""Credential Manager size limits, WebView2 detection and the default jobs folder."""

from __future__ import annotations

import keyring
import pytest
from typer.testing import CliRunner

from d365tool import config
from d365tool.config import ConfigError, delete_secret, resolve_secret, store_secret
from d365tool.desktop import native

REF = "keychain:d365tool/big"


class WinCredentialManager:
    """In-memory keyring that refuses blobs over 2560 bytes, as Windows does."""

    def __init__(self, limit: int | None = 2560):
        self.limit = limit
        self.items: dict[tuple[str, str], str] = {}

    def set_password(self, service, account, value):
        if self.limit is not None and len(value.encode("utf-16-le")) > self.limit:
            raise OSError(1783, "CredWrite", "The stub received bad data.")
        self.items[(service, account)] = value

    def get_password(self, service, account):
        return self.items.get((service, account))

    def delete_password(self, service, account):
        from keyring.errors import PasswordDeleteError

        if (service, account) not in self.items:
            raise PasswordDeleteError(account)
        del self.items[(service, account)]


@pytest.fixture
def vault(monkeypatch):
    v = WinCredentialManager()
    for name in ("set_password", "get_password", "delete_password"):
        monkeypatch.setattr(keyring, name, getattr(v, name))
    return v


def test_large_secret_is_split_on_windows(on_windows, vault):
    pem = "-----BEGIN PRIVATE KEY-----\n" + "Q" * 5000 + "\n-----END PRIVATE KEY-----\n"
    store_secret(REF, pem)
    assert len(vault.items) > 2
    assert all(len(v.encode("utf-16-le")) <= 2560 for v in vault.items.values())
    assert resolve_secret(REF) == pem
    store_secret(REF, "short")  # replacing it drops the old pieces
    assert vault.items == {("d365tool", "big"): "short"}
    store_secret(REF, pem)
    delete_secret(REF)
    assert vault.items == {}


def test_small_secrets_stay_in_one_entry(on_windows, vault):
    store_secret(REF, "s3cret")
    assert vault.items == {("d365tool", "big"): "s3cret"}
    assert resolve_secret(REF) == "s3cret"


def test_missing_piece_is_reported(on_windows, vault):
    store_secret(REF, "x" * 4000)
    del vault.items[("d365tool", "big#1")]
    with pytest.raises(ConfigError, match="incomplete"):
        resolve_secret(REF)


def test_other_platforms_store_large_secrets_whole(on_posix, monkeypatch):
    v = WinCredentialManager(limit=None)
    for name in ("set_password", "get_password", "delete_password"):
        monkeypatch.setattr(keyring, name, getattr(v, name))
    store_secret(REF, "z" * 5000)
    assert list(v.items) == [("d365tool", "big")]
    assert resolve_secret(REF) == "z" * 5000


def test_profile_add_store_secret_uses_the_chunking_store(on_windows, vault, monkeypatch):
    from d365tool.cli import app

    big = "t" * 3000
    r = CliRunner().invoke(
        app,
        ["profile", "add", "sp", "--url", "https://x.crm.dynamics.com", "--store-secret"],
        input=big + "\n",
    )
    assert r.exit_code == 0, r.output
    assert resolve_secret("keychain:d365tool/sp") == big
    assert config.load_profiles()["sp"]


class FakeRegistry:
    HKEY_LOCAL_MACHINE, HKEY_CURRENT_USER = "HKLM", "HKCU"

    def __init__(self, values: dict[tuple[str, str], str]):
        self.values = values

    def OpenKey(self, hive, path):  # noqa: N802
        if (hive, path) not in self.values:
            raise FileNotFoundError(path)
        value = self.values[(hive, path)]

        class Key:
            def __enter__(self):
                return value

            def __exit__(self, *e):
                return False

        return Key()

    def QueryValueEx(self, key, name):  # noqa: N802
        assert name == "pv"
        return key, 1


CLIENT = native.WEBVIEW2_CLIENT


@pytest.mark.parametrize(
    "where",
    [
        ("HKLM", f"SOFTWARE\\WOW6432Node\\Microsoft\\EdgeUpdate\\Clients\\{CLIENT}"),
        ("HKLM", f"SOFTWARE\\Microsoft\\EdgeUpdate\\Clients\\{CLIENT}"),
        ("HKCU", f"Software\\Microsoft\\EdgeUpdate\\Clients\\{CLIENT}"),
    ],
)
def test_webview2_found(where):
    assert native.webview2_version(FakeRegistry({where: "120.0.2210.91"})) == "120.0.2210.91"
    assert native.webview2_problem("win32", FakeRegistry({where: "120.0.2210.91"})) is None


def test_webview2_missing_or_uninstalled():
    gone = ("HKLM", f"SOFTWARE\\WOW6432Node\\Microsoft\\EdgeUpdate\\Clients\\{CLIENT}")
    assert native.webview2_version(FakeRegistry({})) is None
    assert native.webview2_version(FakeRegistry({gone: "0.0.0.0"})) is None
    msg = native.webview2_problem("win32", FakeRegistry({}))
    assert msg and "WebView2 Runtime" in msg and native.WEBVIEW2_URL in msg


def test_webview2_not_checked_elsewhere():
    assert native.webview2_problem("darwin") is None


def test_packaged_app_explains_missing_webview2(monkeypatch):
    from d365tool.desktop import __main__ as entry

    shown: list[str] = []
    monkeypatch.setattr(native, "webview2_problem", lambda: native.WEBVIEW2_MISSING)
    monkeypatch.setattr(native, "show_message", lambda title, text, **kw: shown.append(text))
    assert entry.main([]) == 1
    assert shown == [native.WEBVIEW2_MISSING]


def test_jobs_folder_falls_back_when_documents_is_blocked(monkeypatch, tmp_path, home):
    import platformdirs

    from d365tool.desktop import default_jobs_dir

    blocked = tmp_path / "Documents"
    blocked.write_text("not a folder", encoding="utf-8")  # mkdir under it fails
    monkeypatch.setattr(platformdirs, "user_documents_dir", lambda: str(blocked))
    d = default_jobs_dir()
    assert d == home / "data" / "Jobs" and d.is_dir()


def test_jobs_folder_in_documents(monkeypatch, tmp_path):
    import platformdirs

    from d365tool.desktop import FOLDER_NAME, default_jobs_dir

    monkeypatch.setattr(platformdirs, "user_documents_dir", lambda: str(tmp_path / "OneDrive"))
    assert default_jobs_dir() == tmp_path / "OneDrive" / FOLDER_NAME / "Jobs"
