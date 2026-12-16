from __future__ import annotations

import pytest
from fetchxml_compare import canonical

from d365tool.metadata.models import AttributeMeta, EntityMeta, InMemoryMetadata, OptionMeta
from d365tool.sql import (
    BindError,
    SqlParseError,
    SqlTranslationError,
    UnsupportedSqlError,
    explain,
    translate,
)

GUID = "11111111-2222-3333-4444-555555555555"


@pytest.mark.parametrize(
    ("sql", "error", "message"),
    [
        ("SELECT name FROM acount", BindError, "Unknown table 'acount'"),
        ("SELECT fulname FROM contact", BindError, "Did you mean: fullname"),
        ("SELECT c.emailadress1 FROM contact c", BindError, "emailaddress1"),
        ("SELECT x.name FROM account a", BindError, "Unknown table or alias 'x'"),
        (
            "SELECT createdon FROM contact c JOIN account a ON c.parentcustomerid = a.accountid",
            BindError,
            "Ambiguous column 'createdon'",
        ),
        ("SELECT secretnotes FROM contact", BindError, "not readable"),
        (
            "SELECT fullname FROM contact WHERE statuscode = 'Activ'",
            BindError,
            "Did you mean 'Active'",
        ),
        (
            "SELECT name FROM account WHERE industrycode = 'Mining'",
            BindError,
            "Valid labels: Accounting (1)",
        ),
        (
            "SELECT fullname FROM contact WHERE parentcustomerid = 'abc'",
            BindError,
            "expects a GUID",
        ),
        ("SELECT fullname FROM contact WHERE numberofchildren = 'many'", BindError, "an integer"),
        ("SELECT fullname FROM contact WHERE createdon > 'yesterday'", BindError, "ISO date"),
        ("SELECT fullname FROM contact WHERE donotemail = 'maybe'", BindError, "boolean"),
        ("SELECT fullname FROM contact WHERE emailaddress1 = NULL", BindError, "IS NULL"),
        ("SELECT fullname FROM contact WHERE lastname IN ('a', NULL)", BindError, "IS NULL"),
        ("SELECT fullname FROM contact WHERE statecode LIKE 'A%'", BindError, "text columns"),
        ("SELECT SUM(lastname) FROM contact", BindError, "SUM is not supported on String"),
        ("SELECT lastname, COUNT(*) FROM contact", BindError, "must appear in GROUP BY"),
        ("SELECT *, COUNT(*) FROM contact", BindError, "SELECT *"),
        ("SELECT fullname FROM contact ORDER BY 3", BindError, "out of range"),
        (
            "SELECT fullname FROM contact c JOIN account c ON c.parentcustomerid = c.accountid",
            BindError,
            "used twice",
        ),
        ("SELECT name FROM sales.account", BindError, "schema"),
        ("SELECT TOP 5 PERCENT fullname FROM contact", UnsupportedSqlError, "PERCENT"),
        (
            "SELECT fullname FROM contact ORDER BY fullname OFFSET 5 ROWS",
            UnsupportedSqlError,
            "OFFSET",
        ),
        (
            "SELECT statecode, COUNT(*) FROM contact GROUP BY statecode HAVING COUNT(*) > 1",
            UnsupportedSqlError,
            "HAVING",
        ),
        (
            "SELECT fullname FROM contact "
            "WHERE parentcustomerid IN (SELECT MAX(accountid) FROM account)",
            UnsupportedSqlError,
            "Aggregates in the subquery",
        ),
        (
            "SELECT fullname FROM contact "
            "WHERE parentcustomerid NOT IN (SELECT accountid FROM account)",
            UnsupportedSqlError,
            "may be NULL",
        ),
        (
            "SELECT fullname FROM contact c "
            "WHERE EXISTS (SELECT 1 FROM account a WHERE a.statecode = 0)",
            UnsupportedSqlError,
            "EXISTS without",
        ),
        (
            "SELECT fullname FROM contact c WHERE EXISTS (SELECT 1 FROM account a "
            "WHERE a.primarycontactid = c.contactid AND a.name = c.lastname)",
            UnsupportedSqlError,
            "outer reference",
        ),
        (
            "SELECT fullname FROM contact c WHERE EXISTS (SELECT 1 FROM account a WHERE "
            "a.primarycontactid = c.contactid AND EXISTS (SELECT 1 FROM incident i WHERE "
            "i.customerid = a.accountid AND i.primarycontactid = c.contactid))",
            UnsupportedSqlError,
            "outer reference",
        ),
        (
            "SELECT o.name FROM opportunity o LEFT JOIN account a ON o.parentaccountid = "
            "a.accountid WHERE EXISTS (SELECT 1 FROM incident i WHERE i.customerid = a.accountid)",
            UnsupportedSqlError,
            "correlated with 'a'",
        ),
        (
            "SELECT name FROM account UNION SELECT fullname FROM contact",
            UnsupportedSqlError,
            "UNION",
        ),
        ("WITH x AS (SELECT name FROM account) SELECT name FROM x", UnsupportedSqlError, "WITH"),
        (
            "SELECT a.name FROM contact c RIGHT JOIN account a ON c.parentcustomerid = a.accountid",
            UnsupportedSqlError,
            "RIGHT",
        ),
        ("SELECT a.name FROM contact c CROSS JOIN account a", UnsupportedSqlError, "CROSS"),
        (
            "SELECT a.name FROM contact c JOIN account a ON a.statecode = 0",
            UnsupportedSqlError,
            "must compare a column",
        ),
        (
            "SELECT a.name FROM contact c JOIN account a ON c.parentcustomerid = a.accountid "
            "AND c.statecode = 0",
            UnsupportedSqlError,
            "may only reference the joined table",
        ),
        (
            "SELECT c.fullname FROM contact c JOIN account a ON c.parentcustomerid = a.accountid "
            "WHERE c.lastname = a.name",
            UnsupportedSqlError,
            "different tables",
        ),
        (
            "SELECT fullname FROM contact WHERE lastname = numberofchildren",
            UnsupportedSqlError,
            "Comparing String with Integer",
        ),
        ("SELECT UPPER(fullname) FROM contact", UnsupportedSqlError, "local evaluation"),
        ("SELECT fullname, numberofchildren + 1 FROM contact", UnsupportedSqlError, "local"),
        ("SELECT ROW_NUMBER() OVER (ORDER BY fullname) FROM contact", UnsupportedSqlError, "local"),
        (
            "SELECT fullname FROM contact WHERE UPPER(lastname) = 'X'",
            UnsupportedSqlError,
            "must compare a column",
        ),
        (
            "SELECT fullname FROM contact WHERE interests = 1",
            UnsupportedSqlError,
            "MultiSelectPicklist",
        ),
        ("SELECT SUM(DISTINCT revenue) FROM account", UnsupportedSqlError, "DISTINCT"),
        (
            "SELECT fullname FROM (SELECT fullname FROM contact) x",
            UnsupportedSqlError,
            "Subqueries",
        ),
        ("DELETE FROM contact", UnsupportedSqlError, "Only SELECT"),
        ("SELECT 1; SELECT 2", UnsupportedSqlError, "one SQL statement"),
        ("SELECT FROM WHERE", SqlParseError, "Could not parse"),
    ],
)
def test_errors(sql, error, message, metadata):
    with pytest.raises(error) as info:
        translate(sql, metadata)
    assert message in str(info.value)
    assert isinstance(info.value, SqlTranslationError)


