"""FetchXML → SQL: every golden case is stable through SQL → FetchXML → SQL → FetchXML."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fetchxml_compare import canonical

from d365tool.sql import (
    SqlParseError,
    UnsupportedSqlError,
    fetchxml_entities,
    fetchxml_to_query,
    fetchxml_to_sql,
    translate,
)

GOLDEN = Path(__file__).parent / "golden"
CASES = [
    p for p in sorted(GOLDEN.glob("*.yaml")) if "dml" not in yaml.safe_load(p.read_text("utf-8"))
]


@pytest.mark.parametrize("path", CASES, ids=[p.stem for p in CASES])
def test_round_trip_is_stable(path: Path, metadata):
    case = yaml.safe_load(path.read_text(encoding="utf-8"))
    first = translate(case["sql"], metadata, page_size=case.get("page_size"))
    back = fetchxml_to_query(first.fetchxml, metadata)
    second = translate(back.sql, metadata, page_size=back.page_size)
    assert canonical(second.fetchxml) == canonical(first.fetchxml), back.sql
    again = fetchxml_to_query(second.fetchxml, metadata)
    assert again.sql == back.sql
    assert canonical(translate(again.sql, metadata).fetchxml) == canonical(
        translate(back.sql, metadata).fetchxml
    )


def test_reverse_shapes(metadata):
    xml = """
    <fetch top="5" distinct="true">
      <entity name="contact">
        <attribute name="fullname"/>
        <attribute name="emailaddress1" alias="email"/>
        <order attribute="fullname" descending="true"/>
        <filter type="or">
          <condition attribute="lastname" operator="begins-with" value="Mc"/>
          <filter>
            <condition attribute="statecode" operator="eq" value="0"/>
            <condition attribute="numberofchildren" operator="in">
              <value>1</value><value>2</value>
            </condition>
          </filter>
        </filter>
      </entity>
    </fetch>"""
    sql = fetchxml_to_sql(xml, metadata)
    assert sql == (
        "SELECT DISTINCT TOP 5 fullname, emailaddress1 AS email FROM contact "
        "WHERE lastname LIKE 'Mc%' OR (statecode = 0 AND numberofchildren IN (1, 2)) "
        "ORDER BY fullname DESC"
    )
    translate(sql, metadata)


def test_reverse_links_aggregates_and_page_size(metadata):
    xml = """
    <fetch aggregate="true" count="50">
      <entity name="opportunity">
        <attribute name="estimatedvalue" alias="total" aggregate="sum"/>
        <link-entity name="account" from="accountid" to="parentaccountid" link-type="outer">
          <attribute name="name" alias="account" groupby="true"/>
          <filter><condition attribute="statecode" operator="eq" value="0"/></filter>
        </link-entity>
      </entity>
    </fetch>"""
    r = fetchxml_to_query(xml, metadata)
    assert r.page_size == 50
    assert r.sql == (
        "SELECT SUM(opportunity.estimatedvalue) AS total, account1.name AS account "
        "FROM opportunity LEFT JOIN account AS account1 ON account1.accountid = "
        "opportunity.parentaccountid AND account1.statecode = 0 GROUP BY account1.name"
    )
    assert fetchxml_entities(xml) == ["account", "opportunity"]


def test_reverse_valueof_and_entityname(metadata):
    xml = """
    <fetch>
      <entity name="contact">
        <attribute name="fullname"/>
        <filter>
          <condition attribute="firstname" operator="ne" valueof="lastname"/>
          <condition entityname="a" attribute="accountid" operator="null"/>
        </filter>
        <link-entity name="account" from="accountid" to="parentcustomerid" alias="a"
                     link-type="outer"/>
      </entity>
    </fetch>"""
    sql = fetchxml_to_sql(xml, metadata)
    assert "contact.firstname <> contact.lastname AND a.accountid IS NULL" in sql
    assert canonical(translate(sql, metadata).fetchxml) == canonical(xml)


@pytest.mark.parametrize(
    ("xml", "error", "message"),
    [
        ("<fetch><entity", SqlParseError, "Could not parse"),
        ("<query/>", SqlParseError, "<fetch>"),
        (
            "<fetch><entity name='contact'><filter><condition attribute='createdon' "
            "operator='last-x-days' value='3'/></filter></entity></fetch>",
            UnsupportedSqlError,
            "last-x-days",
        ),
        (
            "<fetch><entity name='contact'><filter><condition entityname='zz' "
            "attribute='name' operator='null'/></filter></entity></fetch>",
            SqlParseError,
            "Unknown entityname",
        ),
    ],
)
def test_reverse_errors(xml, error, message, metadata):
    with pytest.raises(error, match=message):
        fetchxml_to_sql(xml, metadata)
