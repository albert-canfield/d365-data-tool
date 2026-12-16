from __future__ import annotations

import pytest

from d365tool.write.coerce import CoercionError, coerce
from d365tool.write.prepare import (
    WriteSpecError,
    bind_targets,
    build_records,
    check_writable,
    dedupe,
    resolve_columns,
    resolve_match,
)
from d365tool.write.spec import WriteSpec

from .conftest import ACCOUNT_ID, USER_ID, contact_meta


def attr(name: str):
    return contact_meta().attributes[name]


@pytest.mark.parametrize(
    ("name", "raw", "expected"),
    [
        ("lastname", "Smith", "Smith"),
        ("lastname", 42, "42"),
        ("numberofchildren", "3", 3),
        ("numberofchildren", "1,200", 1200),
        ("numberofchildren", 2.0, 2),
        ("creditlimit", "1234.50", 1234.5),
        ("creditlimit", "£1,000", 1000),
        ("donotemail", "yes", True),
        ("donotemail", "0", False),
        ("donotemail", "do not allow", True),
        ("donotemail", True, True),
        ("birthdate", "1980-05-31T23:00:00", "1980-05-31"),
        ("lastonholdtime", "2024-05-31T14:30:00+01:00", "2024-05-31T13:30:00Z"),
        ("lastonholdtime", "2024-05-31", "2024-05-31T00:00:00Z"),
        ("lastonholdtime", "2024-05-31T14:30:00Z", "2024-05-31T14:30:00Z"),
        (
            "contactid",
            "{AAAAAAAA-0000-0000-0000-000000000001}",
            "aaaaaaaa-0000-0000-0000-000000000001",
        ),
        ("gendercode", "female", 2),
        ("gendercode", "MALE", 1),
        ("gendercode", "2", 2),
        ("gendercode", 1, 1),
        ("new_interests", "milk; Cheese", "10,20"),
    ],
)
def test_coerce(name, raw, expected):
    assert coerce(attr(name), raw) == expected


@pytest.mark.parametrize(
    ("name", "raw", "code"),
    [
        ("numberofchildren", "2.5", "INVALID_VALUE"),
        ("numberofchildren", "abc", "INVALID_VALUE"),
        ("creditlimit", "lots", "INVALID_VALUE"),
        ("donotemail", "maybe", "INVALID_VALUE"),
        ("lastonholdtime", "31/05/2024", "INVALID_VALUE"),
        ("contactid", "not-a-guid", "INVALID_GUID"),
        ("gendercode", "Other", "UNKNOWN_OPTION"),
        ("gendercode", "7", "UNKNOWN_OPTION"),
        ("lastname", "x" * 51, "TOO_LONG"),
    ],
)
def test_coerce_errors(name, raw, code):
    with pytest.raises(CoercionError) as ei:
        coerce(attr(name), raw)
    assert ei.value.code == code


def test_unknown_option_lists_labels():
    with pytest.raises(CoercionError) as ei:
        coerce(attr("gendercode"), "Other")
    assert "Male (1)" in ei.value.message and "Female (2)" in ei.value.message


def _prepare(spec: WriteSpec, rows, metadata):
    entity = contact_meta()
    cols = list(rows[0].keys())
    b = resolve_columns(spec, entity, cols)
    bind_targets(b, metadata)
    m = resolve_match(spec, entity, b)
    check_writable(spec, m, b, entity)
    built = build_records(spec, entity, m, b, rows)
    return built.records, built.invalid, built.pending


def test_auto_mapping_unknown_column_suggests(metadata):
    spec = WriteSpec(entity="contact", action="create")
    with pytest.raises(WriteSpecError) as ei:
        resolve_columns(spec, contact_meta(), ["lastname", "emailadress1"])
    assert "emailadress1" in str(ei.value) and "emailaddress1" in str(ei.value)


def test_lookup_binding_single_and_explicit_polymorphic(metadata):
    spec = WriteSpec(
        entity="contact",
        action="create",
        columns={
            "Last": "lastname",
            "Owner": "preferredsystemuserid",
            "Company": "parentcustomerid:account",
        },
    )
    recs, invalid, _ = _prepare(
        spec, [{"Last": "Smith", "Owner": USER_ID, "Company": ACCOUNT_ID}], metadata
    )
    assert not invalid
    assert recs[0].body == {
        "lastname": "Smith",
        "preferredsystemuserid@odata.bind": f"/systemusers({USER_ID})",
        "parentcustomerid_account@odata.bind": f"/accounts({ACCOUNT_ID})",
    }