def test_ambiguous_option_label():
    attr = AttributeMeta(
        logical_name="statuscode",
        attribute_type="Status",
        options=[OptionMeta(value=1, label="Open"), OptionMeta(value=7, label="open")],
    )
    md = InMemoryMetadata(
        [
            EntityMeta(
                logical_name="incident",
                entity_set_name="incidents",
                primary_id_attribute="incidentid",
                attributes={"statuscode": attr},
            )
        ]
    )
    with pytest.raises(BindError, match="ambiguous"):
        translate("SELECT statuscode FROM incident WHERE statuscode = 'OPEN'", md)


def test_page_size_ignored_with_top(metadata):
    q = translate("SELECT TOP 10 fullname FROM contact", metadata, page_size=100)
    assert canonical(q.fetchxml) == canonical(
        "<fetch top='10'><entity name='contact'><attribute name='fullname'/></entity></fetch>"
    )
    assert q.top == 10 and q.page_size == 100


def test_page_size_validated(metadata):
    with pytest.raises(ValueError):
        translate("SELECT fullname FROM contact", metadata, page_size=0)


def test_result_shape(metadata):
    q = translate(
        "SELECT c.fullname AS name, a.name AS account, a.primarycontactid, c.ownerid "
        "FROM contact c LEFT JOIN account a ON c.parentcustomerid = a.accountid",
        metadata,
    )
    assert q.entity == "contact" and q.entity_set == "contacts"
    assert q.local_remainder is None
    assert q.odata_params == {
        "$select": "fullname,_ownerid_value",
        "$expand": "parentcustomerid_account($select=name,_primarycontactid_value)",
    }
    cols = {c.name: c for c in q.columns}
    assert cols["name"].source == "contact.fullname"
    assert cols["account"].source == "a.name"
    assert cols["account"].fetch_key == "a.name"
    assert cols["account"].odata_path == ["parentcustomerid_account", "name"]
    assert cols["primarycontactid"].odata_path == [
        "parentcustomerid_account",
        "_primarycontactid_value",
    ]
    assert cols["ownerid"].fetch_key == "_ownerid_value"
    assert cols["ownerid"].attribute_type == "Owner"


