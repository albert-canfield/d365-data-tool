"""Run as: a profile whose Dataverse requests act on behalf of another system user."""

from __future__ import annotations

import httpx
import pytest
import respx
import yaml
from typer.testing import CliRunner

from d365tool import runas
from d365tool.cli import _common, app
from d365tool.client import DataverseClient, DataverseError
from d365tool.config import (
    ConfigError,
    Profile,
    ProfileKind,
    RunAs,
    env_profiles,
    load_profiles,
    profiles_path,
    save_profiles,
)

from .conftest import FakeTokens

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
URL = "https://org.crm.dynamics.com"
ME = "aaaaaaaa-0000-0000-0000-000000000001"
APP = "bbbbbbbb-0000-0000-0000-000000000002"
OID = "cccccccc-0000-0000-0000-000000000003"
TEAM = "dddddddd-0000-0000-0000-000000000004"
cli = CliRunner()


def client_for(profile: Profile) -> DataverseClient:
    return DataverseClient(profile, token_provider=FakeTokens(), http2=False)


def acting(**kw) -> Profile:
    return Profile(url=URL, impersonate=RunAs(id=APP, name="Integration - Data Tools", **kw))


def admin_routes(router, *, direct=False, team=False, name="Ana Lopez"):
    router.get(BASE + "WhoAmI").respond(200, json={"UserId": ME})
    router.get(BASE + f"systemusers({ME})").respond(200, json={"fullname": name})
    admin = {"name": "System Administrator", "_roletemplateid_value": runas.SYSADMIN_TEMPLATE_ID}
    other = {"name": "Salesperson", "_roletemplateid_value": None}
    router.get(BASE + f"systemusers({ME})/systemuserroles_association").respond(
        200, json={"value": [other, admin] if direct else [other]}
    )
    router.get(BASE + f"systemusers({ME})/teammembership_association").respond(
        200, json={"value": [{"teamid": TEAM, "name": "Contoso admins"}]}
    )
    router.get(BASE + f"teams({TEAM})/teamroles_association").respond(
        200, json={"value": [{**admin, "name": "Systemadministrator"}] if team else []}
    )


# profiles.yaml


def test_profiles_yaml_shape_and_old_files(home):
    save_profiles({"dev": acting(object_id=OID, application_user=True), "old": Profile(url=URL)})
    raw = yaml.safe_load(profiles_path().read_text())
    assert raw["profiles"]["dev"]["impersonate"] == {
        "id": APP,
        "name": "Integration - Data Tools",
        "object_id": OID,
        "application_user": True,
    }
    assert "impersonate" not in raw["profiles"]["old"]
    loaded = load_profiles()
    assert loaded["dev"].impersonate == RunAs(
        id=APP, name="Integration - Data Tools", object_id=OID, application_user=True
    )
    assert loaded["old"].impersonate is None


def test_a_bare_id_and_env_variables_are_accepted(home):
    profiles_path().parent.mkdir(parents=True, exist_ok=True)
    profiles_path().write_text(
        f"profiles:\n  dev:\n    url: {URL}\n    impersonate: '{{{APP.upper()}}}'\n"
    )
    assert load_profiles()["dev"].impersonate == RunAs(id=APP)
    env = {"D365TOOL_PROFILE_CI_URL": URL, "D365TOOL_PROFILE_CI_IMPERSONATE": APP}
    assert env_profiles(env)["ci"].impersonate == RunAs(id=APP)


def test_run_as_is_dataverse_only_and_needs_a_guid(home):
    with pytest.raises(ValueError, match="dataverse profiles only"):
        Profile(kind=ProfileKind.FO, url=URL, impersonate=RunAs(id=APP))
    with pytest.raises(ValueError, match="not a GUID"):
        RunAs(id="integration")
    profiles_path().parent.mkdir(parents=True, exist_ok=True)
    profiles_path().write_text(f"profiles:\n  dev:\n    url: {URL}\n    impersonate: nope\n")
    with pytest.raises(ConfigError, match="not a GUID"):
        load_profiles()


