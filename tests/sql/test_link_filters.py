"""Filtering link-entities (any, not any, all, not all, exists, in) in both directions, date
grouping, and the FetchXML checker's scope rules."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from d365tool.fetchpaging import make_cookie_pageable, needs_rewrite
from d365tool.sql import UnsupportedSqlError, fetchxml_entities, fetchxml_to_query, translate
from d365tool.ui.fetchcheck import check_fetch
from d365tool.ui.querytools import operator_specs


def reverse(xml: str, metadata):
    return fetchxml_to_query(xml, metadata)


def link_xml(link_type: str, body: str = "") -> str:
    return f"""<fetch><entity name="contact"><attribute name="fullname"/>
      <filter><link-entity name="account" from="primarycontactid" to="contactid"
        link-type="{link_type}">{body}</link-entity></filter></entity></fetch>"""


NAMED = '<filter><condition attribute="name" operator="eq" value="Contoso"/></filter>'
EXISTS = (
    "EXISTS (SELECT 1 FROM account AS account1 WHERE account1.primarycontactid = "
    "contact.contactid AND account1.name = 'Contoso')"
)


@pytest.mark.parametrize(
    ("link_type", "where"),
    [
        ("any", EXISTS),
        ("not all", EXISTS),
        ("not any", "NOT " + EXISTS),
        (
            "all",
            "EXISTS (SELECT 1 FROM account AS account1 WHERE account1.primarycontactid = "
            "contact.contactid) AND NOT " + EXISTS,
        ),
    ],
)
def test_filter_link_types_to_sql(link_type, where, metadata):
    sql = reverse(link_xml(link_type, NAMED), metadata).sql
    assert sql == f"SELECT contact.fullname FROM contact WHERE {where}" or sql == (
        f"SELECT contact.fullname FROM contact WHERE ({where})"
    )
    translate(sql, metadata)  # the SQL runs on the server again


def test_exists_and_in_links_under_the_entity(metadata):
    xml = """<fetch><entity name="contact"><attribute name="fullname"/>
      <link-entity name="account" from="primarycontactid" to="contactid" link-type="exists">
        <filter><condition attribute="statecode" operator="eq" value="1"/></filter>
      </link-entity>
      <link-entity name="incident" from="primarycontactid" to="contactid" link-type="in"/>
    </entity></fetch>"""
    sql = reverse(xml, metadata).sql
    assert "WHERE EXISTS (SELECT 1 FROM account AS account1 WHERE account1.primarycontactid" in sql
    assert sql.endswith(
        "AND contact.contactid IN (SELECT incident2.primarycontactid FROM incident AS incident2)"
    )
    q = translate(sql, metadata)
    assert q.fetchxml.count('link-type="any"') == 2


def test_filtering_link_errors_and_warnings(metadata):
    with pytest.raises(UnsupportedSqlError, match="needs a filter"):
        reverse(link_xml("all"), metadata)
    with pytest.raises(UnsupportedSqlError, match="inside a filter"):
        reverse(link_xml("outer"), metadata)
    r = reverse(link_xml("any", '<attribute name="name"/>' + NAMED), metadata)
    assert any("returns no columns" in w for w in r.warnings)


def test_cross_apply_link(metadata):
    xml = """<fetch><entity name="contact"><attribute name="fullname"/>
      <link-entity name="account" from="primarycontactid" to="contactid" alias="a"
        link-type="matchfirstrowusingcrossapply"><attribute name="name"/></link-entity>
    </entity></fetch>"""
    sql = reverse(xml, metadata).sql
    assert "CROSS APPLY (SELECT TOP 1 * FROM account AS a WHERE a.primarycontactid" in sql
    with pytest.raises(UnsupportedSqlError, match="APPLY"):
        translate(sql, metadata, allow_local=True)


def test_entityname_can_name_an_unaliased_link(metadata):
    xml = """<fetch><entity name="contact"><attribute name="fullname"/>
      <filter><condition entityname="account" attribute="accountid" operator="null"/></filter>
      <link-entity name="account" from="accountid" to="parentcustomerid" link-type="outer"/>
    </entity></fetch>"""
    sql = reverse(xml, metadata).sql
    assert sql.endswith("WHERE account1.accountid IS NULL")


@pytest.mark.parametrize(
    ("part", "sql_part", "warns"),
    [
        ("year", "YEAR(createdon)", False),
        ("month", "MONTH(createdon)", False),
        ("day", "DAY(createdon)", False),
        ("quarter", "DATEPART(quarter, createdon)", True),
        ("week", "DATEPART(week, createdon)", True),
    ],
)
def test_dategrouping_to_sql(part, sql_part, warns, metadata):
    xml = f"""<fetch aggregate="true"><entity name="account">
      <attribute name="createdon" alias="p" groupby="true" dategrouping="{part}"
        usertimezone="false"/>
      <attribute name="accountid" alias="n" aggregate="count"/></entity></fetch>"""
    r = reverse(xml, metadata)
    assert r.sql == f"SELECT {sql_part} AS p, COUNT(*) AS n FROM account GROUP BY {sql_part}"
    assert bool(r.warnings) == warns
    local = reverse(xml.replace(' usertimezone="false"', ""), metadata)
    assert any("time zone" in w for w in local.warnings)


def test_fiscal_dategrouping_has_no_sql(metadata):
    xml = """<fetch aggregate="true"><entity name="account">
      <attribute name="createdon" alias="p" groupby="true" dategrouping="fiscal-year"/>
      <attribute name="accountid" alias="n" aggregate="count"/></entity></fetch>"""
    with pytest.raises(UnsupportedSqlError, match="fiscal-year"):
        reverse(xml, metadata)


def test_group_by_date_part_round_trip(metadata):
    sql = "SELECT DAY(createdon) AS d, COUNT(*) AS n FROM account GROUP BY DAY(createdon)"
    q = translate(sql, metadata)
    attr = ET.fromstring(q.fetchxml).find("entity/attribute")
    assert attr is not None and attr.get("dategrouping") == "day"
    assert attr.get("usertimezone") == "false"
    assert reverse(q.fetchxml, metadata).sql == sql
    with pytest.raises(Exception, match="GROUP BY"):
        translate("SELECT YEAR(createdon) AS y FROM account GROUP BY MONTH(createdon)", metadata)


def test_subquery_label_condition_and_aliased_in_column(metadata):
    q = translate(
        "SELECT fullname FROM contact WHERE contactid IN "
        "(SELECT i.primarycontactid AS who FROM incident i WHERE i.prioritycodename = 'High')",
        metadata,
    )
    link = ET.fromstring(q.fetchxml).find("entity/filter/link-entity")
    assert link is not None and link.get("link-type") == "any"
    cond = link.find("filter/condition")
    assert cond is not None and cond.get("value") == "1"


def test_not_in_needs_columns_that_are_never_null(metadata):
    ok = translate(
        "SELECT fullname FROM contact WHERE contactid NOT IN "
        "(SELECT i.primarycontactid FROM incident i WHERE i.primarycontactid IS NOT NULL)",
        metadata,
    )
    assert 'link-type="not any"' in ok.fetchxml
    with pytest.raises(UnsupportedSqlError, match="may be NULL"):
        translate(
            "SELECT fullname FROM contact WHERE parentcustomerid NOT IN "
            "(SELECT accountid FROM account)",
            metadata,
        )


def test_filtering_links_keep_cookie_paging(metadata):
    q = translate(
        "SELECT c.fullname FROM contact c WHERE EXISTS "
        "(SELECT 1 FROM account a WHERE a.primarycontactid = c.contactid) ORDER BY c.fullname",
        metadata,
        page_size=100,
    )
    root = ET.fromstring(q.fetchxml)
    assert root.get("count") == "100" and not needs_rewrite(root)


def test_cookie_paging_rewrite_leaves_filtering_links_unaliased():
    root = ET.fromstring(
        """<fetch><entity name="contact"><attribute name="fullname"/>
      <filter><link-entity name="account" from="primarycontactid" to="contactid"
        link-type="any"/></filter>
      <link-entity name="account" from="accountid" to="parentcustomerid" link-type="outer">
        <attribute name="name"/><order attribute="name"/></link-entity>
    </entity></fetch>"""
    )
    assert needs_rewrite(root)
    make_cookie_pageable(root, "contactid")
    semi = root.find("entity/filter/link-entity")
    joined = root.find("entity/link-entity")
    assert semi is not None and semi.get("alias") is None
    assert joined is not None and joined.get("alias") == "account"


SURCHARGE = """<fetch><entity name="contoso_subscription"><all-attributes/>
  <link-entity name="contoso_subscriptionline" from="contoso_subscription"
    to="contoso_subscriptionid" link-type="any" alias="l">
    <filter>
      <condition attribute="statecode" operator="eq" value="0"/>
      <link-entity name="product" from="productid" to="contoso_product" link-type="any" alias="p">
        <filter><condition attribute="name" operator="like" value="%surcharge%"/></filter>
      </link-entity>
    </filter>
  </link-entity>
