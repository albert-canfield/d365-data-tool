"""INNER JOINs (and LEFT JOIN anti-joins) inside EXISTS / NOT EXISTS / IN subqueries.

A join along a relationship becomes a link-entity nested in the subquery's `any` / `not any`
link, which is the FetchXML of the equivalent nested-EXISTS query. The equivalence is checked
three ways: the FetchXML of both forms is the same, SQLite returns the same rows for both SQL
forms, and a small FetchXML evaluator returns those rows too, over many random data sets.
"""

from __future__ import annotations

import random
import re
import sqlite3
import xml.etree.ElementTree as ET

import pytest
from fetchxml_compare import canonical

from d365tool.sql import UnsupportedSqlError, explain, fetchxml_to_query, translate

S = "SELECT s.contoso_subscriptionid FROM contoso_subscription s WHERE "
CORR = "l.contoso_subscription = s.contoso_subscriptionid"
SURCHARGE = "EXISTS (SELECT 1 FROM product p WHERE p.productid = l.contoso_product AND {})"

# (JOIN form, the nested-EXISTS form it must equal)
PAIRS = {
    "exists": (
        S + "s.statecode = 0 AND EXISTS (SELECT 1 FROM contoso_subscriptionline l "
        f"JOIN product p ON l.contoso_product = p.productid WHERE {CORR} AND l.statecode = 0 "
        "AND l.contoso_unitprice = 0.12 AND p.name LIKE '%surcharge%')",
        S + "s.statecode = 0 AND EXISTS (SELECT 1 FROM contoso_subscriptionline l "
        f"WHERE {CORR} AND l.statecode = 0 AND l.contoso_unitprice = 0.12 AND "
        + SURCHARGE.format("p.name LIKE '%surcharge%'")
        + ")",
    ),
    "not_exists": (
        S + "NOT EXISTS (SELECT 1 FROM contoso_subscriptionline l JOIN product p "
        f"ON p.productid = l.contoso_product WHERE {CORR} AND l.statecode = 0 "
        "AND p.name LIKE '%surcharge%')",
        S + f"NOT EXISTS (SELECT 1 FROM contoso_subscriptionline l WHERE {CORR} "
        "AND l.statecode = 0 AND " + SURCHARGE.format("p.name LIKE '%surcharge%'") + ")",
    ),
    "in": (
        S + "s.contoso_subscriptionid IN (SELECT l.contoso_subscription FROM "
        "contoso_subscriptionline l JOIN product p ON l.contoso_product = p.productid "
        "WHERE p.statecode = 0)",
        S
        + f"EXISTS (SELECT 1 FROM contoso_subscriptionline l WHERE {CORR} AND "
        + SURCHARGE.format("p.statecode = 0")
        + ")",
    ),
    "correlated_on_joined_table": (
        S + "EXISTS (SELECT 1 FROM product p JOIN contoso_subscriptionline l "
        f"ON l.contoso_product = p.productid WHERE {CORR} AND p.name LIKE '%surcharge%' "
        "AND l.statecode = 0)",
        S + f"EXISTS (SELECT 1 FROM contoso_subscriptionline l WHERE {CORR} AND l.statecode = 0 "
        "AND " + SURCHARGE.format("p.name LIKE '%surcharge%'") + ")",
    ),
    "chain": (
        S + "NOT EXISTS (SELECT 1 FROM contoso_subscriptionline l JOIN product p "
        "ON l.contoso_product = p.productid JOIN product pp ON p.parentproductid = pp.productid "
        f"WHERE {CORR} AND p.statecode = 0 AND pp.name LIKE '%surcharge%')",
        S + f"NOT EXISTS (SELECT 1 FROM contoso_subscriptionline l WHERE {CORR} AND "
        "EXISTS (SELECT 1 FROM product p WHERE p.productid = l.contoso_product "
        "AND p.statecode = 0 AND EXISTS (SELECT 1 FROM product pp "
        "WHERE pp.productid = p.parentproductid AND pp.name LIKE '%surcharge%')))",
    ),
    "on_conditions": (
        S + "EXISTS (SELECT 1 FROM contoso_subscriptionline l JOIN product p "
        "ON l.contoso_product = p.productid AND p.statecode = 0 AND l.statecode = 0 "
        f"WHERE {CORR})",
        S + f"EXISTS (SELECT 1 FROM contoso_subscriptionline l WHERE {CORR} "
        "AND l.statecode = 0 AND " + SURCHARGE.format("p.statecode = 0") + ")",
    ),
    "left_join_anti": (
        S + "EXISTS (SELECT 1 FROM contoso_subscriptionline l LEFT JOIN product p "
        "ON l.contoso_product = p.productid AND p.statecode = 0 "
        f"WHERE {CORR} AND p.productid IS NULL)",
        S
        + f"EXISTS (SELECT 1 FROM contoso_subscriptionline l WHERE {CORR} AND NOT "
        + SURCHARGE.format("p.statecode = 0")
        + ")",
    ),
    "not_exists_left_join_anti": (
        S + "NOT EXISTS (SELECT 1 FROM contoso_subscriptionline l LEFT OUTER JOIN product p "
        f"ON p.productid = l.contoso_product WHERE {CORR} AND l.statecode = 0 "
        "AND p.productid IS NULL)",
        S + f"NOT EXISTS (SELECT 1 FROM contoso_subscriptionline l WHERE {CORR} "
        "AND l.statecode = 0 AND NOT EXISTS (SELECT 1 FROM product p "
        "WHERE p.productid = l.contoso_product))",
    ),
    "nested_exists_on_joined_table": (
        S + "EXISTS (SELECT 1 FROM contoso_subscriptionline l JOIN product p "
        f"ON l.contoso_product = p.productid WHERE {CORR} AND NOT EXISTS "
        "(SELECT 1 FROM product c WHERE c.parentproductid = p.productid))",
        S + f"EXISTS (SELECT 1 FROM contoso_subscriptionline l WHERE {CORR} AND EXISTS "
        "(SELECT 1 FROM product p WHERE p.productid = l.contoso_product AND NOT EXISTS "
        "(SELECT 1 FROM product c WHERE c.parentproductid = p.productid)))",
    ),
}


