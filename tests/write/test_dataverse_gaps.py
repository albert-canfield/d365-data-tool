"""Impersonation, duplicate-rule matching, duplicate detection, input time zone, party lists
on update and elastic tables (all against mocked HTTP)."""

from __future__ import annotations

import csv
import json
from urllib.parse import unquote

import httpx
import pytest
import respx
from pydantic import ValidationError

from d365tool.metadata.cache import parse_entity
from d365tool.metadata.models import AttributeMeta, EntityMeta, InMemoryMetadata
from d365tool.write import WriteSpec, WriteSpecError, execute_plan, plan_write
from d365tool.write import timezone as tzmod
from d365tool.write.coerce import CoercionError, coerce
from d365tool.write.impersonate import ImpersonationError, parse_caller
from d365tool.write.payloads import Record, Target, batch_request
from d365tool.write.spec import Action, WriteOptions
from d365tool.write.timezone import TimeZoneError, parse_time_zone

from .batchfake import BatchFake
from .conftest import BASE
from .featuremeta import metadata as feature_metadata

C1 = "c1c1c1c1-0000-0000-0000-000000000001"
C2 = "c1c1c1c1-0000-0000-0000-000000000002"
C3 = "c1c1c1c1-0000-0000-0000-000000000003"
A1 = "a1a1a1a1-0000-0000-0000-000000000001"
A2 = "a1a1a1a1-0000-0000-0000-000000000002"
U1 = "b1b1b1b1-0000-0000-0000-000000000001"
ME = "b1b1b1b1-0000-0000-0000-0000000000ff"
OID = "0e0e0e0e-0000-0000-0000-000000000001"
E1 = "e1e1e1e1-0000-0000-0000-000000000001"
RULE = "d0d0d0d0-0000-0000-0000-000000000001"
LOGICAL = "@Microsoft.Dynamics.CRM.lookuplogicalname"


@pytest.fixture
def meta():
    return feature_metadata()


def spec(**kw) -> WriteSpec:
    return WriteSpec.model_validate({"entity": "contact", **kw})


async def plan(store, client, meta, rows, s, **kw):
    return await plan_write(
        rows, s, store=store, profile_name="dev", client=client, metadata=meta, **kw
    )


async def execute(store, client, profile, p, tmp_path):
    return await execute_plan(
        p.id,
        client=client,
        store=store,
        profile_name="dev",
        profile=profile,
        log_root=tmp_path / "logs",
    )


def read_csv(result, name: str) -> list[dict]:
    with open(f"{result.log_dir}/{name}", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def ids_response(request: httpx.Request) -> httpx.Response:
    n = len(json.loads(request.content)["Targets"])
    return httpx.Response(
        200, json={"Ids": [f"99999999-0000-0000-0000-00000000000{i}" for i in range(n)]}
    )


# Impersonation


def users_route(router, users):
    def answer(request: httpx.Request) -> httpx.Response:
        answer.filters.append(request.url.params["$filter"])
        return httpx.Response(200, json={"value": users})

    answer.filters = []
    router.get(BASE + "systemusers").mock(side_effect=answer)
    return answer


def privilege_route(router, granted: bool):
    router.get(BASE + "WhoAmI").respond(200, json={"UserId": ME})
    router.get(
        url__regex=r".*/systemusers\(" + ME + r"\)/Microsoft\.Dynamics\.CRM\."
        r"RetrieveUserPrivilegeByPrivilegeName\(PrivilegeName='prvActOnBehalfOfAnotherUser'\)"
    ).respond(200, json={"RolePrivileges": [{"Depth": "Global"}] if granted else []})


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (U1, ("systemuserid", U1)),
        ("email:ana@contoso.com", ("internalemailaddress", "ana@contoso.com")),
        ("domainname: ana@contoso.onmicrosoft.com", ("domainname", "ana@contoso.onmicrosoft.com")),
        ("fullname:Ana Lopez", ("fullname", "Ana Lopez")),
    ],
)
def test_parse_caller(text, expected):
    assert parse_caller(text) == expected


@pytest.mark.parametrize("text", ["ana", "nickname:ana", "email:", "id:not-a-guid"])
def test_parse_caller_rejects(text):
    with pytest.raises(ImpersonationError):
        parse_caller(text)
    with pytest.raises(ValidationError):
        WriteOptions(impersonate=text)


