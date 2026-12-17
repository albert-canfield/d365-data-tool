"""Run as on the Environments page: shown to everyone, changed by System Administrators."""

from __future__ import annotations

import json

import respx
from conftest import BASE, TOKEN

from d365tool import runas
from d365tool.config import Profile, ProfileKind, RunAs, load_profiles, save_profiles
from d365tool.store import open_store

H = {"X-CSRF-Token": TOKEN}
ME = "aaaaaaaa-0000-0000-0000-000000000001"
APP = "bbbbbbbb-0000-0000-0000-000000000002"
OID = "cccccccc-0000-0000-0000-000000000003"
TEAM = "dddddddd-0000-0000-0000-000000000004"
APP_USER = {
    "systemuserid": APP,
    "fullname": "Integration - Data Tools",
    "applicationid": "eeeeeeee-0000-0000-0000-000000000005",
    "azureactivedirectoryobjectid": OID,
}


def set_run_as(**kw):
    profiles = load_profiles()
    ra = RunAs(id=APP, name="Integration - Data Tools", object_id=OID, **kw)
    profiles["dev"] = profiles["dev"].model_copy(update={"impersonate": ra})
    save_profiles(profiles)


def admin_routes(router, *, admin=True):
    router.get(BASE + "WhoAmI").respond(200, json={"UserId": ME})
    router.get(BASE + f"systemusers({ME})").respond(200, json={"fullname": "Ana Lopez"})
    role = {"name": "System Administrator", "_roletemplateid_value": runas.SYSADMIN_TEMPLATE_ID}
    router.get(BASE + f"systemusers({ME})/systemuserroles_association").respond(
        200, json={"value": [role] if admin else []}
    )
    router.get(BASE + f"systemusers({ME})/teammembership_association").respond(
        200, json={"value": [{"teamid": TEAM, "name": "Contoso"}]}
    )
    router.get(BASE + f"teams({TEAM})/teamroles_association").respond(200, json={"value": []})


def test_section_shows_what_is_set_to_everyone(client):
    r = client.get("/connections/dev/edit")
    assert 'id="runas"' in r.text
    assert "Requests run as the signed-in user" in r.text
    assert 'hx-get="/connections/dev/runas/access"' in r.text
    assert 'name="q"' not in r.text  # the picker only comes with the access check
    set_run_as(application_user=True)
    r = client.get("/connections/dev/edit")
    assert "Runs as Integration - Data Tools" in r.text
    assert "application user" in r.text and APP in r.text and "CallerObjectId" in r.text


def test_badges_on_the_list_and_the_environment_switcher(client):
    assert "Runs as" not in client.get("/connections").text
    set_run_as()
    t = client.get("/connections").text
    main = t.split("<main", 1)[1]
    switcher = t.split("<main", 1)[0]
    assert "Runs as Integration - Data Tools" in main
    assert "Runs as Integration - Data Tools" in switcher


def test_no_section_for_other_kinds(client):
    profiles = load_profiles()
    profiles["fo"] = Profile(kind=ProfileKind.FO, url="https://contoso.operations.dynamics.com")
    save_profiles(profiles)
    assert 'id="runas"' not in client.get("/connections/fo/edit").text
    assert client.get("/connections/fo/runas/access").status_code == 400


def test_access_check_admin_and_not(client):
    with respx.mock(assert_all_called=False) as router:
        admin_routes(router)
        r = client.get("/connections/dev/runas/access")
    assert "You're a System Administrator here" in r.text
    assert 'name="q"' in r.text and "Run as myself" not in r.text
    with respx.mock(assert_all_called=False) as router:
        admin_routes(router, admin=False)
        r = client.get("/connections/dev/runas/access")
    assert "Only a System Administrator" in r.text and "Ana Lopez" in r.text
    assert 'name="q"' not in r.text and "/runas/clear" not in r.text


def test_access_check_never_acts_as_the_run_as_user(client):
    set_run_as()
    with respx.mock(assert_all_called=False) as router:
        admin_routes(router)
        r = client.get("/connections/dev/runas/access")
        assert all("CallerObjectId" not in c.request.headers for c in router.calls)
    assert "Run as myself" in r.text


def test_access_check_failure_locks(client):
    with respx.mock(assert_all_called=False) as router:
        router.get(BASE + "WhoAmI").respond(403, json={"error": {"message": "denied"}})
        r = client.get("/connections/dev/runas/access")
    assert "Can't change Run as" in r.text and 'name="q"' not in r.text