@pytest.mark.parametrize(("join", "nested"), PAIRS.values(), ids=PAIRS.keys())
def test_join_form_sends_the_nested_exists_fetchxml(join, nested, metadata):
    q = translate(join, metadata)
    assert q.local_remainder is None
    assert canonical(q.fetchxml) == canonical(translate(nested, metadata).fetchxml)


@pytest.mark.parametrize("join", [j for j, _ in PAIRS.values()], ids=PAIRS.keys())
def test_round_trip_gives_nested_exists(join, metadata):
    first = translate(join, metadata)
    back = fetchxml_to_query(first.fetchxml, metadata).sql
    assert " JOIN " not in back and "EXISTS" in back
    assert canonical(translate(back, metadata).fetchxml) == canonical(first.fetchxml)


def test_siblings_from_one_table(metadata):
    q = translate(
        "SELECT c.fullname FROM contact c WHERE EXISTS (SELECT 1 FROM incident i "
        "JOIN account a ON i.customerid = a.accountid "
        "JOIN systemuser u ON u.systemuserid = i.createdby "
        "WHERE i.primarycontactid = c.contactid AND a.statecode = 0)",
        metadata,
    )
    incident = ET.fromstring(q.fetchxml).find("entity/filter/link-entity")
    assert incident is not None and incident.get("link-type") == "any"
    links = incident.findall("filter/link-entity")
    assert [(n.get("name"), n.get("from"), n.get("to"), n.get("link-type")) for n in links] == [
        ("account", "accountid", "customerid", "any"),
        ("systemuser", "systemuserid", "createdby", "any"),
    ]


def test_not_in_with_an_inner_join_on_the_column_is_never_null(metadata):
    sql = (
        "SELECT p.name FROM product p WHERE p.productid NOT IN (SELECT l.contoso_product "
        "FROM contoso_subscriptionline l {} WHERE l.statecode = 1)"
    )
    joined = sql.format("JOIN product q ON q.productid = l.contoso_product")
    assert 'link-type="not any"' in translate(joined, metadata).fetchxml
    with pytest.raises(UnsupportedSqlError, match="may be NULL"):
        translate(
            sql.format(
                "JOIN contoso_subscription s ON s.contoso_subscriptionid = l.contoso_subscription"
            ),
            metadata,
        )


