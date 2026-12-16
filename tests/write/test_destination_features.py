from __future__ import annotations

import csv
import json
import uuid
from urllib.parse import unquote

import httpx
import pytest
import respx

from d365tool.write import WriteSpec, WriteSpecError, execute_plan, plan_write
from d365tool.write.lookups import LookupCache

from .batchfake import BatchFake
from .conftest import BASE
from .featuremeta import metadata as feature_metadata

C1 = "c1c1c1c1-0000-0000-0000-000000000001"
C2 = "c1c1c1c1-0000-0000-0000-000000000002"
A1 = "a1a1a1a1-0000-0000-0000-000000000001"
A2 = "a1a1a1a1-0000-0000-0000-000000000002"
A3 = "a1a1a1a1-0000-0000-0000-000000000003"
U1 = "b1b1b1b1-0000-0000-0000-000000000001"
T1 = "b2b2b2b2-0000-0000-0000-000000000001"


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


def ops(result) -> list[dict]:
    with open(f"{result.log_dir}/operations.csv", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def rejected(result) -> list[dict]:
    with open(f"{result.log_dir}/rejected.csv", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def create_ok(request: httpx.Request) -> httpx.Response:
    targets = json.loads(request.content)["Targets"]
    return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})


# State on create / update


@respx.mock
async def test_state_on_create_is_set_after_the_create(store, client, meta, profile, tmp_path):
    created = respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(
        side_effect=create_ok
    )
    batch = BatchFake()
    respx.post(BASE + "$batch").mock(side_effect=batch)
    rows = [
        {"lastname": "a", "state": "Inactive", "status": "Retired"},
        {"lastname": "b", "state": "", "status": "Active"},
        {"lastname": "c", "state": "0", "status": "Retired"},
    ]
    s = spec(
        action="create",
        columns={"lastname": "lastname", "state": "statecode", "status": "statuscode"},
    )
    async with client:
        p = await plan(store, client, meta, rows, s, sample_size=2)
        assert p.invalid_count == 1 and p.invalid[0].code == "INVALID_STATUS"
        assert "belongs to statecode 1, not 0" in p.invalid[0].message
        assert p.samples[0]["then_state"] == {"statecode": 1, "statuscode": 100}
        assert "statecode" not in p.samples[0]["target"]
        # A status of the initial state can go in the create itself.
        assert p.samples[1]["target"]["statuscode"] == 1 and "then_state" not in p.samples[1]
        s.errors.mode = "redirect"
        p = await plan(store, client, meta, rows, s)
        result = await execute(store, client, profile, p, tmp_path)
    targets = json.loads(created.calls[0].request.content)["Targets"]
    assert "statecode" not in targets[0] and "statuscode" not in targets[0]
    new_id = ops(result)[1]["record_id"]
    [patch] = batch.of("PATCH")
    assert patch.path == f"contacts({new_id})" and patch.headers["If-Match"] == "*"
    assert patch.body == {"statecode": 1, "statuscode": 100}
    assert result.counts == {"created": 2, "failed": 1}


@respx.mock
async def test_update_with_only_a_state_change_sends_just_the_patch(
    store, client, meta, profile, tmp_path
):
    update = respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.UpdateMultiple").mock(
        return_value=httpx.Response(204)
    )
    batch = BatchFake(
        handler=lambda part: (
            (400, {}, {"error": {"code": "0x1", "message": "No state"}})
            if C2 in part.path
            else (204, {}, None)
        )
    )
    respx.post(BASE + "$batch").mock(side_effect=batch)
    rows = [
        {"contactid": C1, "lastname": "", "status": "Retired"},
        {"contactid": C2, "lastname": "x", "status": "Inactive"},
    ]
    s = spec(
        action="update",
        columns={"contactid": "contactid", "lastname": "lastname", "status": "statuscode"},
        errors={"mode": "redirect"},
    )
    async with client:
        p = await plan(store, client, meta, rows, s)
        result = await execute(store, client, profile, p, tmp_path)
    assert [json.loads(c.request.content)["Targets"] for c in update.calls] == [
        [{"@odata.type": "Microsoft.Dynamics.CRM.contact", "contactid": C2, "lastname": "x"}]
    ]
    assert [p.body for p in batch.of("PATCH")] == [
        {"statecode": 1, "statuscode": 100},
        {"statecode": 1, "statuscode": 2},
    ]
    log = ops(result)
    assert log[0]["result"] == "updated"
    assert (
        log[1]["result"] == "failed" and "then setting state failed: No state" in log[1]["message"]
    )
    assert rejected(result)[0]["contactid"] == C2


