from __future__ import annotations

import pytest

from d365tool.sql import BindError, DmlGuardError, UnsupportedSqlError, is_dml, parse_dml, translate


def test_insert_values(metadata):
    s = parse_dml(
        "INSERT INTO contact (firstname, LastName) VALUES ('Ada', 'Contoso'), ('Bob', NULL)",
        metadata,
    )
    assert (s.action, s.entity, s.columns) == ("create", "contact", ["firstname", "lastname"])
    assert s.read_sql == (
        "SELECT 'Ada' AS firstname, 'Contoso' AS lastname UNION ALL "
        "SELECT 'Bob' AS firstname, NULL AS lastname"
    )
    assert translate(s.read_sql, metadata, allow_local=True).backend == "sqlite"


def test_insert_select(metadata):
    s = parse_dml("INSERT INTO contact (lastname) SELECT name FROM account", metadata)
    assert s.action == "create" and s.read_sql == "SELECT name FROM account"


def test_update_reads_primary_id_and_new_values(metadata):
    s = parse_dml(
        "UPDATE contact SET jobtitle = UPPER(jobtitle), description = NULL "
        "WHERE statecode = 'Active'",
        metadata,
    )
    assert s.action == "update" and s.columns == ["contactid", "jobtitle", "description"]
    q = translate(s.read_sql, metadata, allow_local=True)
    assert q.local_remainder is not None
    assert "statecode" in q.local_remainder.scans[0].query.fetchxml


def test_update_with_join(metadata):
    s = parse_dml(
        "UPDATE c SET jobtitle = a.name FROM contact c "
        "JOIN account a ON c.parentcustomerid = a.accountid WHERE a.statecode = 0",
        metadata,
    )
    assert s.entity == "contact"
    assert s.read_sql.startswith("SELECT c.contactid AS contactid, a.name AS jobtitle FROM")
    assert translate(s.read_sql, metadata).local_remainder is None


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM contact WHERE lastname = 'x'",
        "DELETE contacts WHERE lastname = 'x'",
        "DELETE c FROM contact c JOIN account a ON c.parentcustomerid = a.accountid "
        "WHERE a.name = 'x'",
    ],
)
def test_delete_reads_primary_ids(sql, metadata):
    s = parse_dml(sql, metadata)
    assert s.action == "delete" and s.entity == "contact" and s.columns == ["contactid"]
    translate(s.read_sql, metadata)


@pytest.mark.parametrize(
    ("sql", "error", "message"),
    [
        ("DELETE FROM contact", DmlGuardError, "DELETE without WHERE is blocked"),
        ("UPDATE contact SET lastname = 'x'", DmlGuardError, "UPDATE without WHERE"),
        ("UPDATE contact SET contactid = NULL WHERE lastname = 'x'", BindError, "primary id"),
        ("UPDATE contact SET nosuch = 1 WHERE lastname = 'x'", BindError, "Unknown column"),
        ("INSERT INTO contact VALUES ('x')", UnsupportedSqlError, "column list"),
        ("INSERT INTO contact (lastname) VALUES ('x', 'y')", BindError, "VALUES row"),
        ("INSERT INTO contact (lastname, firstname) SELECT name FROM account", BindError, "2"),
        ("SELECT 1", UnsupportedSqlError, "Not an INSERT"),
    ],
)
def test_dml_errors(sql, error, message, metadata):
    with pytest.raises(error, match=message):
        parse_dml(sql, metadata)


def test_is_dml():
    assert is_dml("delete from contact where lastname = 'x'")
    assert not is_dml("SELECT 1") and not is_dml("SELEC nonsense")