SUB = "SELECT s.contoso_name FROM contoso_subscription s WHERE EXISTS (SELECT 1 FROM "
LOCAL_CASES = {
    "left_join_filtered": (
        SUB + "contoso_subscriptionline l LEFT JOIN product p ON l.contoso_product = "
        f"p.productid WHERE {CORR} AND p.name LIKE '%surcharge%')",
        "on 'p', the LEFT JOIN table of a subquery",
    ),
    "left_join_unused": (
        SUB + "contoso_subscriptionline l LEFT JOIN product p ON l.contoso_product = "
        f"p.productid WHERE {CORR})",
        "without 'WHERE p.<key> IS NULL' (an anti-join)",
    ),
    "left_join_nullable_column": (
        SUB + "contoso_subscriptionline l LEFT JOIN product p ON l.contoso_product = "
        f"p.productid WHERE {CORR} AND p.productnumber IS NULL)",
        "only 'p.<key> IS NULL' (an anti-join) runs on the server",
    ),
    "left_join_on_preserved_table": (
        SUB + "contoso_subscriptionline l LEFT JOIN product p ON l.contoso_product = "
        f"p.productid AND l.statecode = 0 WHERE {CORR} AND p.productid IS NULL)",
        "The LEFT JOIN ON condition 'l.statecode = 0'",
    ),
    "left_join_correlated": (
        SUB + "product p LEFT JOIN contoso_subscriptionline l ON l.contoso_product = "
        f"p.productid WHERE {CORR})",
        "correlated through its LEFT JOIN table 'l'",
    ),
    "join_after_left_join": (
        SUB + "contoso_subscriptionline l LEFT JOIN product p ON l.contoso_product = "
        "p.productid JOIN product pp ON pp.productid = p.parentproductid "
        f"WHERE {CORR} AND p.productid IS NULL)",
        "joining further tables to its LEFT JOIN table 'p'",
    ),
    "right_join": (
        SUB + "contoso_subscriptionline l RIGHT JOIN product p ON l.contoso_product = "
        f"p.productid WHERE {CORR})",
        "RIGHT JOIN product AS p in a subquery needs local evaluation",
    ),
    "no_relationship": (
        SUB + f"contoso_subscriptionline l JOIN product p ON l.contoso_name = p.name WHERE {CORR})",
        "on columns with no relationship (l.contoso_name = p.name)",
    ),
    "condition_on_two_tables": (
        SUB + "contoso_subscriptionline l JOIN product p ON l.contoso_product = p.productid "
        f"WHERE {CORR} AND (l.statecode = 1 OR p.statecode = 1))",
        "uses more than one of its tables (l, p)",
    ),
    "second_join_condition": (
        SUB + "contoso_subscriptionline l JOIN product p ON l.contoso_product = p.productid "
        f"WHERE {CORR} AND l.contoso_name = p.name)",
        "Comparing columns of different tables",
    ),
    "join_without_on": (
        SUB + f"contoso_subscriptionline l CROSS JOIN product p WHERE {CORR})",
        "CROSS JOIN product AS p in a subquery",
    ),
}


@pytest.mark.parametrize(("sql", "reason"), LOCAL_CASES.values(), ids=LOCAL_CASES.keys())
def test_joins_that_stay_local_say_why(sql, reason, metadata):
    with pytest.raises(UnsupportedSqlError):
        translate(sql, metadata)
    plan = explain(sql, metadata)
    because = next(line for line in plan.splitlines() if line.startswith("Local because: "))
    assert reason in because


# -- semantics: SQLite on both SQL forms, and the FetchXML evaluated directly -------------

TABLES = {
    "contoso_subscription": ("contoso_subscriptionid", "contoso_name", "statecode"),
    "contoso_subscriptionline": (
        "contoso_subscriptionlineid",
        "contoso_subscription",
        "contoso_product",
        "statecode",
        "contoso_unitprice",
    ),
    "product": ("productid", "name", "productnumber", "parentproductid", "statecode"),
}