def test_user_search(client):
    with respx.mock(assert_all_called=False) as router:
        route = router.get(BASE + "systemusers").respond(
            200, json={"value": [APP_USER, {"systemuserid": ME, "fullname": "Ana Lopez"}]}
        )
        r = client.get("/connections/dev/runas/users?q=inte")
    assert "contains(fullname,'inte')" in route.calls.last.request.url.params["$filter"]
    assert "Integration - Data Tools" in r.text and "application user" in r.text
    assert f'"user": "{APP}"' in r.text and 'hx-post="/connections/dev/runas"' in r.text


def test_set_refused_for_non_admin_even_without_the_button(client):
    with respx.mock(assert_all_called=False) as router:
        admin_routes(router, admin=False)
        r = client.post("/connections/dev/runas", data={"user": APP}, headers=H)
    assert "Only a System Administrator" in r.text
    assert load_profiles()["dev"].impersonate is None


def test_set_and_clear_as_admin(client):
    with respx.mock(assert_all_called=False) as router:
        admin_routes(router)
        users = router.get(BASE + "systemusers").respond(200, json={"value": [APP_USER]})
        r = client.post("/connections/dev/runas", data={"user": APP}, headers=H)
        assert users.calls.last.request.url.params["$filter"] == f"systemuserid eq {APP}"
    assert "Requests now act on behalf of Integration - Data Tools" in r.text
    assert "Set to Integration - Data Tools by Ana Lopez" in r.text
    assert load_profiles()["dev"].impersonate == RunAs(
        id=APP, name="Integration - Data Tools", object_id=OID, application_user=True
    )
    with respx.mock(assert_all_called=False) as router:
        admin_routes(router)
        r = client.post("/connections/dev/runas/clear", headers=H)
    assert "Requests run as the signed-in user again" in r.text
    assert load_profiles()["dev"].impersonate is None


def test_set_refuses_disabled_users_and_needs_csrf(client):
    with respx.mock(assert_all_called=False) as router:
        admin_routes(router)
        router.get(BASE + "systemusers").respond(
            200, json={"value": [{**APP_USER, "isdisabled": True}]}
        )
        r = client.post("/connections/dev/runas", data={"user": APP}, headers=H)
    assert "is disabled" in r.text
    assert client.post("/connections/dev/runas", data={"user": APP}).status_code == 403
    assert load_profiles()["dev"].impersonate is None


def test_saving_the_form_keeps_run_as_unless_the_url_changes(client):
    set_run_as()
    form = {
        "csrf": TOKEN,
        "kind": "dataverse",
        "auth": "service-principal",
        "url": "https://org.crm.dynamics.com",
        "tenant": "tenant-xyz",
        "client_id": "client-xyz",
        "secret_ref": "keychain:d365tool/supersecret",
        "impersonate": ME,  # ignored: Run as is only set through its own checked route
    }
    r = client.post("/connections/dev/edit", data=form, follow_redirects=False)
    assert r.status_code == 303
    assert load_profiles()["dev"].impersonate.id == APP
    form["url"] = "https://contoso.crm.dynamics.com"
    client.post("/connections/dev/edit", data=form, follow_redirects=False)
    assert load_profiles()["dev"].impersonate is None


def test_connection_test_shows_both_identities(client):
    set_run_as()
    with respx.mock(assert_all_called=False) as router:
        ids = {"UserId": ME, "BusinessUnitId": TEAM, "OrganizationId": TEAM}
        who = router.get(BASE + "WhoAmI").respond(200, json=ids)
        router.get(BASE + f"systemusers({ME})").respond(200, json={"fullname": "Ana Lopez"})
        router.get(BASE + f"businessunits({TEAM})").respond(200, json={"name": "Contoso"})
        router.get(BASE + f"organizations({TEAM})").respond(200, json={"name": "Contoso"})
        probe = router.get(BASE + f"systemusers({APP})").respond(200, json={"systemuserid": APP})
        r = client.post("/connections/dev/test", headers=H)
        sent = [c.request.headers.get("CallerObjectId") for c in who.calls]
        probed = [c.request.headers.get("CallerObjectId") for c in probe.calls]
    # WhoAmI answers for the signed-in user whatever the caller headers say, so only the
    # probe read is sent as the Run as user.
    assert sent == [None]
    assert probed == [OID]
    assert "Connected as <strong>Ana Lopez</strong>" in r.text
    assert "Acting as <strong>Integration - Data Tools</strong>" in r.text


def test_run_detail_shows_who_the_run_acted_as(client):
    with open_store("dev") as store:
        run_id = store.start_run("job", "contoso-load")
        detail = {"job": "contoso-load", "acting_as": {"id": APP, "name": "Integration"}}
        store.set_run_detail(run_id, json.dumps(detail))
    r = client.get(f"/runs/{run_id}?profile=dev")
    assert r.status_code == 200
    assert "Runs as Integration" in r.text and APP in r.text
