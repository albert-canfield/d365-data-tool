"""Destination value options: change flags, invalid-character stripping and text truncation."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from d365tool.jobs.mapping import build_write_mapping
from d365tool.jobs.models import DataverseDestination
from d365tool.write import WriteSpec, WriteSpecError, execute_plan, plan_write
from d365tool.write.coerce import CoercionError, flag_value, strip_invalid_chars
from d365tool.write.prepare import STAT_STRIPPED, STAT_TRUNCATED, STAT_UNFLAGGED

from .conftest import ACCOUNT_ID, BASE

C1 = "c1c1c1c1-0000-0000-0000-000000000001"
C2 = "c1c1c1c1-0000-0000-0000-000000000002"


def body(sample: dict) -> dict:
    return {k: v for k, v in sample["target"].items() if not k.startswith("@")}


def spec(**kw) -> WriteSpec:
    return WriteSpec.model_validate({"entity": "contact", **kw})


async def plan(store, metadata, rows, s, client=None):
    return await plan_write(
        rows, s, store=store, profile_name="dev", client=client, metadata=metadata
    )


def test_strip_invalid_chars_keeps_tab_newlines_and_pairs():
    assert strip_invalid_chars("a\x00b\x1fc\td\ne\rf\ud800g￾h\U0001f600") == (
        "abc\td\ne\rfgh\U0001f600"
    )


def test_flag_values():
    assert [flag_value("f", v) for v in (True, 0, "yes", " N ", "", None)] == [
        True,
        False,
        True,
        False,
        None,
        None,
    ]
    with pytest.raises(CoercionError, match="change flag 'maybe'"):
        flag_value("f", "maybe")


async def test_change_flags_leave_fields_out(store, metadata):
    s = spec(
        action="create",
        columns={"lastname": "lastname"},
        fields={
            "firstname": {"column": "first", "changed_from": "first_changed"},
            "emailaddress1": {"column": "email", "changed_from": "email_changed"},
        },
    )
    rows = [
        {"lastname": "A", "first": "Ann", "first_changed": "true", "email": "a@x.invalid",
         "email_changed": "false"},
        {"lastname": "B", "first": "Bo", "first_changed": 0, "email": "b@x.invalid",
         "email_changed": ""},
        {"lastname": "C", "first": "Cy", "first_changed": "perhaps", "email": "c@x.invalid",
         "email_changed": "1"},
    ]  # fmt: skip
    p = await plan(store, metadata, rows, s)
    assert p.counts["create"] == 2 and p.invalid_count == 1
    assert p.invalid[0].code == "INVALID_CHANGE_FLAG"
    a, b = (body(x) for x in p.samples)
    assert a == {"lastname": "A", "firstname": "Ann"}
    assert b == {"lastname": "B", "emailaddress1": "b@x.invalid"}
    assert p.stats == {STAT_UNFLAGGED: 2}
    assert "2 value(s) left out because their change flag is false" in p.warnings


async def test_change_flags_all_false_skip_the_update(store, metadata):
    s = spec(
        action="update",
        columns={"contactid": "contactid"},
        fields={"firstname": {"column": "first", "changed_from": "chg"}},
    )
    rows = [
        {"contactid": C1, "first": "Ann", "chg": "no"},
        {"contactid": C2, "first": "Bo", "chg": "yes"},
    ]
    p = await plan(store, metadata, rows, s)
    assert p.counts["update"] == 1 and p.skipped[0].code == "NO_CHANGES"


async def test_change_flag_on_a_match_column_is_refused(store, metadata):
    s = spec(
        action="update",
        match={"alternate_key": ["emailaddress1"]},
        columns={"first": "firstname"},
        fields={"emailaddress1": {"column": "email", "changed_from": "chg"}},
    )
    with pytest.raises(WriteSpecError, match="match column"):
        await plan(store, metadata, [{"first": "A", "email": "a@x.invalid", "chg": 1}], s)


async def test_strip_invalid_chars(store, metadata):
    rows = [
        {"firstname": "An\x00na", "lastname": "Lo\x1bpez"},
        {"firstname": "Bo", "lastname": "X"},
    ]
    off = await plan(store, metadata, rows, spec(action="create"))
    assert off.samples[0]["target"]["firstname"] == "An\x00na" and off.stats == {}
    on = await plan(
        store, metadata, rows, spec(action="create", options={"strip_invalid_chars": True})
    )
    assert body(on.samples[0]) == {"firstname": "Anna", "lastname": "Lopez"}
    assert on.stats == {STAT_STRIPPED: 2}
    assert any("2 text value(s) had invalid characters removed" in w for w in on.warnings)


async def test_truncate_text(store, metadata):
    rows = [{"firstname": "x" * 60, "lastname": "ok"}]
    off = await plan(store, metadata, rows, spec(action="create"))
    assert off.invalid[0].code == "TOO_LONG"
    on = await plan(store, metadata, rows, spec(action="create", options={"truncate_text": True}))
    assert on.invalid_count == 0
    assert on.samples[0]["target"]["firstname"] == "x" * 50
    assert on.stats == {STAT_TRUNCATED: 1}


async def test_truncate_text_never_cuts_match_columns(store, metadata):
    s = spec(
        action="update",
        match={"alternate_key": ["emailaddress1"]},
        options={"truncate_text": True},
    )
    p = await plan(store, metadata, [{"emailaddress1": "e" * 120, "firstname": "y" * 70}], s)
    assert p.invalid[0].code == "TOO_LONG" and "emailaddress1" in p.invalid[0].message


@respx.mock
async def test_change_flags_and_cleaning_reach_the_request(
    store, metadata, client, profile, tmp_path
):
    sent = respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.UpdateMultiple").mock(
        return_value=httpx.Response(204)
    )
    s = spec(
        action="update",
        columns={"contactid": "contactid"},
        fields={
            "firstname": {"column": "first", "changed_from": "first_chg"},
            "lastname": {"column": "last", "changed_from": "last_chg"},
        },
        options={"strip_invalid_chars": True, "truncate_text": True},
    )
    rows = [{"contactid": C1, "first": "A\x07nn", "first_chg": "y", "last": "z" * 80,
             "last_chg": "n"}]  # fmt: skip
    p = await plan(store, metadata, rows, s)
    res = await execute_plan(
        p.id,
        client=client,
        store=store,
        profile_name="dev",
        profile=profile,
        log_root=tmp_path / "logs",
    )
    assert res.status == "ok"
    [target] = json.loads(sent.calls[0].request.content)["Targets"]
    assert target["firstname"] == "Ann" and "lastname" not in target
    assert p.stats == {STAT_STRIPPED: 1, STAT_UNFLAGGED: 1}


def test_job_mapping_carries_change_flags_and_options():
    d = DataverseDestination.model_validate(
        {
            "entity": "contact",
            "from": "src",
            "action": "update",
            "match": {"primary_key": "contactid"},
            "columns": {
                "contactid": "id",
                "firstname": {"column": "first", "changed_from": "first_changed"},
            },
            "options": {"strip_invalid_chars": True, "truncate_text": True},
        }
    )
    wm = build_write_mapping(d, ["id", "first", "first_changed", "other"])
    f = wm.spec.fields["firstname"]
    assert (f.column, f.changed_from) == ("first", "first_changed")
    o = wm.spec.options
    assert o.strip_invalid_chars and o.truncate_text
    # Explicit columns: the rest of the input is not mapped by name.
    assert wm.spec.map_by_name is False
    assert d.to_write_spec().fields["firstname"].changed_from == "first_changed"


async def test_explicit_job_columns_do_not_auto_map_the_rest(store, metadata):
    """Only flagged fields mapped: the other input columns must not bind by name."""
    d = DataverseDestination.model_validate(
        {
            "entity": "contact",
            "from": "src",
            "action": "update",
            "match": {"primary_key": "contactid"},
            "columns": {
                "contactid": {"column": "contactid", "changed_from": "always"},
                "firstname": {"column": "first", "changed_from": "chg"},
            },
        }
    )
    cols = ["contactid", "first", "chg", "always", "lastname"]
    wm = build_write_mapping(d, cols)
    with pytest.raises(WriteSpecError, match="match column"):
        await plan(store, metadata, [dict.fromkeys(cols, "1")], wm.spec)
    d.columns["contactid"] = "contactid"
    wm = build_write_mapping(d, cols)
    row = {"contactid": ACCOUNT_ID, "first": "Ann", "chg": "1", "always": "1", "lastname": "Z"}
    p = await plan(store, metadata, [row], wm.spec)
    assert body(p.samples[0]) == {"contactid": ACCOUNT_ID, "firstname": "Ann"}
