"""Per-environment sign-in state and "Sign in again" with the environment's own settings."""

from __future__ import annotations

import json
import threading

import onboarding_fixtures
import pytest
from conftest import TOKEN
from onboarding_fixtures import USER, FakeCred
from typer.testing import CliRunner

from d365tool import auth
from d365tool.config import AuthMode, Profile, load_profiles, save_profiles
from d365tool.jobs.control import StoreRunControl
from d365tool.store import open_store

H = {"X-CSRF-Token": TOKEN, "HX-Request": "true"}
URL = "https://contoso-uat.crm11.dynamics.com"
APP = "11111111-2222-3333-4444-555555555555"
TOKEN_ERR = (
    "HTTP 401 TokenError: could not get an access token for contoso-uat.crm11.dynamics.com: "
    "Authentication failed:. Sign in again (or fix the profile's credentials), then resume the run"
)

fake_identity = onboarding_fixtures.fake_identity


def browser_profile(**kw) -> Profile:
    return Profile(
        url=URL, auth=AuthMode.BROWSER, tenant="contoso.onmicrosoft.com", account=USER, **kw
    )


@pytest.fixture
def uat(client):
    profiles = load_profiles()
    profiles["uat"] = browser_profile()
    save_profiles(profiles)
    return client


def _signed_in(client_id: str = auth.DEFAULT_PUBLIC_CLIENT_ID) -> None:
    auth.sign_in("browser", client_id=client_id)


# the state check


def test_state_without_a_saved_sign_in_is_needed(fake_identity):
    s = auth.signin_state(browser_profile())
    assert s.state == "needed" and s.needed and USER in s.message
    assert FakeCred.made == []  # nothing to ask without a saved sign-in


def test_state_uses_the_cache_silently(fake_identity):
    _signed_in()
    FakeCred.made.clear()
    s = auth.signin_state(browser_profile())
    assert s.state == "ok" and s.username == USER
    made = FakeCred.made[-1]
    assert made["disable_automatic_authentication"] is True
    assert made["authentication_record"].username == USER
    assert made["tenant_id"] == "contoso.onmicrosoft.com"
    assert "login_hint" not in made


def test_state_expired_sign_in_is_needed(fake_identity, monkeypatch):
    from azure.identity import AuthenticationRequiredError

    _signed_in()

    def expired(self, *scopes, **kw):
        raise AuthenticationRequiredError(scopes, message="Interactive authentication is needed")

    monkeypatch.setattr(FakeCred, "get_token", expired)
    s = auth.signin_state(browser_profile())
    assert s.state == "needed" and "expired" in s.message


def test_state_offline_is_unknown(fake_identity, monkeypatch):
    from azure.core.exceptions import ClientAuthenticationError, ServiceRequestError

    _signed_in()

    def offline(self, *scopes, **kw):
        raise ServiceRequestError("no route to host")

    monkeypatch.setattr(FakeCred, "get_token", offline)
    assert auth.signin_state(browser_profile()).state == "unknown"

    def net(self, *scopes, **kw):
        raise ClientAuthenticationError("connection reset by peer")

    monkeypatch.setattr(FakeCred, "get_token", net)
    assert auth.signin_state(browser_profile()).state == "unknown"


def test_state_app_identity_needs_no_sign_in(fake_identity):
    p = Profile(
        url=URL,
        auth=AuthMode.SERVICE_PRINCIPAL,
        tenant="t",
        client_id=APP,
        secret_ref="keychain:d365tool/x",
    )
    s = auth.signin_state(p)
    assert s.state == "app" and "credentials" in s.message and FakeCred.made == []


def test_state_azure_cli(monkeypatch):
    import azure.identity
    from azure.identity import CredentialUnavailableError

    class Cli:
        ok = False

        def __init__(self, **kw):
            self.kw = kw

        def get_token(self, *scopes, **kw):
            if not Cli.ok:
                raise CredentialUnavailableError("Please run 'az login' to set up an account")
            return None

    monkeypatch.setattr(azure.identity, "AzureCliCredential", Cli)
    p = Profile(url=URL, auth=AuthMode.AZCLI, tenant="contoso.onmicrosoft.com")
    s = auth.signin_state(p)
    assert s.state == "cli" and "az login --tenant contoso.onmicrosoft.com" in s.message
    Cli.ok = True
    assert auth.signin_state(p).state == "ok"