def _dataset(rng: random.Random) -> dict[str, list[dict]]:
    subs = [f"s{i}" for i in range(6)]
    products = [f"p{i}" for i in range(6)]
    data: dict[str, list[dict]] = {
        "contoso_subscription": [
            {"contoso_subscriptionid": s, "contoso_name": s, "statecode": rng.choice([0, 1])}
            for s in subs
        ],
        "product": [
            {
                "productid": p,
                "name": rng.choice(["Surcharge fee", "Fuel surcharge", "Milk", None]),
                "productnumber": rng.choice(["P-1", None]),
                "parentproductid": rng.choice([*products, None, "gone"]),
                "statecode": rng.choice([0, 1]),
            }
            for p in products
        ],
        "contoso_subscriptionline": [
            {
                "contoso_subscriptionlineid": f"l{i}",
                "contoso_subscription": rng.choice([*subs, None]),
                "contoso_product": rng.choice([*products, None, "gone"]),
                "statecode": rng.choice([0, 1]),
                "contoso_unitprice": rng.choice([0.12, 1.5, None]),
            }
            for i in range(rng.randint(0, 10))
        ],
    }
    return data


def _sqlite_ids(db: sqlite3.Connection, sql: str) -> set[str]:
    return {row[0] for row in db.execute(sql)}


def _load(data: dict[str, list[dict]]) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    for table, cols in TABLES.items():
        db.execute(f"CREATE TABLE {table} ({', '.join(cols)})")
        db.executemany(
            f"INSERT INTO {table} VALUES ({', '.join('?' for _ in cols)})",
            [tuple(row[c] for c in cols) for row in data[table]],
        )
    return db


def _matches(value, operator: str, text: str | None) -> bool:
    if operator == "null":
        return value is None
    if operator == "not-null":
        return value is not None
    if value is None:
        return False
    if operator == "like":
        pattern = re.escape(text or "").replace("%", ".*").replace("_", ".")
        return re.fullmatch(pattern, str(value), re.IGNORECASE | re.DOTALL) is not None
    target = float(text) if isinstance(value, int | float) else text  # type: ignore[arg-type]
    if operator == "eq":
        return value == target
    if operator == "ne":
        return value != target
    raise AssertionError(f"operator {operator} is not covered by the evaluator")


def _passes(row: dict, flt: ET.Element, data: dict[str, list[dict]]) -> bool:
    results = []
    for item in flt:
        if item.tag == "condition":
            assert item.get("entityname") is None
            results.append(
                _matches(row[item.get("attribute")], item.get("operator"), item.get("value"))
            )
        elif item.tag == "filter":
            results.append(_passes(row, item, data))
        elif item.tag == "link-entity":
            results.append(_link(row, item, data))
    return any(results) if flt.get("type") == "or" else all(results)


def _link(row: dict, link: ET.Element, data: dict[str, list[dict]]) -> bool:
    key = row[link.get("to")]
    flt = link.find("filter")
    found = key is not None and any(
        other[link.get("from")] == key and (flt is None or _passes(other, flt, data))
        for other in data[link.get("name")]
    )
    return found if link.get("link-type") == "any" else not found


def _fetch_ids(fetchxml: str, data: dict[str, list[dict]]) -> set[str]:
    entity = ET.fromstring(fetchxml).find("entity")
    assert entity is not None and entity.find("link-entity") is None
    flt = entity.find("filter")
    pk = f"{entity.get('name')}id"
    rows = data[entity.get("name")]
    return {r[pk] for r in rows if flt is None or _passes(r, flt, data)}


@pytest.mark.parametrize(("join", "nested"), PAIRS.values(), ids=PAIRS.keys())
def test_join_form_and_fetchxml_return_the_same_rows(join, nested, metadata):
    fetchxml = translate(join, metadata).fetchxml
    rng = random.Random(20261216)
    for _ in range(150):
        data = _dataset(rng)
        db = _load(data)
        expected = _sqlite_ids(db, join)
        assert _sqlite_ids(db, nested) == expected
        assert _fetch_ids(fetchxml, data) == expected