def test_duplicate_output_names_are_qualified(metadata):
    q = translate(
        "SELECT c.fullname, u.fullname FROM contact c "
        "JOIN systemuser u ON c.owninguser = u.systemuserid",
        metadata,
    )
    assert [c.name for c in q.columns] == ["fullname", "u.fullname"]
    assert [c.fetch_key for c in q.columns] == ["fullname", "u.fullname"]


def test_star_columns_skip_unreadable_and_virtual(metadata):
    q = translate("SELECT * FROM contact", metadata)
    names = [c.name for c in q.columns]
    assert "fullname" in names and "parentcustomerid" in names
    assert "secretnotes" not in names and "fullname_virtual" not in names
    assert next(c for c in q.columns if c.name == "parentcustomerid").fetch_key == (
        "_parentcustomerid_value"
    )


def test_aggregate_columns(metadata):
    q = translate(
        "SELECT ownerid AS owner, COUNT(*), COUNT(DISTINCT customerid) AS customers "
        "FROM opportunity GROUP BY ownerid",
        metadata,
    )
    assert [(c.name, c.fetch_key, c.aggregate) for c in q.columns] == [
        ("owner", "owner", None),
        ("count", "count", "count"),
        ("customers", "customers", "countdistinct"),
    ]
    assert q.columns[0].odata_path == ["_ownerid_value"]
    assert q.columns[2].odata_path == ["customers"]
    assert q.aggregate


def test_odata_unavailable_reason(metadata):
    q = translate("SELECT fullname FROM contact WHERE lastname LIKE 'a_c'", metadata)
    assert q.odata is None and q.odata_params is None
    assert "wildcards" in (q.odata_unavailable or "")


def test_odata_url_escapes_reserved_characters(metadata):
    q = translate("SELECT name FROM account WHERE name = 'A&B #1 + 100%'", metadata)
    assert q.odata_params == {"$select": "name", "$filter": "name eq 'A&B #1 + 100%'"}
    assert q.odata == "accounts?$select=name&$filter=name eq 'A%26B %231 %2B 100%25'"


def test_explain(metadata):
    text = explain(
        "SELECT c.fullname, a.name FROM contact c JOIN account a "
        "ON c.parentcustomerid = a.accountid ORDER BY a.name, c.fullname",
        metadata,
    )
    assert "FetchXML:" in text and "<link-entity" in text
    assert "not expressible: OData cannot order by columns of a joined table" in text
    assert "name <- a.name  [a.name]" in text

    text = explain("SELECT name FROM accounts WHERE name LIKE 'Mc%'", metadata)
    assert "accounts?$select=name&$filter=startswith(name,'Mc')" in text
    assert "Warnings:" in text and "entity set name" in text


def test_canonical_is_formatting_insensitive_but_not_semantics_blind():
    a = (
        "<fetch><entity name='contact'><attribute name='fullname'/><filter type='and'>"
        "<condition attribute='statecode' operator='eq' value='0'/></filter></entity></fetch>"
    )
    b = """<fetch>
      <entity name="contact">
        <filter><condition value="0" operator="eq" attribute="statecode" /></filter>
        <attribute name="fullname" />
      </entity>
    </fetch>"""
    assert canonical(a) == canonical(b)
    assert canonical(a) != canonical(a.replace("'eq'", "'ne'"))
    assert canonical(a) != canonical(a.replace("<fetch>", "<fetch top='5'>"))