@pytest.mark.parametrize(
    ("text", "hit"),
    [
        (TOKEN_ERR, True),
        (
            "stopped: 1 batch(es) in a row failed because Dataverse could not be used "
            "(no access token); resume the run when it is reachable again",
            True,
        ),  # fmt: skip
        ("Sign-in failed: AADSTS700082: The refresh token has expired", True),
        ("HTTP 400 0x80040203: Attribute 'name' is required", False),
        (None, False),
    ],
)
def test_token_error_detection(text, hit):
    assert auth.is_token_error(text) is hit


# signing in with the profile's own settings


def test_sign_in_profile_passes_its_settings(fake_identity):
    p = Profile(
        url="https://contoso.crm.microsoftdynamics.us",
        auth=AuthMode.BROWSER,
        tenant="contoso.onmicrosoft.us",
        client_id=APP,
        account=USER,
    )
    rec = auth.sign_in_profile(p)
    made = FakeCred.made[-1]
    assert made["cls"] == "FakeCred"
    assert made["client_id"] == APP and made["tenant_id"] == "contoso.onmicrosoft.us"
    assert made["authority"] == "login.microsoftonline.us" and made["login_hint"] == USER
    assert made["scopes"] == ["https://contoso.crm.microsoftdynamics.us/.default"]
    assert auth.load_auth_record(APP, USER) is not None and rec.username == USER
    auth.sign_in_profile(p, mode="device-code")
    assert FakeCred.made[-1]["cls"] == "FakeDeviceCred"
    assert "login_hint" not in FakeCred.made[-1]


def test_sign_in_profile_refuses_app_identities():
    p = Profile(url=URL, auth=AuthMode.MANAGED_IDENTITY)
    with pytest.raises(Exception, match="not an interactive sign-in"):
        auth.sign_in_profile(p)


# the Environments list and the edit form


def test_list_loads_each_state_lazily(uat):
    t = uat.get("/connections").text
    assert 'hx-get="/connections/uat/signin-state?i=Dataverse' in t
    assert 'hx-get="/connections/dev/signin-state?i=Dataverse' in t
    assert 'id="sa-Dataverse1"' in t and 'id="ss-Dataverse1"' in t
    # Test stays the default until the check says otherwise
    assert t.count("Sign in again</button>") == 0


def test_state_needed_swaps_test_for_sign_in_again(uat, fake_identity):
    r = uat.get("/connections/uat/signin-state?i=Dataverse2", headers=H)
    assert r.status_code == 200
    assert "sign-in needed" in r.text
    assert 'id="sa-Dataverse2"' in r.text and 'hx-swap-oob="true"' in r.text
    action = r.text.split('id="sa-Dataverse2"', 1)[1]
    assert 'hx-post="/connections/uat/signin"' in action and "Sign in again" in action
    assert "/connections/uat/test" not in action
    assert '"i": "Dataverse2"' in action and 'hx-target="#test-Dataverse2"' in action


def test_state_ok_shows_test(uat, fake_identity):
    _signed_in()
    r = uat.get("/connections/uat/signin-state?i=Dataverse2", headers=H)
    assert "signed in" in r.text and "sign-in needed" not in r.text
    action = r.text.split('id="sa-Dataverse2"', 1)[1]
    assert 'hx-post="/connections/uat/test"' in action and "Sign in again" not in action


def test_state_for_an_app_identity(uat):
    r = uat.get("/connections/dev/signin-state?i=Dataverse1", headers=H)
    assert "no sign-in needed" in r.text and 'hx-post="/connections/dev/test"' in r.text
    from d365tool.ui.onboarding_profiles import record_test

    record_test("dev", False, "AADSTS7000215: Invalid client secret provided")
    r = uat.get("/connections/dev/signin-state?i=Dataverse1", headers=H)
    assert "Fix its credentials in Edit" in r.text and "Sign in again" not in r.text


def test_state_edit_view_and_bad_input(uat, fake_identity):
    t = uat.get("/connections/uat/edit").text
    assert 'id="sa-edit"' in t and "/connections/uat/signin-state?view=edit" in t
    r = uat.get("/connections/uat/signin-state?view=edit&i=edit", headers=H)
    assert 'hx-target="#edit-test"' in r.text and "Sign in again" in r.text
    assert "Not signed in as" in r.text
    r = uat.get('/connections/uat/signin-state?i="><script>', headers=H)
    assert "<script>" not in r.text and 'id="sa-edit"' in r.text
    r = uat.get("/connections/nope/signin-state?i=x", headers=H)
    assert r.status_code == 200 and "nope" in r.text