</entity></fetch>"""


def checks(xml: str, metadata):
    metas = {n: metadata.get_entity(n) for n in fetchxml_entities(xml)}
    return check_fetch(xml, metas, operator_specs())


def test_checker_condition_scope_inside_link_filters(metadata):
    assert checks(SURCHARGE, metadata).errors == []
    bad = SURCHARGE.replace(
        '<condition attribute="statecode"', '<condition attribute="contoso_name"'
    ).replace(
        'value="%surcharge%"',
        'value="%surcharge%"/><condition attribute="contoso_unitprice" operator="null"',
    )
    res = checks(bad, metadata)
    assert "condition: 'product' has no column 'contoso_unitprice'" in res.errors
    outside = SURCHARGE.replace(
        "<all-attributes/>",
        '<all-attributes/><filter><condition entityname="p" attribute="name" '
        'operator="null"/></filter>',
    )
    res = checks(outside, metadata)
    assert any("only filters" in e for e in res.errors)
    path = next(f.path for f in res.findings if "only filters" in f.message)
    assert path == "0.1.0"


def test_checker_link_types_in_filters(metadata):
    res = checks(link_xml("outer", NAMED), metadata)
    assert any("needs link-type any, not any, all or not all" in e for e in res.errors)
    res = checks(link_xml("any", '<attribute name="name"/>' + NAMED), metadata)
    assert any("returns no columns" in w for w in res.warnings)
    res = checks(link_xml("exists", NAMED).replace("<filter><link", "<filter><link"), metadata)
    assert any("not 'exists'" in e for e in res.errors)


def test_checker_operator_rules(metadata):
    xml = """<fetch><entity name="contact"><attribute name="fullname"/>
      <filter>
        <condition attribute="birthdate" operator="last-x-hours" value="3"/>
        <condition attribute="firstname" operator="like" valueof="lastname"/>
        <condition attribute="firstname" operator="eq" valueof="zz.name"/>
        <condition attribute="ownerid" operator="eq-userid"/>
        <condition attribute="createdon" operator="last-x-days" value="7"/>
      </filter></entity></fetch>"""
    errors = checks(xml, metadata).errors
    assert "condition birthdate: 'last-x-hours' can't be used on a date-only column" in errors
    assert any("valueof only works with" in e for e in errors)
    assert any("unknown alias 'zz'" in e for e in errors)
    assert len(errors) == 3