# headers


async def test_cached_object_id_is_sent_as_caller_object_id_on_reads_and_writes():
    with respx.mock(assert_all_called=False) as router:
        lookup = router.get(BASE + f"systemusers({APP})").respond(200, json={})
        read = router.get(BASE + "accounts").respond(200, json={"value": []})
        write = router.post(BASE + "accounts").respond(204)
        prof = acting(object_id=OID).model_copy(update={"allow_writes": True})
        async with client_for(prof) as c:
            await c.get("accounts")
            await c.request("POST", "accounts", json={"name": "Contoso"})
    assert not lookup.called
    for route in (read, write):
        h = route.calls.last.request.headers
        assert h["CallerObjectId"] == OID and "MSCRMCallerID" not in h


async def test_object_id_is_looked_up_once_per_client_without_impersonating():
    with respx.mock(assert_all_mocked=True) as router:
        lookup = router.get(BASE + f"systemusers({APP})").respond(
            200, json={"azureactivedirectoryobjectid": OID.upper(), "isdisabled": False}
        )
        read = router.get(BASE + "accounts").respond(200, json={"value": []})
        async with client_for(acting()) as c:
            await c.get("accounts")
            await c.get("accounts")
            assert (await c.run_as()).object_id == OID
    assert lookup.call_count == 1
    assert "CallerObjectId" not in lookup.calls.last.request.headers
    assert read.calls.last.request.headers["CallerObjectId"] == OID


async def test_no_object_id_falls_back_to_mscrmcallerid():
    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + f"systemusers({APP})").respond(
            200, json={"azureactivedirectoryobjectid": None, "isdisabled": False}
        )
        read = router.get(BASE + "accounts").respond(200, json={"value": []})
        async with client_for(acting()) as c:
            await c.get("accounts")
    h = read.calls.last.request.headers
    assert h["MSCRMCallerID"] == APP and "CallerObjectId" not in h


async def test_own_caller_header_and_act_as_false_win():
    with respx.mock(assert_all_mocked=True) as router:
        read = router.get(BASE + "accounts").respond(200, json={"value": []})
        who = router.get(BASE + "WhoAmI").respond(200, json={"UserId": ME})
        async with client_for(acting(object_id=OID)) as c:
            await c.get("accounts", headers={"MSCRMCallerID": ME})
            await c.whoami(act_as=False)
    h = read.calls.last.request.headers
    assert h["MSCRMCallerID"] == ME and "CallerObjectId" not in h
    assert "CallerObjectId" not in who.calls.last.request.headers


async def test_batch_parts_naming_a_caller_keep_the_outer_request_plain():
    with respx.mock(assert_all_mocked=True) as router:
        batch = router.post(BASE + "$batch").respond(200, text="")
        prof = acting(object_id=OID).model_copy(update={"allow_writes": True})
        async with client_for(prof) as c:
            plain = (
                b"--b\r\nContent-Type: application/http\r\n\r\nGET accounts HTTP/1.1\r\n\r\n--b--"
            )
            await c.post_batch(plain, "b")
            assert batch.calls.last.request.headers["CallerObjectId"] == OID
            own = plain.replace(
                b"HTTP/1.1\r\n", b"HTTP/1.1\r\nMSCRMCallerID: " + ME.encode() + b"\r\n"
            )
            await c.post_batch(own, "b")
            assert "CallerObjectId" not in batch.calls.last.request.headers


# errors


async def test_missing_privilege_is_explained():
    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + "accounts").respond(
            403,
            json={
                "error": {
                    "code": "0x80040220",
                    "message": "Principal user is missing prvActOnBehalfOfAnotherUser privilege.",
                }
            },
        )
        async with client_for(acting(object_id=OID)) as c:
            with pytest.raises(DataverseError) as e:
                await c.get("accounts")
    assert e.value.status == 403
    assert "your user can't act on behalf of others" in e.value.message
    assert "System Administrator or Delegate role" in e.value.message
    assert "Integration - Data Tools" in e.value.message