def _wait_task(client):
    ob = client.app.state.onboarding
    task = max(ob.tasks._tasks.values(), key=lambda t: t.started)
    task.wait()
    return task


def test_sign_in_again_uses_the_profile_settings(uat, monkeypatch):
    seen = {}

    def fake_sign_in(mode, **kw):
        seen.update(kw, mode=mode)
        return type("R", (), {"username": USER})()

    monkeypatch.setattr(auth, "sign_in", fake_sign_in)
    assert uat.post("/connections/uat/signin", data={"view": "row"}).status_code == 403
    r = uat.post("/connections/uat/signin", data={"view": "row", "i": "Dataverse2", "csrf": TOKEN})
    assert r.status_code == 200 and 'id="signin-' in r.text
    task = _wait_task(uat)
    assert seen["mode"] == "browser" and seen["tenant"] == "contoso.onmicrosoft.com"
    assert seen["client_id"] == auth.DEFAULT_PUBLIC_CLIENT_ID and seen["cloud"] == "public"
    assert seen["login_hint"] == USER and seen["scopes"] == [f"{URL}/.default"]
    assert seen["expect_account"] == USER
    assert task.profile == "uat" and task.then["i"] == "Dataverse2"
    t = uat.get(f"/welcome/signin/{task.id}").text
    assert "Signed in again as" in t and USER in t
    # the row checks again (and so gets its Test button back)
    assert 'hx-get="/connections/uat/signin-state?view=row&amp;i=Dataverse2"' in t
    assert 'hx-target="#ss-Dataverse2"' in t and "/welcome/environments" not in t


def test_sign_in_again_with_a_code_instead(uat, monkeypatch):
    release = threading.Event()
    modes = []

    def fake_sign_in(mode, **kw):
        modes.append(mode)
        if mode == "browser":
            release.wait(5)
            raise RuntimeError("User canceled the sign-in")
        kw["prompt_callback"]("https://microsoft.com/devicelogin", "CONTOSO1", None)
        release.wait(5)
        return type("R", (), {"username": USER})()

    monkeypatch.setattr(auth, "sign_in", fake_sign_in)
    r = uat.post("/connections/uat/signin", data={"i": "Dataverse2"}, headers=H)
    assert "Sign in with a code instead" in r.text and f"as <strong>{USER}</strong>" in r.text
    r = uat.post(
        "/connections/uat/signin", data={"mode": "device-code", "i": "Dataverse2"}, headers=H
    )
    ob = uat.app.state.onboarding
    tasks = list(ob.tasks._tasks.values())
    assert len(tasks) == 2 and {t.mode for t in tasks} == {"browser", "device-code"}
    code = next(t for t in tasks if t.mode == "device-code")
    for _ in range(100):
        if code.device:
            break
        threading.Event().wait(0.02)
    assert "CONTOSO1" in uat.get(f"/welcome/signin/{code.id}").text
    release.set()
    for t in tasks:
        t.wait()
    assert sorted(modes) == ["browser", "device-code"]


def test_sign_in_again_as_another_account_is_refused(uat, fake_identity, monkeypatch):
    monkeypatch.setattr(FakeCred, "username", "bob@fabrikam.com")
    uat.post("/connections/uat/signin", data={"i": "Dataverse2"}, headers=H)
    task = _wait_task(uat)
    assert task.status == "error"
    t = uat.get(f"/welcome/signin/{task.id}").text.replace("&#39;", "'")
    assert f"You signed in as bob@fabrikam.com, but this environment uses {USER}" in t
    assert f"Sign in again and choose {USER}" in t and "Use another account" in t
    # not saved, so it never stands in for the environment's sign-in
    assert auth.list_accounts() == []
    assert FakeCred.made[-1]["login_hint"] == USER


