"""Polymorphic lookups in INSERT / UPDATE: '<entity>:<guid>' values."""

from __future__ import annotations

import pytest

from d365tool.sql import BindError, parse_dml
from d365tool.sql.dml import TypedRefError, parse_typed_ref, split_typed_refs

G1 = "a1a1a1a1-0000-0000-0000-000000000001"
G2 = "c1c1c1c1-0000-0000-0000-000000000002"


def test_update_with_typed_customer_and_owner(metadata):
    s = parse_dml(
        f"UPDATE contact SET parentcustomerid = 'account:{G1}', ownerid = 'team:{G2}' "
        "WHERE lastname = 'Contoso'",
        metadata,
    )
    assert s.typed_refs == {
        "parentcustomerid": ["account", "contact"],
        "ownerid": ["systemuser", "team"],
    }
    rows = [{"contactid": G2, "parentcustomerid": f"account:{G1}", "ownerid": f"TEAM:{G2}"}]
    cols, fields = split_typed_refs(s, rows)
    assert cols == ["contactid", "parentcustomerid", "ownerid", "parentcustomerid__target",
                    "ownerid__target"]  # fmt: skip
    assert rows[0] == {
        "contactid": G2,
        "parentcustomerid": G1,
        "ownerid": G2,
        "parentcustomerid__target": "account",
        "ownerid__target": "team",
    }
    assert fields["ownerid"] == {"column": "ownerid", "target_from": "ownerid__target"}


def test_insert_values_with_typed_lookup(metadata):
    s = parse_dml(
        f"INSERT INTO contact (lastname, parentcustomerid) VALUES ('a', 'contact:{G2}'), "
        f"('b', NULL)",
        metadata,
    )
    assert s.typed_refs == {"parentcustomerid": ["account", "contact"]}
    rows = [{"lastname": "a", "parentcustomerid": f"contact:{G2}"},
            {"lastname": "b", "parentcustomerid": None}]  # fmt: skip
    split_typed_refs(s, rows)
    assert rows[0]["parentcustomerid__target"] == "contact"
    assert rows[1]["parentcustomerid__target"] is None


def test_single_target_lookup_accepts_its_own_prefix(metadata):
    s = parse_dml(
        f"UPDATE account SET primarycontactid = 'contact:{G2}' WHERE name = 'x'", metadata
    )
    assert s.typed_refs == {"primarycontactid": ["contact"]}
    s2 = parse_dml(f"UPDATE account SET primarycontactid = '{G2}' WHERE name = 'x'", metadata)
    assert s2.typed_refs == {}


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        (f"UPDATE contact SET parentcustomerid = 'lead:{G1}' WHERE lastname = 'x'",
         "can't point to 'lead'"),
        (f"UPDATE contact SET parentcustomerid = '{G1}' WHERE lastname = 'x'",
         "'<entity>:<guid>'"),
        ("UPDATE contact SET ownerid = 'team:nope' WHERE lastname = 'x'", "not a GUID"),
        (f"INSERT INTO account (name, primarycontactid) VALUES ('x', 'account:{G1}')",
         "can't point to 'account'"),
    ],
)  # fmt: skip
def test_typed_ref_errors(sql, message, metadata):
    with pytest.raises(BindError, match=message):
        parse_dml(sql, metadata)


def test_bad_computed_value_is_left_for_the_write_plan(metadata):
    s = parse_dml(
        "UPDATE contact SET parentcustomerid = emailaddress1 WHERE lastname = 'x'", metadata
    )
    rows = [{"contactid": G2, "parentcustomerid": "not-typed"}]
    split_typed_refs(s, rows)
    assert rows[0]["parentcustomerid"] == "not-typed"
    assert rows[0]["parentcustomerid__target"] == ""
    with pytest.raises(TypedRefError):
        parse_typed_ref("parentcustomerid", ["account", "contact"], "not-typed")
