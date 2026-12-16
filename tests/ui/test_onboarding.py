from __future__ import annotations

import threading

import onboarding_fixtures
import pytest
from conftest import BASE, TOKEN
from engine.conftest import FakeTokens
from onboarding_fixtures import USER, FakeCred
from starlette.testclient import TestClient

from d365tool import auth
from d365tool.client import DataverseClient
from d365tool.config import AuthMode, load_profiles
from d365tool.ui.app import create_app
from d365tool.ui.onboarding import SKIP_COOKIE

H = {"X-CSRF-Token": TOKEN}
DISCO = "https://globaldisco.crm.dynamics.com/api/discovery/v2.0/Instances"
INSTANCES = {
    "value": [
        {
            "FriendlyName": "Contoso Sales",
            "Url": "https://org.crm.dynamics.com",
            "ApiUrl": "https://org.api.crm.dynamics.com",
            "Region": "NA",
            "OrganizationType": 4,
            "State": 0,
            "UniqueName": "unqcontoso",
            "TenantId": "tid-contoso",
            "Version": "9.2",
        },
        {
            "FriendlyName": "Contoso Test",
            "Url": "https://contoso-test.crm.dynamics.com",
            "Region": "EUR",
            "OrganizationType": 5,
            "State": 0,
            "TenantId": "tid-contoso",
        },
        {
            "FriendlyName": "Old trial",
            "Url": "https://contoso-old.crm.dynamics.com",
            "OrganizationType": 14,
            "State": 1,
        },
    ]
}

fake_identity = onboarding_fixtures.fake_identity


@pytest.fixture
def bare(jobs_dir, tmp_path) -> TestClient:
    """An app with no connections at all (first run)."""
    app = create_app(
        client_factory=lambda p: DataverseClient(p, token_provider=FakeTokens(), http2=False),
        token=TOKEN,
        jobs_dir=jobs_dir,
        logs_dir=tmp_path / "logs",
    )
    return TestClient(app)


def test_first_run_redirects_to_welcome(bare):
    for path in ("/", "/explorer", "/query", "/jobs", "/runs", "/connections"):
        r = bare.get(path)
        assert r.status_code == 200 and r.url.path == "/welcome", path
    r = bare.get("/welcome")
    assert "Sign in with Microsoft" in r.text and "Skip to advanced setup" in r.text
    assert bare.get("/connections/new").url.path == "/connections/new"
    assert bare.get("/static/app.css").status_code == 200
    # htmx fragments are never redirected
    assert bare.get("/explorer", headers={"HX-Request": "true"}).url.path == "/explorer"


def test_skip_goes_to_advanced_setup(bare):
    r = bare.get("/welcome/skip")
    assert r.url.path == "/connections/new"
    assert bare.cookies.get(SKIP_COOKIE) == "1"
    assert bare.get("/explorer").url.path == "/explorer"


def test_no_redirect_once_profiles_exist(client):
    assert client.get("/explorer").url.path == "/explorer"
    r = client.get("/welcome")
    assert r.status_code == 200 and 'class="back" href="/connections"' in r.text


def test_signin_requires_csrf(bare):
    assert bare.post("/welcome/signin", data={"mode": "browser"}).status_code == 403
    assert bare.post("/welcome/pick", data={"name": "x", "url": "https://x"}).status_code == 403
    assert bare.post("/welcome/forget", data={}).status_code == 403
    assert bare.post("/welcome/signin", data={"csrf": TOKEN, "mode": "azcli"}).status_code == 400


def _app(c: TestClient):
    return c.app


def test_browser_sign_in_task(bare, fake_identity):
    r = bare.post("/welcome/signin", data={"csrf": TOKEN, "mode": "browser"})
    assert r.status_code == 200
    ob = _app(bare).state.onboarding
    task = next(iter(ob.tasks._tasks.values()))
    task.wait()
    assert task.status == "done" and task.username == USER
    r = bare.get(f"/welcome/signin/{task.id}")
    assert "Signed in as" in r.text and USER in r.text
    assert "/welcome/environments?client_id=" in r.text
    assert FakeCred.made[-1]["cls"] == "FakeCred"
    # the sign-in is remembered for the CLI and scheduled runs
    assert auth.load_auth_record(auth.DEFAULT_PUBLIC_CLIENT_ID, USER) is not None
    assert USER in bare.get("/welcome").text