async def test_other_errors_while_acting_name_the_user_or_pass_through():
    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + "accounts").respond(
            403, json={"error": {"code": "0x80040220", "message": "missing prvReadAccount"}}
        )
        router.get(BASE + "contacts").respond(400, json={"error": {"message": "bad query"}})
        async with client_for(acting(object_id=OID)) as c:
            with pytest.raises(DataverseError, match="while acting as Integration"):
                await c.get("accounts")
            with pytest.raises(DataverseError) as e:
                await c.get("contacts")
    assert e.value.message == "bad query"


@pytest.mark.parametrize(
    ("status", "body", "match"),
    [
        (404, {"error": {"message": "systemuser Does Not Exist"}}, "no longer exists"),
        (200, {"isdisabled": True}, "is disabled"),
    ],
)
async def test_missing_or_disabled_run_as_user(status, body, match):
    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + f"systemusers({APP})").respond(status, json=body)
        async with client_for(acting()) as c:
            with pytest.raises(DataverseError, match=match):
                await c.get("accounts")


def test_explain_disabled_and_missing_messages():
    caller = runas.caller_of(RunAs(id=APP, name="Integration"), OID)
    msg = runas.explain(400, None, f"The user with SystemUserId={APP} is disabled.", caller)
    assert msg and "is disabled" in msg and "Integration" in msg
    msg = runas.explain(404, None, f"Could not find a user with object id {OID.upper()}", caller)
    assert msg and "no longer exists" in msg
    # A disabled record owner is not the Run as user.
    assert runas.explain(400, None, f"The user with SystemUserId={ME} is disabled.", caller) is None


# System Administrator check


@pytest.mark.parametrize(
    ("direct", "team", "admin", "via"),
    [
        (True, False, True, "role"),
        (False, True, True, "team Contoso admins"),
        (False, False, False, None),
    ],
)
async def test_signed_in_admin_check(direct, team, admin, via):
    with respx.mock(assert_all_called=False) as router:
        admin_routes(router, direct=direct, team=team)
        async with client_for(Profile(url=URL)) as c:
            me = await runas.signed_in(c)
    assert (me.user_id, me.fullname, me.admin, me.via) == (ME, "Ana Lopez", admin, via)
    if not admin:
        assert "Only a System Administrator" in me.lock_reason and "Ana Lopez" in me.lock_reason


async def test_search_users_filters_and_marks_application_users():
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "systemuserid": APP.upper(),
                        "fullname": "Integration - Data Tools",
                        "applicationid": "eeeeeeee-0000-0000-0000-000000000005",
                        "accessmode": 4,
                        "azureactivedirectoryobjectid": OID,
                    },
                    {
                        "systemuserid": ME,
                        "fullname": "Ana O'Brien",
                        "domainname": "ana@contoso.example.com",
                    },
                ]
            },
        )

    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + "systemusers").mock(side_effect=answer)
        async with client_for(Profile(url=URL)) as c:
            rows = await runas.search_users(c, "o'b")
    [params] = seen
    assert params["$top"] == "50" and params["$orderby"] == "fullname"
    f = params["$filter"]
    assert f.startswith("isdisabled eq false and accessmode ne 3 and accessmode ne 5")
    assert "contains(fullname,'o''b')" in f and "contains(internalemailaddress,'o''b')" in f
    assert rows[0] == {
        "id": APP,
        "name": "Integration - Data Tools",
        "login": "",
        "email": "",
        "object_id": OID,
        "app": True,
        "disabled": False,
    }
    assert rows[1]["app"] is False and rows[1]["login"] == "ana@contoso.example.com"


@pytest.mark.parametrize(
    ("users", "match"),
    [
        ([], "no user with"),
        ([{"systemuserid": APP, "fullname": "Old", "isdisabled": True}], "is disabled"),
        ([{"systemuserid": APP}, {"systemuserid": ME}], "2 users"),
    ],
)
async def test_find_user_refuses_missing_disabled_and_ambiguous(users, match):
    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + "systemusers").respond(200, json={"value": users})
        async with client_for(Profile(url=URL)) as c:
            with pytest.raises(runas.RunAsError, match=match):
                await runas.find_user(c, "fullname:Old")
    with pytest.raises(runas.RunAsError, match="not a systemuser id"):
        async with client_for(Profile(url=URL)) as c:
            await runas.find_user(c, "nobody")


