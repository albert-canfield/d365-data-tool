"""Fakes for sign-in and the keyring (no Microsoft service or OS keychain is touched)."""

from __future__ import annotations

import time

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

USER = "ada@contoso.com"


class MemKeyring(KeyringBackend):
    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self.data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.data:
            raise PasswordDeleteError(username)
        del self.data[(service, username)]


@pytest.fixture
def mem_keyring():
    prev = keyring.get_keyring()
    kr = MemKeyring()
    keyring.set_keyring(kr)
    yield kr
    keyring.set_keyring(prev)


class FakeCred:
    """Stands in for InteractiveBrowserCredential / DeviceCodeCredential."""

    made: list[dict] = []
    username = USER

    def __init__(self, **kw):
        self.kw = kw
        FakeCred.made.append({"cls": type(self).__name__, **kw})

    def authenticate(self, scopes=None, **kw):
        from datetime import datetime

        from azure.identity import AuthenticationRecord

        cb = self.kw.get("prompt_callback")
        if cb:
            cb("https://microsoft.com/devicelogin", "CONTOSO1", datetime(2026, 1, 1, 12, 30))
        FakeCred.made[-1]["scopes"] = scopes
        return AuthenticationRecord(
            tenant_id="tid-contoso",
            client_id=self.kw["client_id"],
            authority="login.microsoftonline.com",
            home_account_id="uid.tid-contoso",
            username=self.username,
        )

    def get_token(self, *scopes, **kw):
        from azure.core.credentials import AccessToken

        return AccessToken(f"tok:{scopes[0]}", int(time.time()) + 3600)


class FakeDeviceCred(FakeCred):
    pass


@pytest.fixture
def fake_identity(monkeypatch):
    import azure.identity

    FakeCred.made = []
    monkeypatch.setattr(azure.identity, "InteractiveBrowserCredential", FakeCred)
    monkeypatch.setattr(azure.identity, "DeviceCodeCredential", FakeDeviceCred)
    return FakeCred