def test_wrong_tenant_error_reads_plainly(uat, monkeypatch):
    def refused(mode, **kw):
        raise RuntimeError(
            "AADSTS50020: Selected user account does not exist in tenant 'Fabrikam' and "
            "cannot access the application '04b07795-8ddb-461a-bbee-02f9e1bf7b46' in that "
            "tenant. The account needs to be added as an external user in the tenant first."
        )

    monkeypatch.setattr(auth, "sign_in", refused)
    uat.post("/connections/uat/signin", data={"i": "Dataverse2"}, headers=H)
    t = uat.get(f"/welcome/signin/{_wait_task(uat).id}").text.replace("&#39;", "'")
    assert "belongs to another organisation" in t and f"choose {USER}" in t
    assert "Use another account" in t and "AADSTS50020" not in t
    # the generic Welcome sign-in says the same, without an account to name
    uat.post("/welcome/signin", data={"csrf": TOKEN, "mode": "browser"})
    t = uat.get(f"/welcome/signin/{_wait_task(uat).id}").text.replace("&#39;", "'")
    assert "belongs to another organisation" in t and "Use another account" in t


def test_wrong_account_checks(fake_identity, monkeypatch):
    tid = "6f1c0d2e-1111-2222-3333-444455556666"
    monkeypatch.setattr(FakeCred, "username", "bob@fabrikam.com")
    with pytest.raises(auth.WrongAccountError, match="uses ada@contoso.com"):
        auth.sign_in("browser", expect_account=USER)
    monkeypatch.setattr(FakeCred, "username", "ADA@contoso.com")
    with pytest.raises(auth.WrongAccountError, match=f"this environment is in tenant {tid}"):
        auth.sign_in("browser", tenant=tid, expect_account=USER)
    assert auth.list_accounts() == []
    # same account (case aside), tenant given by name: accepted and saved
    auth.sign_in("browser", tenant="contoso.onmicrosoft.com", expect_account=USER)
    assert len(auth.list_accounts()) == 1
    assert auth.wrong_account_message("HTTP 400 bad request") is None


def test_describe_error_maps_wrong_tenant():
    from azure.core.exceptions import ClientAuthenticationError

    from d365tool.ui.app import describe_error

    e = ClientAuthenticationError(
        "AADSTS50020: Selected user account does not exist in tenant 'Fabrikam'"
    )
    assert "belongs to another organisation" in describe_error(e)


def test_run_as_never_affects_sign_in(uat, fake_identity):
    from d365tool.config import RunAs

    profiles = load_profiles()
    runas = RunAs(id="9d0e1f2a-0000-1111-2222-333344445555", name="Integration - Data Tools")
    profiles["uat"] = browser_profile(impersonate=runas)
    save_profiles(profiles)
    settings = auth.profile_sign_in(profiles["uat"])
    assert settings["login_hint"] == USER and settings["expect_account"] == USER
    r = uat.get("/connections/uat/signin-state?i=Dataverse2", headers=H)
    assert f'title="Sign in as {USER}; requests then act as Integration - Data Tools' in r.text
    uat.post("/connections/uat/signin", data={"i": "Dataverse2"}, headers=H)
    task = _wait_task(uat)
    assert task.status == "done", task.error
    made = FakeCred.made[-1]
    assert made["login_hint"] == USER and "9d0e1f2a" not in json.dumps(made, default=str)
    t = uat.get(f"/welcome/signin/{task.id}").text
    assert f"Signed in again as <strong>{USER}</strong>" in t
    assert "requests act as Integration - Data Tools (Run as)" in t


def test_sign_in_again_refuses_other_auth(uat, monkeypatch):
    monkeypatch.setattr(auth, "sign_in", lambda *a, **kw: pytest.fail("no sign-in expected"))
    r = uat.post("/connections/dev/signin", data={"i": "Dataverse1"}, headers=H)
    assert r.status_code == 200 and "app&#39;s own credentials" in r.text
    r = uat.post("/connections/nope/signin", data={}, headers=H)
    assert r.status_code == 200 and 'class="msg err"' in r.text


# where a token error shows up


def _token_failed_run(profile: str) -> int:
    with open_store(profile) as s:
        ctl = StoreRunControl.start(s, "job", "contoso-accounts", heartbeat=False)
        s.set_run_detail(int(ctl.run_id), json.dumps({"errors": [TOKEN_ERR]}))
        ctl.close()
        return int(ctl.run_id)