def test_identity_line_and_acting_as():
    p = acting().model_copy(update={"account": "ana@contoso.example.com"})
    assert runas.identity_line(p) == (
        f"signed in as ana@contoso.example.com; acting as Integration - Data Tools ({APP})"
    )
    assert runas.acting_as(p) == {"id": APP, "name": "Integration - Data Tools"}
    assert runas.identity_line(Profile(url=URL)) is None


# CLI


@pytest.fixture
def cli_client(monkeypatch, home):
    monkeypatch.setattr(
        _common,
        "make_client",
        lambda p: DataverseClient(p, token_provider=FakeTokens(), http2=False),
    )
    save_profiles({"dev": Profile(url=URL)})


def users_route(router, users):
    router.get(BASE + "systemusers").respond(200, json={"value": users})


APP_USER = {
    "systemuserid": APP,
    "fullname": "Integration - Data Tools",
    "applicationid": "eeeeeeee-0000-0000-0000-000000000005",
    "azureactivedirectoryobjectid": OID,
}


def test_cli_set_and_clear_impersonate_as_admin(cli_client):
    with respx.mock(assert_all_called=False) as router:
        admin_routes(router, direct=True)
        users_route(router, [APP_USER])
        r = cli.invoke(
            app, ["profile", "set", "dev", "--impersonate", f"fullname:{APP_USER['fullname']}"]
        )
        assert r.exit_code == 0, r.output
        assert "runs as Integration - Data Tools" in r.output
        assert load_profiles()["dev"].impersonate == RunAs(
            id=APP, name="Integration - Data Tools", object_id=OID, application_user=True
        )
        assert "Runs as" in cli.invoke(app, ["profile", "list"]).output
        r = cli.invoke(app, ["profile", "set", "dev", "--no-impersonate"])
        assert r.exit_code == 0, r.output
    assert load_profiles()["dev"].impersonate is None
    log = runas.change_log("dev")
    assert [e["to"] for e in log] == ["Integration - Data Tools", None]
    assert log[0]["by"] == "Ana Lopez"


def test_cli_impersonate_refused_for_non_admin(cli_client):
    with respx.mock(assert_all_called=False) as router:
        admin_routes(router)
        r = cli.invoke(app, ["profile", "set", "dev", "--impersonate", APP])
    assert r.exit_code == 1
    assert "Only a System Administrator" in r.output
    assert load_profiles()["dev"].impersonate is None


def test_cli_impersonate_refuses_a_disabled_user(cli_client):
    with respx.mock(assert_all_called=False) as router:
        admin_routes(router, team=True)
        users_route(router, [{**APP_USER, "isdisabled": True}])
        r = cli.invoke(app, ["profile", "set", "dev", "--impersonate", APP])
    assert r.exit_code == 1 and "is disabled" in r.output
    assert load_profiles()["dev"].impersonate is None


def test_cli_url_change_clears_impersonate(cli_client):
    save_profiles({"dev": acting(object_id=OID)})
    r = cli.invoke(app, ["profile", "set", "dev", "--url", "https://contoso.crm.dynamics.com"])
    assert r.exit_code == 0, r.output
    assert load_profiles()["dev"].impersonate is None


def test_cli_users_lists_and_marks(cli_client):
    save_profiles({"dev": acting(object_id=OID)})
    with respx.mock(assert_all_called=False) as router:
        users_route(router, [APP_USER, {"systemuserid": ME, "fullname": "Ana Lopez"}])
        r = cli.invoke(app, ["profile", "users", "dev", "--search", "a"])
    assert r.exit_code == 0, r.output
    assert "application user" in r.output and "(runs as)" in r.output and "Ana Lopez" in r.output
