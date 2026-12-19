from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ui import onboarding_fixtures  # noqa: E402
from ui.onboarding_fixtures import USER, FakeCred  # noqa: E402

from d365tool import auth  # noqa: E402
from d365tool.config import AuthMode, Profile, ProfileKind  # noqa: E402

fake_identity = onboarding_fixtures.fake_identity


def test_sign_in_saves_record_and_lists_account(fake_identity):
    rec = auth.sign_in("browser")
    assert rec.username == USER
    made = FakeCred.made[-1]
    assert made["cls"] == "FakeCred"
    assert made["client_id"] == auth.DEFAULT_PUBLIC_CLIENT_ID
    assert made["scopes"] == ["https://globaldisco.crm.dynamics.com/.default"]
    assert "cache_persistence_options" in made
    assert made["cache_persistence_options"].name == auth.CACHE_NAME
    loaded = auth.load_auth_record(auth.DEFAULT_PUBLIC_CLIENT_ID)
    assert loaded is not None and loaded.username == USER
    assert auth.load_auth_record(auth.DEFAULT_PUBLIC_CLIENT_ID, USER).home_account_id
    assert auth.load_auth_record("other-app") is None
    accts = auth.list_accounts()
    assert accts == [
        {
            "username": USER,
            "client_id": auth.DEFAULT_PUBLIC_CLIENT_ID,
            "tenant_id": "tid-contoso",
            "authority": "login.microsoftonline.com",
        }
    ]
    auth.forget_account(auth.DEFAULT_PUBLIC_CLIENT_ID, USER)
    assert auth.list_accounts() == []


def test_device_code_and_custom_app(fake_identity):
    seen = []
    rec = auth.sign_in(
        "device-code",
        client_id="11111111-2222-3333-4444-555555555555",
        tenant="contoso.onmicrosoft.com",
        cloud="usgov",
        prompt_callback=lambda uri, code, exp: seen.append((uri, code)),
    )
    made = FakeCred.made[-1]
    assert made["cls"] == "FakeDeviceCred"
    assert made["tenant_id"] == "contoso.onmicrosoft.com"
    assert made["authority"] == "login.microsoftonline.us"
    assert made["scopes"] == ["https://globaldisco.crm.microsoftdynamics.us/.default"]
    assert seen == [("https://microsoft.com/devicelogin", "CONTOSO1")]
    assert rec.client_id == "11111111-2222-3333-4444-555555555555"


def test_build_credential_reuses_saved_sign_in(fake_identity):
    auth.sign_in("browser")
    p = Profile(url="https://contoso.crm.dynamics.com", auth=AuthMode.BROWSER, account=USER)
    auth.build_credential(p)
    made = FakeCred.made[-1]
    assert made["authentication_record"].username == USER
    assert "authority" not in made and "disable_automatic_authentication" not in made
    # without an account the most recent sign-in for the app is used
    auth.build_credential(p.model_copy(update={"account": None}))
    assert FakeCred.made[-1]["authentication_record"].username == USER
    # a device-code profile shares the same saved sign-in
    auth.build_credential(p.model_copy(update={"auth": AuthMode.DEVICE_CODE}))
    assert FakeCred.made[-1]["cls"] == "FakeDeviceCred"
    assert FakeCred.made[-1]["authentication_record"].username == USER


def test_build_credential_without_sign_in(fake_identity):
    p = Profile(url="https://contoso.crm.microsoftdynamics.us", auth=AuthMode.BROWSER, tenant="t")
    auth.build_credential(p)
    made = FakeCred.made[-1]
    assert "authentication_record" not in made
    assert made["authority"] == "login.microsoftonline.us" and made["tenant_id"] == "t"


def test_browser_sign_in_offers_the_profile_account(fake_identity):
    p = Profile(
        url="https://contoso.crm.dynamics.com", auth=AuthMode.BROWSER, tenant="t", account=USER
    )
    auth.build_credential(p)
    assert FakeCred.made[-1]["login_hint"] == USER
    auth.build_credential(p.model_copy(update={"account": None}))
    assert "login_hint" not in FakeCred.made[-1]


def test_silent_only(fake_identity):
    auth.interactive_credential(AuthMode.BROWSER, silent_only=True)
    assert FakeCred.made[-1]["disable_automatic_authentication"] is True


@pytest.mark.parametrize(
    ("url", "cloud"),
    [
        ("https://contoso.crm.dynamics.com", "public"),
        ("https://contoso.crm4.dynamics.com", "public"),
        ("https://contoso.crm9.dynamics.com", "gcc"),
        ("https://contoso.crm.microsoftdynamics.us", "usgov"),
        ("https://contoso.crm.appsplatform.us", "dod"),
        ("https://contoso.crm.dynamics.cn", "china"),
        ("https://contoso.operations.dynamics.com", "public"),
    ],
)
def test_cloud_for_url(url, cloud):
    assert auth.cloud_for_url(url) == cloud


def test_bc_scope_unchanged():
    p = Profile(kind=ProfileKind.BC, tenant="t", environment="production", url="")
    assert auth.scope_for(p) == "https://api.businesscentral.dynamics.com/.default"


def test_corrupt_record_is_ignored(fake_identity):
    d = auth.accounts_dir()
    d.mkdir(parents=True)
    (d / f"{auth.DEFAULT_PUBLIC_CLIENT_ID}__x.json").write_text("not json")
    assert auth.load_auth_record(auth.DEFAULT_PUBLIC_CLIENT_ID) is None