def test_device_code_shows_code(bare, monkeypatch):
    release = threading.Event()

    def fake_sign_in(mode, *, client_id, tenant, cloud, prompt_callback):
        prompt_callback("https://microsoft.com/devicelogin", "CONTOSO1", None)
        release.wait(5)
        raise RuntimeError("AADSTS65001: The user or administrator has not consented")

    monkeypatch.setattr(auth, "sign_in", fake_sign_in)
    bare.post("/welcome/signin", data={"csrf": TOKEN, "mode": "device-code", "cloud": "gcc"})
    task = next(iter(_app(bare).state.onboarding.tasks._tasks.values()))
    for _ in range(100):
        if task.device:
            break
        threading.Event().wait(0.02)
    r = bare.get(f"/welcome/signin/{task.id}")
    assert "CONTOSO1" in r.text and "microsoft.com/devicelogin" in r.text
    assert 'hx-trigger="every 1s"' in r.text
    release.set()
    task.wait()
    r = bare.get(f"/welcome/signin/{task.id}")
    assert "approved this sign-in app" in r.text.replace("&#39;", "'") and "every 1s" not in r.text
    assert task.cloud == "gcc"


def test_unknown_task_404(bare):
    assert bare.get("/welcome/signin/nope").status_code == 404


def _signed_in():
    from azure.identity import AuthenticationRecord

    auth.save_auth_record(
        AuthenticationRecord(
            "tid-contoso", auth.DEFAULT_PUBLIC_CLIENT_ID, "login.microsoftonline.com", "u.t", USER
        )
    )


def env_url(cloud="public"):
    cid = auth.DEFAULT_PUBLIC_CLIENT_ID
    return f"/welcome/environments?client_id={cid}&username={USER}&cloud={cloud}"


def test_environments_listed(bare, fake_identity, offline):
    _signed_in()
    route = offline.get(DISCO).respond(json=INSTANCES)
    r = bare.get(env_url())
    assert route.called
    sent = route.calls.last.request.headers["authorization"]
    assert sent == "Bearer tok:https://globaldisco.crm.dynamics.com/.default"
    assert FakeCred.made[-1]["disable_automatic_authentication"] is True
    assert FakeCred.made[-1]["authentication_record"].username == USER
    t = r.text
    assert "Contoso Sales" in t and "Production" in t and "Sandbox" in t and "disabled" in t
    assert 'value="contoso-sales"' in t and 'value="contoso-test"' in t
    assert t.index("Contoso Sales") < t.index("Old trial")


def test_environments_sovereign_cloud(bare, fake_identity, offline):
    _signed_in()
    route = offline.get(
        "https://globaldisco.crm.microsoftdynamics.us/api/discovery/v2.0/Instances"
    ).respond(json={"value": []})
    r = bare.get(env_url("usgov"))
    assert route.called and "can't see any Dataverse environments" in r.text
    assert FakeCred.made[-1]["authority"] == "login.microsoftonline.us"


def test_environments_errors(bare, fake_identity, offline):
    r = bare.get(env_url())
    assert "Sign in again" in r.text
    _signed_in()
    offline.get(DISCO).respond(403)
    r = bare.get(env_url())
    assert "refused" in r.text and "msg err" in r.text


def test_existing_environment_marked(client, fake_identity, offline):
    _signed_in()
    offline.get(DISCO).respond(json=INSTANCES)
    r = client.get(env_url())
    assert "Already added as" in r.text and 'href="/explorer?profile=dev"' in r.text