def test_polymorphic_without_target_is_an_error():
    spec = WriteSpec(entity="contact", action="create", columns={"c": "parentcustomerid"})
    with pytest.raises(WriteSpecError, match="polymorphic"):
        resolve_columns(spec, contact_meta(), ["c"])


def test_not_valid_for_create_rejected(metadata):
    # statecode isn't valid for create either, but it is set after the create instead.
    spec = WriteSpec(entity="contact", action="create")
    entity = contact_meta()
    b = resolve_columns(spec, entity, ["lastname", "statecode", "createdon"])
    with pytest.raises(WriteSpecError, match="Not valid for create on contact: createdon$"):
        check_writable(spec, resolve_match(spec, entity, b), b, entity)


def test_per_row_errors_collected(metadata):
    spec = WriteSpec(entity="contact", action="create")
    rows = [
        {"lastname": "Ok", "gendercode": "Male", "numberofchildren": ""},
        {"lastname": "Bad", "gendercode": "Robot", "numberofchildren": "x"},
    ]
    recs, invalid, _ = _prepare(spec, rows, metadata)
    assert [r.row for r in recs] == [1]
    assert recs[0].body == {"lastname": "Ok", "gendercode": 1}
    assert invalid[0].row == 2 and invalid[0].code == "UNKNOWN_OPTION"
    assert "Robot" in invalid[0].message and "numberofchildren" in invalid[0].message


def test_empty_as_null(metadata):
    spec = WriteSpec(
        entity="contact",
        action="update",
        options={"empty_as_null": True},
        columns={"id": "contactid", "ln": "lastname", "own": "preferredsystemuserid"},
    )
    recs, _, _ = _prepare(spec, [{"id": ACCOUNT_ID, "ln": "", "own": None}], metadata)
    assert recs[0].body == {"lastname": None, "preferredsystemuserid@odata.bind": None}
    assert recs[0].record_id == ACCOUNT_ID


def test_alternate_key_must_exist():
    spec = WriteSpec(entity="contact", action="upsert", match={"alternate_key": ["lastname"]})
    entity = contact_meta()
    b = resolve_columns(spec, entity, ["lastname"])
    with pytest.raises(WriteSpecError, match="emailkey"):
        resolve_match(spec, entity, b)


def test_update_needs_match():
    spec = WriteSpec(entity="contact", action="update")
    entity = contact_meta()
    with pytest.raises(WriteSpecError, match="needs a match"):
        resolve_match(spec, entity, resolve_columns(spec, entity, ["lastname"]))


def test_upsert_alternate_key_paths_and_duplicates(metadata):
    spec = WriteSpec(
        entity="contact", action="upsert", match={"alternate_key": ["firstname", "lastname"]}
    )
    rows = [
        {"firstname": "Ann", "lastname": "O'Neil", "emailaddress1": "a@x.com"},
        {"firstname": "Bob", "lastname": "", "emailaddress1": "b@x.com"},
        {"firstname": "ann", "lastname": "o'neil", "emailaddress1": "c@x.com"},
    ]
    recs, invalid, pending = _prepare(spec, rows, metadata)
    assert not pending
    assert recs[0].key_path == "contacts(firstname='Ann',lastname='O''Neil')"
    assert recs[0].body["firstname"] == "Ann"
    assert invalid[0].row == 2 and invalid[0].code == "MISSING_KEY"
    kept, dupes, _ = dedupe(recs)
    assert [r.row for r in kept] == [1]
    assert dupes[0].code == "DUPLICATE_KEY" and dupes[0].row == 3


def test_upsert_primary_key_empty_becomes_create(metadata):
    spec = WriteSpec(entity="contact", action="upsert")
    rows = [
        {"contactid": ACCOUNT_ID, "lastname": "A"},
        {"contactid": "", "lastname": "B"},
    ]
    recs, invalid, _ = _prepare(spec, rows, metadata)
    assert not invalid
    assert [(r.op.value, r.record_id) for r in recs] == [("upsert", ACCOUNT_ID), ("create", None)]
    assert "contactid" not in recs[0].body


def test_delete_requires_key_per_row(metadata):
    spec = WriteSpec(entity="contact", action="delete")
    recs, invalid, _ = _prepare(spec, [{"contactid": ACCOUNT_ID}, {"contactid": ""}], metadata)
    assert [r.record_id for r in recs] == [ACCOUNT_ID]
    assert invalid[0].code == "MISSING_KEY"