async def test_impersonation_sends_caller_object_id_and_logs_the_user(
    store, client, meta, profile, tmp_path
):
    with respx.mock(assert_all_mocked=True) as router:
        users = users_route(
            router,
            [{"systemuserid": U1, "fullname": "Ana Lopez", "azureactivedirectoryobjectid": OID}],
        )
        privilege_route(router, True)
        sent = router.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(
            side_effect=ids_response
        )
        s = spec(action="create", options={"impersonate": "email:ana@contoso.com"})
        async with client:
            p = await plan(store, client, meta, [{"lastname": "Contoso"}], s)
            assert p.caller is not None and p.caller.object_id == OID
            assert any("Ana Lopez" in w for w in p.warnings)
            result = await execute(store, client, profile, p, tmp_path)
    assert users.filters == ["internalemailaddress eq 'ana@contoso.com'"]
    req = sent.calls.last.request
    assert req.headers["CallerObjectId"] == OID
    assert "MSCRMCallerID" not in req.headers
    assert result.counts == {"created": 1}
    with next((tmp_path / "logs").glob("**/summary.csv")).open(encoding="utf-8") as fh:
        [summary] = list(csv.DictReader(fh))
    assert "Ana Lopez" in summary["impersonated_user"]
    log = next((tmp_path / "logs").glob("**/run.log")).read_text()
    assert "writing as Ana Lopez" in log


async def test_impersonation_without_entra_id_uses_mscrmcallerid(
    store, client, meta, profile, tmp_path
):
    batch = BatchFake()
    with respx.mock(assert_all_mocked=True) as router:
        users_route(router, [{"systemuserid": U1, "fullname": "Svc"}])
        privilege_route(router, True)
        router.post(BASE + "$batch").mock(side_effect=batch)
        s = spec(action="delete", match={"primary_key": "contactid"}, options={"impersonate": U1})
        async with client:
            p = await plan(store, client, meta, [{"contactid": C1}], s)
            await execute(store, client, profile, p, tmp_path)
    [part] = batch.of("DELETE")
    assert part.headers["MSCRMCallerID"] == U1


async def test_impersonation_refused_without_the_privilege(store, client, meta):
    with respx.mock(assert_all_mocked=True) as router:
        users_route(router, [{"systemuserid": U1, "fullname": "Ana Lopez"}])
        privilege_route(router, False)
        s = spec(action="create", options={"impersonate": U1})
        async with client:
            with pytest.raises(WriteSpecError, match="prvActOnBehalfOfAnotherUser"):
                await plan(store, client, meta, [{"lastname": "x"}], s)


async def test_impersonation_unknown_user(store, client, meta):
    with respx.mock(assert_all_mocked=True) as router:
        users_route(router, [])
        s = spec(action="create", options={"impersonate": "fullname:Nobody"})
        async with client:
            with pytest.raises(WriteSpecError, match="no user with fullname"):
                await plan(store, client, meta, [{"lastname": "x"}], s)
    with pytest.raises(WriteSpecError, match="needs a connection"):
        await plan(store, None, meta, [{"lastname": "x"}], s)


async def test_impersonation_403_is_explained(store, client, meta, profile, tmp_path):
    with respx.mock(assert_all_mocked=True) as router:
        users_route(router, [{"systemuserid": U1, "fullname": "Ana Lopez"}])
        privilege_route(router, True)
        router.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").respond(
            403,
            json={
                "error": {
                    "code": "0x80040220",
                    "message": "Principal user is missing prvActOnBehalfOfAnotherUser privilege",
                }
            },
        )
        s = spec(action="create", options={"impersonate": U1}, errors={"mode": "redirect"})
        async with client:
            p = await plan(store, client, meta, [{"lastname": "x"}], s)
            result = await execute(store, client, profile, p, tmp_path)
    [row] = read_csv(result, "rejected.csv")
    assert "lacks prvActOnBehalfOfAnotherUser" in row["error_message"]
    assert "Ana Lopez" in row["error_message"]


# Duplicate detection rule matching