async def test_setstate_action_validates_status_against_state(store, metadata):
    meta = feature_metadata()
    rows = [{"id": C1, "state": "1", "status": "2"}, {"id": C2, "state": "0", "status": "2"}]
    s = spec(
        action="setstate",
        columns={"id": "contactid", "state": "statecode", "status": "statuscode"},
        errors={"mode": "redirect"},
    )
    p = await plan(store, None, meta, rows, s)
    assert p.counts == {"create": 0, "update": 0, "upsert": 0, "delete": 0, "setstate": 1}
    assert p.samples[0]["request"] == f"PATCH contacts({C1})"
    assert p.samples[0]["body"] == {"statecode": 1, "statuscode": 2}
    assert p.invalid[0].code == "INVALID_STATUS"


# Text lookups


def accounts_route(seen: list[str]):
    data = [
        {"accountid": A1, "accountnumber": "A-1"},
        {"accountid": A2, "accountnumber": "DUP"},
        {"accountid": A3, "accountnumber": "dup"},
        {"accountid": A3.replace("3", "4"), "accountnumber": "Café"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        f = request.url.params["$filter"]
        seen.append(f)
        return httpx.Response(
            200,
            json={
                "value": [
                    d
                    for d in data
                    if f"'{d['accountnumber']}'".lower() in f.lower()
                    or (d["accountnumber"] == "Café" and "'cafe'" in f.lower())
                ]
            },
        )

    return respx.get(BASE + "accounts").mock(side_effect=handler)


def lookup_spec(**lk) -> WriteSpec:
    return spec(
        action="create",
        columns={"name": "lastname"},
        fields={
            "new_accountid": {
                "lookup": {"entity": "account", "by": ["accountnumber"], "columns": ["acct"], **lk}
            }
        },
        errors={"mode": "redirect"},
    )


LOOKUP_ROWS = [
    {"name": "n1", "acct": "A-1"},
    {"name": "n2", "acct": "a-1"},
    {"name": "n3", "acct": "Z"},
    {"name": "n4", "acct": ""},
    {"name": "n5", "acct": "DUP"},
]


@respx.mock
async def test_text_lookup_batches_one_query_and_applies_policies(store, client, meta):
    seen: list[str] = []
    accounts_route(seen)
    async with client:
        p = await plan(store, client, meta, LOOKUP_ROWS, lookup_spec(), sample_size=5)
    assert len(seen) == 1 and seen[0].startswith(
        "Microsoft.Dynamics.CRM.In(PropertyName='accountnumber',PropertyValues=["
    )
    assert p.lookup_requests == 1
    binds = [s["target"].get("new_AccountId@odata.bind") for s in p.samples]
    assert binds == [f"/accounts({A1})", f"/accounts({A1})", None]
    codes = {i.row: i.code for i in p.invalid}
    assert codes == {3: "LOOKUP_NOT_FOUND", 5: "LOOKUP_AMBIGUOUS"}


@respx.mock
async def test_text_lookup_skip_null_first_and_shared_cache(store, client, meta):
    seen: list[str] = []
    accounts_route(seen)
    cache = LookupCache()
    async with client:
        p = await plan(
            store,
            client,
            meta,
            LOOKUP_ROWS,
            lookup_spec(on_missing="skip_row", on_multiple="first"),
            lookup_cache=cache,
            sample_size=5,
        )
        assert p.invalid_count == 0 and [i.row for i in p.skipped] == [3]
        assert p.samples[3]["target"]["new_AccountId@odata.bind"] == f"/accounts({A2})"
        p2 = await plan(
            store, client, meta, LOOKUP_ROWS, lookup_spec(on_missing="null"), lookup_cache=cache
        )
    assert len(seen) == 1  # the second plan is served from the cache
    assert p2.samples[2]["target"]["new_AccountId@odata.bind"] is None


@respx.mock
async def test_text_lookup_case_and_diacritics(store, client, meta):
    accounts_route([])
    rows = [{"name": "x", "acct": "a-1"}, {"name": "y", "acct": "Cafe"}]
    async with client:
        strict = await plan(store, client, meta, rows, lookup_spec(case_sensitive=True))
        loose = await plan(store, client, meta, rows, lookup_spec(ignore_diacritics=True))
    assert [i.code for i in strict.invalid] == ["LOOKUP_NOT_FOUND", "LOOKUP_NOT_FOUND"]
    assert loose.invalid_count == 0


async def test_text_lookup_bad_attribute_is_a_spec_error(store, meta):
    with pytest.raises(WriteSpecError, match="lookup attribute 'nope' is not on account"):
        await plan(store, None, meta, LOOKUP_ROWS, lookup_spec(by=["nope"]))


# Option sets


@respx.mock
async def test_unknown_option_is_created_then_used(store, client, meta, profile, tmp_path):
    inserted = respx.post(BASE + "InsertOptionValue").mock(
        return_value=httpx.Response(200, json={"NewOptionValue": 100000})
    )
    published = respx.post(BASE + "PublishXml").mock(return_value=httpx.Response(204))
    created = respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(
        side_effect=create_ok
    )
    rows = [
        {"lastname": "a", "tier": "Gold", "likes": "Milk;Yogurt"},
        {"lastname": "b", "tier": "Bronze", "likes": "yogurt"},
        {"lastname": "c", "tier": "bronze", "likes": ""},
    ]
    s = spec(
        action="create",
        columns={"lastname": "lastname"},
        fields={
            "new_tier": {"column": "tier", "on_unknown": "create"},
            "new_interests": {"column": "likes", "on_unknown": "create"},
        },
    )
    async with client:
        p = await plan(store, client, meta, rows, s)
        assert [(n.attribute, n.label) for n in p.new_options] == [
            ("new_interests", "Yogurt"),
            ("new_tier", "Bronze"),
        ]
        assert inserted.call_count == 0
        await execute(store, client, profile, p, tmp_path)
    bodies = [json.loads(c.request.content) for c in inserted.calls]
    assert bodies[1]["EntityLogicalName"] == "contact"
    assert bodies[1]["AttributeLogicalName"] == "new_tier"
    assert bodies[1]["Label"]["LocalizedLabels"][0] == {
        "@odata.type": "Microsoft.Dynamics.CRM.LocalizedLabel",
        "Label": "Bronze",
        "LanguageCode": 1033,
    }
    assert (
        "<entity>contact</entity>" in json.loads(published.calls[0].request.content)["ParameterXml"]
    )
    targets = json.loads(created.calls[0].request.content)["Targets"]
    assert [t["new_tier"] for t in targets] == [1, 100000, 100000]
    assert targets[0]["new_interests"] == "10,100000" and targets[1]["new_interests"] == "100000"


async def test_unknown_option_null_skip_and_global_guard(store, meta):
    rows = [{"lastname": "a", "tier": "Bronze"}, {"lastname": "b", "tier": "Gold"}]

    def s(policy: str, attr: str = "new_tier", **kw) -> WriteSpec:
        return spec(
            action="create",
            columns={"lastname": "lastname"},
            fields={attr: {"column": "tier", "on_unknown": policy, **kw}},
        )

    p = await plan(store, None, meta, rows, s("null"))
    assert p.samples[0]["target"]["new_tier"] is None and p.samples[1]["target"]["new_tier"] == 1
    p = await plan(store, None, meta, rows, s("skip_row"))
    assert [i.code for i in p.skipped] == ["UNKNOWN_OPTION"] and p.counts["create"] == 1
    p = await plan(store, None, meta, rows, s("error"))
    assert p.invalid[0].code == "UNKNOWN_OPTION"
    with pytest.raises(WriteSpecError, match="global option set 'new_region'"):
        await plan(store, None, meta, rows, s("create", "new_region"))
    p = await plan(store, None, meta, rows, s("create", "new_region", allow_global=True))
    assert p.new_options[0].option_set == "new_region"


# ignore_unchanged / ignore_nulls


@respx.mock
async def test_ignore_unchanged_sends_only_changed_columns(store, client, meta, profile, tmp_path):
    current = [
        {"contactid": C1, "lastname": "Same", "firstname": "Old", "_new_accountid_value": A1},
        {"contactid": C2, "lastname": "Same", "firstname": "Same", "_new_accountid_value": A1},
    ]
    reads = respx.get(BASE + "contacts").mock(
        return_value=httpx.Response(200, json={"value": current})
    )
    update = respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.UpdateMultiple").mock(
        return_value=httpx.Response(204)
    )
    rows = [
        {"contactid": C1, "lastname": "Same", "firstname": "New", "acct": A1},
        {"contactid": C2, "lastname": "Same", "firstname": "Same", "acct": A1.upper()},
    ]
    s = spec(
        action="update",
        columns={
            "contactid": "contactid",
            "lastname": "lastname",
            "firstname": "firstname",
            "acct": "new_accountid",
        },
        options={"ignore_unchanged": True},
    )
    async with client:
        p = await plan(store, client, meta, rows, s)
        result = await execute(store, client, profile, p, tmp_path)
    f = unquote(str(reads.calls[0].request.url))
    assert f"PropertyValues=['{C1}','{C2}']" in f and "_new_accountid_value" in f
    assert p.unchanged_count == 1 and p.counts["update"] == 1
    assert json.loads(update.calls[0].request.content)["Targets"] == [
        {"@odata.type": "Microsoft.Dynamics.CRM.contact", "contactid": C1, "firstname": "New"}
    ]
    log = ops(result)
    assert [o["result"] for o in log] == ["unchanged", "updated"]
    assert log[0]["record_id"] == C2
    assert result.counts == {"unchanged": 1, "updated": 1}


async def test_ignore_nulls_never_sends_empty_values(store, meta):
    rows = [{"contactid": C1, "lastname": "", "firstname": "x"}]
    s = spec(
        action="update",
        columns={"contactid": "contactid", "lastname": "lastname", "firstname": "firstname"},
        options={"empty_as_null": True},
    )
    p = await plan(store, None, meta, rows, s)
    assert p.samples[0]["target"]["lastname"] is None
    s.options.ignore_nulls = True
    p = await plan(store, None, meta, rows, s)
    assert "lastname" not in p.samples[0]["target"]


# Matching policies


def email_matches(request: httpx.Request) -> httpx.Response:
    f = request.url.params["$filter"]
    out = []
    if "'two@contoso.com'" in f:
        out += [
            {"contactid": C1, "emailaddress1": "two@contoso.com"},
            {"contactid": C2, "emailaddress1": "two@contoso.com"},
        ]
    return httpx.Response(200, json={"value": out})


@respx.mock
async def test_on_multiple_update_all_writes_every_match(store, client, meta, profile, tmp_path):
    respx.get(BASE + "contacts").mock(side_effect=email_matches)
    update = respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.UpdateMultiple").mock(
        return_value=httpx.Response(204)
    )
    rows = [{"email": "two@contoso.com", "lastname": "Z"}]

    def s(policy: str) -> WriteSpec:
        return spec(
            action="update",
            columns={"email": "emailaddress1", "lastname": "lastname"},
            match={"fields": ["emailaddress1"], "on_multiple": policy},
        )

    async with client:
        assert (await plan(store, client, meta, rows, s("error"))).invalid[0].code == (
            "AMBIGUOUS_MATCH"
        )
        assert (await plan(store, client, meta, rows, s("ignore"))).skipped[0].code == (
            "MULTIPLE_MATCHES"
        )
        one = await plan(store, client, meta, rows, s("update_one"))
        assert one.samples[0]["target"]["contactid"] == C1 and "also" not in one.samples[0]
        p = await plan(store, client, meta, rows, s("update_all"))
        assert p.samples[0]["also"] == [C2]
        result = await execute(store, client, profile, p, tmp_path)
    targets = json.loads(update.calls[0].request.content)["Targets"]
    assert [t["contactid"] for t in targets] == [C1, C2]
    [op] = ops(result)
    assert op["result"] == "updated" and op["message"] == "2 of 2 matched records written"