def test_pick_creates_profile_and_tests_it(bare, offline):
    offline.get(BASE + "WhoAmI").respond(
        json={"UserId": "u1", "BusinessUnitId": "b1", "OrganizationId": "o1"}
    )
    offline.get(BASE + "systemusers(u1)").respond(json={"fullname": "Ada Lovelace"})
    offline.get(BASE + "businessunits(b1)").respond(json={"name": "Contoso BU"})
    offline.get(BASE + "organizations(o1)").respond(json={"name": "Contoso"})
    data = {
        "csrf": TOKEN,
        "name": "contoso-sales",
        "url": "https://org.crm.dynamics.com",
        "tenant": "tid-contoso",
        "client_id": auth.DEFAULT_PUBLIC_CLIENT_ID,
        "username": USER,
    }
    r = bare.post("/welcome/pick", data=data)
    assert "Ada Lovelace" in r.text and "Contoso BU" in r.text
    assert "Open Explorer" in r.text and "Create your first job" in r.text
    assert "Import an SSIS project" in r.text
    p = load_profiles()["contoso-sales"]
    assert p.auth == AuthMode.BROWSER and p.account == USER and p.tenant == "tid-contoso"
    assert p.client_id is None and p.allow_writes is False
    # now the redirect stops and the test result shows on the list
    assert bare.get("/explorer").url.path == "/explorer"
    assert "OK" in bare.get("/connections").text
    dup = bare.post("/welcome/pick", data=data)
    assert "already exists" in dup.text


def test_pick_keeps_profile_when_test_fails(bare, offline):
    offline.get(BASE + "WhoAmI").respond(401, json={"error": {"code": "x", "message": "denied"}})
    r = bare.post(
        "/welcome/pick",
        data={
            "csrf": TOKEN,
            "name": "contoso",
            "url": "https://org.crm.dynamics.com",
            "client_id": "11111111-2222-3333-4444-555555555555",
        },
    )
    assert "test didn't pass" in r.text and "denied" in r.text
    assert load_profiles()["contoso"].client_id == "11111111-2222-3333-4444-555555555555"


def test_pick_bad_input(bare):
    r = bare.post("/welcome/pick", data={"csrf": TOKEN, "name": "bad name", "url": "https://x"})
    assert "Name must be" in r.text
    r = bare.post("/welcome/pick", data={"csrf": TOKEN, "name": "ok", "url": "nope"})
    assert "https://" in r.text and load_profiles() == {}


def test_forget_account(bare, fake_identity):
    _signed_in()
    r = bare.post(
        "/welcome/forget",
        data={"csrf": TOKEN, "client_id": auth.DEFAULT_PUBLIC_CLIENT_ID, "username": USER},
    )
    assert r.url.path == "/welcome" and auth.list_accounts() == []


BC_ADMIN = "https://api.businesscentral.dynamics.com/admin/v2.29/applications/environments"


def test_bc_environments_and_companies(client, fake_identity, offline):
    _signed_in()
    offline.get(BC_ADMIN).respond(
        json={
            "value": [
                {
                    "name": "production",
                    "type": "Production",
                    "countryCode": "US",
                    "applicationFamily": "BusinessCentral",
                },
                {"name": "other", "applicationFamily": "Other"},
            ]
        }
    )
    r = client.get("/connections/bc/environments")
    assert 'datalist id="bc-envs"' in r.text and "production (Production, US)" in r.text
    assert "other" not in r.text
    offline.get(
        "https://api.businesscentral.dynamics.com/v2.0/tid-contoso/production/api/v2.0/companies"
    ).respond(json={"value": [{"id": "c1", "name": "CRONUS", "displayName": "CRONUS USA"}]})
    r = client.get("/connections/bc/companies?tenant=tid-contoso&environment=production")
    assert "CRONUS USA" in r.text and 'data-fill="company"' in r.text
    r = client.get("/connections/bc/companies?tenant=&environment=production")
    assert "tenant id and environment first" in r.text


def test_bc_environments_fallback(client, fake_identity, offline):
    r = client.get("/connections/bc/environments")
    assert "Sign in with Microsoft first" in r.text and "Type the name instead" in r.text
    _signed_in()
    offline.get(BC_ADMIN).respond(403)
    r = client.get("/connections/bc/environments")
    assert "refused" in r.text and "Type the name instead" in r.text