def rule_routes(router, conditions, *, base="contact", matching="contact", records=()):
    router.get(BASE + "duplicaterules").respond(
        200,
        json={
            "value": [
                {
                    "duplicateruleid": RULE,
                    "name": "Contacts with the same e-mail",
                    "baseentityname": base,
                    "matchingentityname": matching,
                    "iscasesensitive": False,
                    "excludeinactiverecords": True,
                    "statecode": 1,
                    "statuscode": 2,
                }
            ]
        },
    )
    router.get(BASE + "duplicateruleconditions").respond(200, json={"value": conditions})
    seen: list[str] = []

    def contacts(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["$filter"])
        return httpx.Response(200, json={"value": list(records)})

    router.get(BASE + "contacts").mock(side_effect=contacts)
    return seen


EMAIL_AND_NAME = [
    {"baseattributename": "emailaddress1", "matchingattributename": "emailaddress1",
     "operatorcode": 0, "ignoreblankvalues": True},
    {"baseattributename": "lastname", "matchingattributename": "lastname",
     "operatorcode": 1, "operatorparam": 3, "ignoreblankvalues": False},
]  # fmt: skip


async def test_duplicate_rule_match_upserts(store, client, meta):
    existing = [
        {"contactid": C1, "emailaddress1": "Ana@Contoso.com", "lastname": "Smith"},
        {"contactid": C2, "emailaddress1": "bo@contoso.com", "lastname": "Jones"},
    ]
    rows = [
        {"emailaddress1": "ana@contoso.com", "lastname": "Smithers", "firstname": "Ana"},
        {"emailaddress1": "new@contoso.com", "lastname": "Brown", "firstname": "Cy"},
        {"emailaddress1": "ana@contoso.com", "lastname": "Brown", "firstname": "Di"},
        {"emailaddress1": "", "lastname": "Smith", "firstname": "Ed"},
    ]
    with respx.mock(assert_all_mocked=True) as router:
        seen = rule_routes(router, EMAIL_AND_NAME, records=existing)
        s = spec(action="upsert", match={"duplicate_rule": "Contacts with the same e-mail"})
        async with client:
            p = await plan(store, client, meta, rows, s)
    assert p.counts["update"] == 1 and p.counts["create"] == 3
    upd = next(x for x in p.samples if x["op"] == "update")
    assert upd["row"] == 1 and upd["target"]["contactid"] == C1
    assert len(seen) == 1
    assert seen[0].startswith("statecode eq 0 and (")
    assert "startswith(lastname,'Smi')" in seen[0]
    assert "emailaddress1 eq 'ana@contoso.com'" in seen[0]
    # Row 4 has a blank e-mail and that condition ignores blanks: it can't match anything.
    assert seen[0].count("emailaddress1 eq") == 3 and "eq null" not in seen[0]


async def test_duplicate_rule_policies(store, client, meta):
    existing = [
        {"contactid": C1, "emailaddress1": "ana@contoso.com", "lastname": "Smith"},
        {"contactid": C2, "emailaddress1": "ana@contoso.com", "lastname": "Smithson"},
    ]
    rows = [
        {"emailaddress1": "ana@contoso.com", "lastname": "Smi", "firstname": "A"},
        {"emailaddress1": "zed@contoso.com", "lastname": "Zed", "firstname": "Z"},
    ]
    with respx.mock(assert_all_mocked=True) as router:
        rule_routes(router, EMAIL_AND_NAME, records=existing)
        s = spec(
            action="update",
            match={"duplicate_rule": RULE, "on_none": "skip"},
            errors={"mode": "redirect"},
        )
        async with client:
            p = await plan(store, client, meta, rows, s)
            assert p.invalid[0].row == 1 and p.invalid[0].code == "AMBIGUOUS_MATCH"
            assert p.skipped[0].row == 2 and p.skipped[0].code == "NOT_FOUND"
            s2 = spec(action="update", match={"duplicate_rule": RULE, "on_multiple": "update_all"})
            p2 = await plan(store, client, meta, rows[:1], s2)
            assert p2.samples[0]["also"] == [C2]


async def test_duplicate_rule_for_another_table_is_refused(store, client, meta):
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        rule_routes(router, EMAIL_AND_NAME, base="lead", matching="contact")
        s = spec(action="upsert", match={"duplicate_rule": "x"})
        async with client:
            with pytest.raises(WriteSpecError, match="compares lead with contact"):
                await plan(store, client, meta, [{"emailaddress1": "a", "lastname": "b"}], s)