async def test_on_duplicate_input_first_and_last(store, meta):
    rows = [
        {"contactid": C1, "lastname": "first"},
        {"contactid": C1, "lastname": "last"},
    ]

    def s(policy: str) -> WriteSpec:
        return spec(
            action="upsert",
            columns={"contactid": "contactid", "lastname": "lastname"},
            match={"primary_key": "contactid", "on_duplicate_input": policy},
        )

    p = await plan(store, None, meta, rows, s("error"))
    assert p.invalid[0].row == 2 and p.invalid[0].code == "DUPLICATE_KEY"
    p = await plan(store, None, meta, rows, s("first"))
    assert p.invalid_count == 0 and p.skipped[0].row == 2
    assert p.samples[0]["target"]["lastname"] == "first"
    p = await plan(store, None, meta, rows, s("last"))
    assert p.skipped[0].row == 1 and p.samples[0]["target"]["lastname"] == "last"


# Special fields


async def test_owner_and_customer_with_per_row_target(store, meta):
    rows = [
        {"lastname": "a", "owner": U1, "otype": "systemuser", "cust": A1, "ctype": "account"},
        {"lastname": "b", "owner": T1, "otype": "Team", "cust": C2, "ctype": "contacts"},
        {"lastname": "c", "owner": T1, "otype": "queue", "cust": "", "ctype": ""},
    ]
    s = spec(
        action="create",
        columns={"lastname": "lastname"},
        fields={
            "ownerid": {"column": "owner", "target_from": "otype"},
            "parentcustomerid": {"column": "cust", "target_from": "ctype"},
        },
        errors={"mode": "redirect"},
    )
    p = await plan(store, None, meta, rows, s)
    t0, t1 = p.samples[0]["target"], p.samples[1]["target"]
    assert t0["ownerid@odata.bind"] == f"/systemusers({U1})"
    assert t0["parentcustomerid_account@odata.bind"] == f"/accounts({A1})"
    assert t1["ownerid@odata.bind"] == f"/teams({T1})"
    assert t1["parentcustomerid_contact@odata.bind"] == f"/contacts({C2})"
    assert p.invalid[0].row == 3 and p.invalid[0].code == "INVALID_TARGET"
    assert "systemuser, team" in p.invalid[0].message