def test_run_page_offers_sign_in_again(uat, monkeypatch):
    rid = _token_failed_run("uat")
    t = uat.get(f"/runs/{rid}?profile=uat").text
    assert "could not get an access token" in t
    offer = t.split('class="signin-offer"', 1)[1].split('id="sio-out-', 1)[0]
    assert 'hx-post="/connections/uat/signin"' in offer and "Sign in again" in offer
    assert '"view": "run"' in offer and f'"run": "{rid}"' in offer and '"resumable": "1"' in offer

    monkeypatch.setattr(auth, "sign_in", lambda mode, **kw: type("R", (), {"username": USER})())
    uat.post(
        "/connections/uat/signin",
        data={"view": "run", "i": f"run{rid}", "run": str(rid), "resumable": "1"},
        headers=H,
    )
    task = _wait_task(uat)
    t = uat.get(f"/welcome/signin/{task.id}").text
    assert "Signed in again as" in t and "Resume the run" in t
    assert f'hx-post="/runs/{rid}/resume?profile=uat&amp;ev_page=1"' in t
    assert 'hx-target="#run-live"' in t and 'name="view" value="detail"' in t


def test_run_page_for_app_identity_says_fix_credentials(uat):
    rid = _token_failed_run("dev")
    t = uat.get(f"/runs/{rid}?profile=dev").text
    offer = t.split('class="signin-offer"', 1)[1]
    assert "secret or certificate" in offer.split("</div>", 1)[0]
    assert 'hx-post="/connections/dev/signin"' not in t


def test_run_page_without_token_error_has_no_offer(uat):
    with open_store("uat") as s:
        ctl = StoreRunControl.start(s, "job", "contoso-accounts", heartbeat=False)
        s.set_run_detail(int(ctl.run_id), json.dumps({"errors": ["a CSV column is missing"]}))
        ctl.close()
    assert 'class="signin-offer"' not in uat.get(f"/runs/{ctl.run_id}?profile=uat").text


def test_task_card_offers_sign_in_again(uat):
    from types import SimpleNamespace

    ui = uat.app.state.ui
    t = SimpleNamespace(
        id="abc",
        kind="run",
        job_name="accounts",
        profile="uat",
        profile_config=browser_profile(),
        done=True,
        status="error",
        error=TOKEN_ERR,
        run_id=None,
        reason=None,
    )
    html = ui.templates.get_template("_task.html").render(
        t=t, rep=None, events=[], stats=None, csrf=TOKEN, profiles=load_profiles()
    )
    assert 'hx-post="/connections/uat/signin"' in html and '"view": "task"' in html


# the CLI


def test_cli_login_signs_in_with_the_profile(home, monkeypatch, fake_identity):
    from d365tool.cli import app

    save_profiles({"uat": browser_profile(client_id=APP)})
    res = CliRunner().invoke(app, ["auth", "login", "-p", "uat"])
    assert res.exit_code == 0, res.output
    assert f"Signed in as {USER}" in res.output
    made = FakeCred.made[-1]
    assert made["client_id"] == APP and made["login_hint"] == USER
    assert made["tenant_id"] == "contoso.onmicrosoft.com"
    # signed in already: nothing to do (unless --force)
    FakeCred.made.clear()
    res = CliRunner().invoke(app, ["auth", "login", "-p", "uat"])
    assert res.exit_code == 0 and "Nothing to do" in res.output
    assert all("authentication_record" in m for m in FakeCred.made)
    res = CliRunner().invoke(app, ["auth", "login", "-p", "uat", "--force", "--code"])
    assert res.exit_code == 0 and "CONTOSO1" in res.output
    assert FakeCred.made[-1]["cls"] == "FakeDeviceCred"


def test_cli_login_explains_other_auth(home):
    from d365tool.cli import app

    save_profiles({"cli": Profile(url=URL, auth=AuthMode.AZCLI, tenant="t1")})
    res = CliRunner().invoke(app, ["auth", "login", "-p", "cli"])
    assert res.exit_code == 1 and "az login --tenant t1" in res.output


def test_server_runs_never_open_a_browser(fake_identity):
    _signed_in()
    p = browser_profile()
    auth.build_credential(p)
    assert "disable_automatic_authentication" not in FakeCred.made[-1]
    auth.allow_interactive(False)
    try:
        auth.build_credential(p)
        made = FakeCred.made[-1]
        assert made["disable_automatic_authentication"] is True
        assert made["login_hint"] == USER and made["authentication_record"].username == USER
    finally:
        auth.allow_interactive(True)