async def test_duplicate_rule_needs_its_columns(store, client, meta):
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        rule_routes(router, EMAIL_AND_NAME)
        s = spec(action="upsert", match={"duplicate_rule": "x"})
        async with client:
            with pytest.raises(WriteSpecError, match="map lastname"):
                await plan(store, client, meta, [{"emailaddress1": "a"}], s)


def test_match_takes_one_kind_and_on_none_rules():
    with pytest.raises(ValidationError, match="only one of"):
        spec(action="update", match={"fields": ["lastname"], "duplicate_rule": "x"})


async def test_on_none_create_only_for_update_and_upsert(store, meta):
    s = spec(action="delete", match={"fields": ["lastname"], "on_none": "create"})
    with pytest.raises(WriteSpecError, match="on_none: create"):
        await plan(store, None, meta, [{"lastname": "a"}], s)


# Duplicate detection while writing


async def test_duplicate_detection_rejects_with_the_existing_id(
    store, client, meta, profile, tmp_path
):
    def handler(part):
        if part.body and part.body.get("lastname") == "Dupe":
            return (
                500,
                {},
                {
                    "error": {
                        "code": "0x80040333",
                        "message": "A record was not created or updated because a duplicate "
                        "of the current record already exists.",
                    }
                },
            )
        return 204, {"OData-EntityId": f"{BASE}contacts({C3})"}, None

    batch = BatchFake(handler)
    calls: list[str] = []

    def dupes(request: httpx.Request) -> httpx.Response:
        calls.append(unquote(str(request.url)))
        return httpx.Response(200, json={"value": [{"contactid": C2, "lastname": "Dupe"}]})

    with respx.mock(assert_all_mocked=True) as router:
        router.post(BASE + "$batch").mock(side_effect=batch)
        router.get(url__regex=r".*/RetrieveDuplicates\(.*").mock(side_effect=dupes)
        s = spec(
            action="create",
            options={"duplicate_detection": True},
            errors={"mode": "redirect"},
        )
        async with client:
            p = await plan(store, client, meta, [{"lastname": "Fine"}, {"lastname": "Dupe"}], s)
            assert not p.uses_xmultiple
            result = await execute(store, client, profile, p, tmp_path)
    posts = batch.of("POST")
    assert all(x.headers["MSCRM.SuppressDuplicateDetection"] == "false" for x in posts)
    assert result.counts == {"created": 1, "failed": 1}
    [row] = read_csv(result, "rejected.csv")
    assert row["error_code"] == "DUPLICATE_RECORD"
    assert f"duplicate of contact {C2}" in row["error_message"]
    assert "MatchingEntityName=@m" in calls[0] and "'contact'" in calls[0]
    assert '"lastname": "Dupe"' in calls[0]
    ops = read_csv(result, "operations.csv")
    assert any("DUPLICATE_RECORD" in (o.get("message") or "") for o in ops)


def test_duplicate_detection_header():
    s = spec(action="create", options={"duplicate_detection": True})
    assert s.bypass_headers() == {"MSCRM.SuppressDuplicateDetection": "false"}


# Input time zone


def _dt(name: str, behavior: str | None) -> AttributeMeta:
    return AttributeMeta(logical_name=name, attribute_type="DateTime", datetime_behavior=behavior)


def test_time_zone_conversion_follows_datetime_behavior():
    tz = parse_time_zone("+02:00")
    assert tz is not None
    local = _dt("lastonholdtime", "UserLocal")
    assert coerce(local, "2024-05-31T14:30:00", to_utc=tz.to_utc) == "2024-05-31T12:30:00Z"
    assert coerce(_dt("x", None), "2024-05-31 14:30", to_utc=tz.to_utc) == "2024-05-31T12:30:00Z"
    # Values with an offset keep it; date-only and time-zone independent aren't shifted.
    assert coerce(local, "2024-05-31T14:30:00Z", to_utc=tz.to_utc) == "2024-05-31T14:30:00Z"
    assert coerce(_dt("d", "DateOnly"), "2024-05-31T23:30:00", to_utc=tz.to_utc) == "2024-05-31"
    tzi = _dt("t", "TimeZoneIndependent")
    assert coerce(tzi, "2024-05-31T14:30:00", to_utc=tz.to_utc) == "2024-05-31T14:30:00Z"
    assert (
        parse_time_zone("-0530")
        .to_utc(  # type: ignore[union-attr]
            __import__("datetime").datetime(2024, 1, 1, 0, 0)
        )
        .isoformat()
        == "2024-01-01T05:30:00+00:00"
    )
    assert parse_time_zone("utc").kind == "utc"  # type: ignore[union-attr]
    assert parse_time_zone("") is None