@respx.mock
async def test_activity_party_lists_are_deep_inserted(store, client, meta, profile, tmp_path):
    batch = BatchFake()
    respx.post(BASE + "$batch").mock(side_effect=batch)
    rows = [
        {
            "subject": "Hello",
            "sender": json.dumps([{"type": "systemuser", "id": U1}]),
            "to": f"contact:{C1}; someone@contoso.com",
            "cc": f"account:{A1}",
        }
    ]
    s = WriteSpec(
        entity="email",
        action="create",
        columns={"subject": "subject", "sender": "from", "to": "to", "cc": "cc"},
    )
    async with client:
        p = await plan(store, client, meta, rows, s)
        assert not p.uses_xmultiple and p.samples[0]["request"] == "POST emails"
        result = await execute(store, client, profile, p, tmp_path)
    [post] = batch.of("POST")
    assert post.path == "emails"
    assert post.body["email_activity_parties"] == [
        {"participationtypemask": 1, "partyid_systemuser@odata.bind": f"/systemusers({U1})"},
        {"participationtypemask": 2, "partyid_contact@odata.bind": f"/contacts({C1})"},
        {"participationtypemask": 2, "addressused": "someone@contoso.com"},
        {"participationtypemask": 3, "partyid_account@odata.bind": f"/accounts({A1})"},
    ]
    assert result.counts == {"created": 1}
    with pytest.raises(WriteSpecError, match="create, update or upsert"):
        await plan(
            store,
            None,
            meta,
            [{"activityid": C1, "to": "a@contoso.com"}],
            WriteSpec(
                entity="email", action="delete", columns={"activityid": "activityid", "to": "to"}
            ),
        )


async def test_errors_ignore_and_max_errors(store, client, meta, profile, tmp_path):
    rows = [{"lastname": "a", "tier": "Nope"}, {"lastname": "b", "tier": "Gold"}]
    s = spec(
        action="create",
        columns={"lastname": "lastname", "tier": "new_tier"},
        errors={"mode": "ignore", "max_errors": 0},
    )
    p = await plan(store, None, meta, rows, s)
    from d365tool.write import WriteGuardError

    with pytest.raises(WriteGuardError, match="exceeds max_errors=0"):
        await execute(store, client, profile, p, tmp_path)
    s.errors.max_errors = 1
    p = await plan(store, None, meta, rows, s)
    with respx.mock:
        respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(
            side_effect=create_ok
        )
        async with client:
            result = await execute(store, client, profile, p, tmp_path)
    assert result.counts == {"created": 1, "failed": 1}
    assert rejected(result) == []  # ignore: failures are only in operations.csv
    assert ops(result)[0]["result"] == "failed"