def test_iana_time_zone_with_daylight_saving():
    try:
        tz = parse_time_zone("Europe/London")
    except TimeZoneError:
        pytest.skip("no time zone data on this computer")
    assert tz is not None
    a = _dt("x", "UserLocal")
    assert coerce(a, "2024-07-01T10:00:00", to_utc=tz.to_utc) == "2024-07-01T09:00:00Z"
    assert coerce(a, "2024-01-15T10:00:00", to_utc=tz.to_utc) == "2024-01-15T10:00:00Z"


def test_missing_time_zone_data_suggests_a_fixed_offset(monkeypatch):
    from zoneinfo import ZoneInfoNotFoundError

    def missing(name):
        raise ZoneInfoNotFoundError(name)

    monkeypatch.setattr(tzmod, "ZoneInfo", missing)
    with pytest.raises(TimeZoneError, match=r"fixed offset such as \+01:00"):
        parse_time_zone("Europe/London")
    # The job / spec still loads (syntax only); the plan fails with the hint.
    assert WriteOptions(input_time_zone="Europe/London").input_time_zone == "Europe/London"


@pytest.mark.parametrize("bad", ["+25:00", "local time", "12"])
def test_bad_time_zone_is_refused(bad):
    with pytest.raises(ValidationError):
        WriteOptions(input_time_zone=bad)


async def test_time_zone_error_fails_the_plan(store, meta, monkeypatch):
    monkeypatch.setattr(tzmod, "ZoneInfo", lambda n: (_ for _ in ()).throw(KeyError(n)))
    s = spec(action="create", options={"input_time_zone": "Mars/Base"})
    with pytest.raises((WriteSpecError, KeyError)):
        await plan(store, None, meta, [{"lastname": "x"}], s)


async def test_user_time_zone_resolved_by_dataverse(store, client, meta):
    calls: list[str] = []

    def convert(request: httpx.Request) -> httpx.Response:
        url = unquote(str(request.url))
        calls.append(url)
        local = url.split("LocalTime=")[1][:19]
        hour = int(local[11:13])
        return httpx.Response(200, json={"UtcTime": f"{local[:11]}{hour - 1:02d}{local[13:]}Z"})

    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + "WhoAmI").respond(200, json={"UserId": ME})
        router.get(url__regex=r".*/usersettingscollection\(" + ME + r"\).*").respond(
            200, json={"timezonecode": 85}
        )
        router.get(url__regex=r".*/UtcTimeFromLocalTime\(.*").mock(side_effect=convert)
        rows = [
            {"lastname": "a", "lastonholdtime": "2024-07-01T10:15:00", "birthdate": "2024-07-01"},
            {"lastname": "b", "lastonholdtime": "2024-07-01T10:45:00"},
            {"lastname": "c", "lastonholdtime": "2024-07-01T10:45:00+00:00"},
        ]
        s = spec(action="create", options={"input_time_zone": "user"})
        async with client:
            p = await plan(store, client, meta, rows, s)
    assert len(calls) == 1 and "TimeZoneCode=85" in calls[0]
    assert [x["target"]["lastonholdtime"] for x in p.samples] == [
        "2024-07-01T09:15:00Z",
        "2024-07-01T09:45:00Z",
        "2024-07-01T10:45:00Z",
    ]
    assert p.samples[0]["target"]["birthdate"] == "2024-07-01"


# Party lists on update


def parties_route(router):
    router.get(BASE + "activityparties").respond(
        200,
        json={
            "value": [
                {"_activityid_value": E1, "participationtypemask": 1, "_partyid_value": U1,
                 "_partyid_value" + LOGICAL: "systemuser"},
                {"_activityid_value": E1, "participationtypemask": 2, "_partyid_value": C2,
                 "_partyid_value" + LOGICAL: "contact"},
                {"_activityid_value": E1, "participationtypemask": 3, "_partyid_value": A1,
                 "_partyid_value" + LOGICAL: "account"},
                {"_activityid_value": E1, "participationtypemask": 3,
                 "addressused": "old@contoso.com"},
            ]
        },
    )  # fmt: skip


async def test_party_list_update_replace_and_append(store, client, meta, profile, tmp_path):
    batch = BatchFake()
    with respx.mock(assert_all_mocked=True) as router:
        parties_route(router)
        router.post(BASE + "$batch").mock(side_effect=batch)
        s = WriteSpec.model_validate(
            {
                "entity": "email",
                "action": "update",
                "columns": {"activityid": "activityid", "to": "to"},
                "fields": {"cc": {"column": "cc", "party_mode": "append"}},
            }
        )
        rows = [{"activityid": E1, "to": f"contact:{C1}", "cc": f"account:{A2}; account:{A1}"}]
        async with client:
            p = await plan(store, client, meta, rows, s)
            assert p.samples[0]["request"] == f"PATCH emails({E1})"
            result = await execute(store, client, profile, p, tmp_path)
    [patch] = batch.of("PATCH")
    got = patch.body["email_activity_parties"]
    assert {
        "participationtypemask": 1,
        "partyid_systemuser@odata.bind": f"/systemusers({U1})",
    } in got
    to = [x for x in got if x["participationtypemask"] == 2]
    assert to == [{"participationtypemask": 2, "partyid_contact@odata.bind": f"/contacts({C1})"}]
    cc = [x for x in got if x["participationtypemask"] == 3]
    assert cc == [
        {"participationtypemask": 3, "partyid_account@odata.bind": f"/accounts({A1})"},
        {"participationtypemask": 3, "addressused": "old@contoso.com"},
        {"participationtypemask": 3, "partyid_account@odata.bind": f"/accounts({A2})"},
    ]
    assert result.counts == {"updated": 1}


def test_party_mode_only_for_party_lists():
    s = spec(action="update", fields={"lastname": {"column": "lastname", "party_mode": "append"}})
    from d365tool.write.prepare import resolve_columns

    with pytest.raises(WriteSpecError, match="party_mode"):
        resolve_columns(s, feature_metadata().get_entity("contact"), ["lastname", "contactid"])


# Elastic tables


def sensor_meta() -> EntityMeta:
    attrs = [
        AttributeMeta(logical_name="contoso_sensordataid", attribute_type="Uniqueidentifier",
                      is_primary_id=True),
        AttributeMeta(logical_name="partitionid", attribute_type="String", max_length=100),
        AttributeMeta(logical_name="contoso_value", attribute_type="Integer"),
    ]  # fmt: skip
    return EntityMeta(
        logical_name="contoso_sensordata",
        entity_set_name="contoso_sensordatas",
        primary_id_attribute="contoso_sensordataid",
        attributes={a.logical_name: a for a in attrs},
        table_type="Elastic",
    )


def test_table_type_from_metadata():
    core = {
        "LogicalName": "contoso_sensordata",
        "EntitySetName": "contoso_sensordatas",
        "PrimaryIdAttribute": "contoso_sensordataid",
        "TableType": "Elastic",
        "Attributes": [],
    }
    assert parse_entity(core).is_elastic
    assert not parse_entity({**core, "TableType": "Standard"}).is_elastic
    assert not parse_entity({k: v for k, v in core.items() if k != "TableType"}).is_elastic


async def test_elastic_delete_uses_delete_multiple_with_partition(store, client, profile, tmp_path):
    meta = InMemoryMetadata([sensor_meta()])
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(
            BASE + "contoso_sensordatas/Microsoft.Dynamics.CRM.DeleteMultiple"
        ).respond(204)
        s = WriteSpec(
            entity="contoso_sensordata",
            action="delete",
            match={"primary_key": "contoso_sensordataid"},
        )
        rows = [
            {"contoso_sensordataid": C1, "partitionid": "device-001"},
            {"contoso_sensordataid": C2, "partitionid": "device-002"},
        ]
        async with client:
            p = await plan(store, client, meta, rows, s)
            assert p.elastic and not p.warnings
            result = await execute(store, client, profile, p, tmp_path)
    body = json.loads(route.calls.last.request.content)
    assert body["Targets"] == [
        {"@odata.type": "Microsoft.Dynamics.CRM.contoso_sensordata",
         "contoso_sensordataid": C1, "partitionid": "device-001"},
        {"@odata.type": "Microsoft.Dynamics.CRM.contoso_sensordata",
         "contoso_sensordataid": C2, "partitionid": "device-002"},
    ]  # fmt: skip
    assert result.counts == {"deleted": 2}
    assert len(read_csv(result, "operations.csv")) == 2


async def test_elastic_update_carries_partitionid(store, client, profile, tmp_path):
    meta = InMemoryMetadata([sensor_meta()])
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(
            BASE + "contoso_sensordatas/Microsoft.Dynamics.CRM.UpdateMultiple"
        ).respond(204)
        s = WriteSpec(entity="contoso_sensordata", action="update")
        rows = [{"contoso_sensordataid": C1, "partitionid": "device-001", "contoso_value": 7}]
        async with client:
            p = await plan(store, client, meta, rows, s)
            await execute(store, client, profile, p, tmp_path)
    [t] = json.loads(route.calls.last.request.content)["Targets"]
    assert t["partitionid"] == "device-001" and t["contoso_value"] == 7


def test_elastic_batch_address_uses_the_partition_key():
    t = Target(
        logical_name="contoso_sensordata",
        entity_set="contoso_sensordatas",
        primary_id="contoso_sensordataid",
    )
    r = Record(
        row=1,
        op=Action.UPDATE,
        record_id=C1,
        partition_id="dev'1",
        body={"partitionid": "dev'1", "contoso_value": 1},
    )
    method, path, _, body = batch_request(t, r)
    assert method == "PATCH"
    assert unquote(path) == f"contoso_sensordatas(contoso_sensordataid={C1},partitionid='dev''1')"
    assert body == {"contoso_value": 1}
    method, path, _, _ = batch_request(t, r.model_copy(update={"op": Action.DELETE}))
    assert method == "DELETE" and "partitionid=" in unquote(path)


def test_coerce_still_validates_datetimes():
    with pytest.raises(CoercionError, match="ISO 8601"):
        coerce(_dt("x", "UserLocal"), "31/05/2024", to_utc=parse_time_zone("+01:00").to_utc)  # type: ignore[union-attr]


# Polymorphic lookups written by SQL DML


async def test_dml_typed_refs_bind_per_row_targets(store, meta):
    from d365tool.sql import parse_dml
    from d365tool.sql.dml import split_typed_refs
    from d365tool.write import MatchSpec

    T1 = "b2b2b2b2-0000-0000-0000-000000000001"
    stmt = parse_dml(
        f"UPDATE contact SET parentcustomerid = 'account:{A1}', ownerid = 'team:{T1}' "
        "WHERE lastname = 'x'",
        meta,
    )
    rows = [
        {"contactid": C1, "parentcustomerid": f"account:{A1}", "ownerid": f"team:{T1}"},
        {"contactid": C2, "parentcustomerid": f"contact:{C3}", "ownerid": f"systemuser:{U1}"},
        {"contactid": C3, "parentcustomerid": "oops", "ownerid": f"team:{T1}"},
    ]
    cols, fields = split_typed_refs(stmt, rows)
    s = WriteSpec(
        entity="contact",
        action="update",
        match=MatchSpec(primary_key="contactid"),
        fields=fields,
        errors={"mode": "redirect"},
    )
    p = await plan(store, None, meta, rows, s, columns=cols)
    t0, t1 = p.samples[0]["target"], p.samples[1]["target"]
    assert t0["parentcustomerid_account@odata.bind"] == f"/accounts({A1})"
    assert t0["ownerid@odata.bind"] == f"/teams({T1})"
    assert t1["parentcustomerid_contact@odata.bind"] == f"/contacts({C3})"
    assert t1["ownerid@odata.bind"] == f"/systemusers({U1})"
    assert p.invalid[0].row == 3


def test_load_cli_options_build_the_spec():
    from d365tool.cli.load import _build_spec

    s = _build_spec(
        "contact", Action.UPSERT, None, None, None, None, None, None, None, None, False,
        impersonate="email:ana@contoso.com", input_time_zone="+01:00",
        duplicate_rule="Contacts with the same e-mail", duplicate_detection=True,
    )  # fmt: skip
    assert s.options.impersonate == "email:ana@contoso.com"
    assert s.options.input_time_zone == "+01:00"
    assert s.options.duplicate_detection
    assert s.match.duplicate_rule == "Contacts with the same e-mail"
