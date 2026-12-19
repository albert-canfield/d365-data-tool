"""Number precision of Dataverse columns, number ranges and the read-back comparison."""

from __future__ import annotations

import httpx
import pytest
import respx

from d365tool.metadata.cache import parse_entity
from d365tool.metadata.models import AttributeMeta, EntityMeta
from d365tool.write import precision as P
from d365tool.write.coerce import CoercionError, coerce
from d365tool.write.readback import differences

from .conftest import BASE


def money(source: int | None, places: int | None = 2, **kw) -> AttributeMeta:
    return AttributeMeta(
        logical_name="price",
        attribute_type="Money",
        precision=places,
        precision_source=source,
        **kw,
    )


ORG = P.OrgPrecision(pricing=4, currency=2)


def test_field_decimals_follow_the_precision_source():
    assert P.field_decimals(money(0, 3), ORG) == 3
    assert P.field_decimals(money(1, 3), ORG) == 4
    assert P.field_decimals(money(2, 3), ORG) == 2
    dec = AttributeMeta(logical_name="rate", attribute_type="Decimal", precision=5)
    dbl = AttributeMeta(logical_name="ratio", attribute_type="Double", precision=1)
    assert P.field_decimals(dec) == 5 and P.field_decimals(dbl) == 1


def test_unknown_decimals_are_not_guessed():
    assert P.field_decimals(money(None, 2), ORG) is None
    assert P.field_decimals(money(0, None), ORG) is None
    assert P.field_decimals(money(1), P.OrgPrecision()) is None
    assert P.field_decimals(money(2)) is None
    whole = AttributeMeta(logical_name="n", attribute_type="Integer")
    assert P.field_decimals(whole, ORG) is None
    assert P.field_decimals(AttributeMeta(logical_name="d", attribute_type="Decimal")) is None


def test_stored_value_rounds_half_up():
    assert P.stored(2.226, 2) == 2.23
    assert P.stored(2.225, 2) == 2.23
    assert P.stored(-2.225, 2) == -2.23
    assert P.stored(0.1 + 0.2, 2) == 0.3
    assert P.stored(7.5, 0) == 8 and isinstance(P.stored(7.5, 0), int)
    assert P.places(2.50) == 1 and P.places(100) == 0 and P.places("2.2260") == 3
    assert P.same_number(100, 100.0) and not P.same_number(2.226, 2.23)


def test_scan_apply_and_stored_values():
    records = [
        {"row": 1, "op": "update", "body": {"price": 2.226, "name": "A"}},
        {"row": 2, "op": "update", "body": {"price": 2.23}},
        {"row": 3, "op": "update", "body": {"price": None}},
        {"row": 4, "op": "delete"},
    ]
    found = P.scan(records, {"price": 2})
    assert found == [[1, "price", 2.226, 2.23]]
    data = {"records": records}
    P.apply(data, found, "warn")
    assert records[0]["body"]["price"] == 2.226
    assert P.stored_values(data) == {1: {"price": (2.226, 2.23, "warn")}}
    data = {"records": [dict(r, body=dict(r.get("body") or {})) for r in records]}
    P.apply(data, found, "round")
    assert data["records"][0]["body"]["price"] == 2.23
    # Scanning the rounded records again finds nothing, and the entry is kept.
    P.apply(data, P.scan(data["records"], {"price": 2}), "round")
    assert data[P.PRECISION_KEY] == [[1, "price", 2.226, 2.23, "round"]]


def test_messages_name_the_field_the_rows_and_an_example():
    f = P.Finding(attribute="tsg_unitprice", decimals=2, rows=119, examples=[(2.226, 2.23)])
    assert P.stop_message([f]).startswith(
        "tsg_unitprice keeps 2 decimals in this environment; 119 rows have more (2.226 would "
        "be stored as 2.23). Round the values in the job, or change the field's precision in "
        "Dynamics"
    )
    assert "written as they are" in P.warn_message(f)
    assert "rounded half up to 2 decimals before writing" in P.round_message(f)


@respx.mock
async def test_org_precision_is_read_and_unknown_on_failure(client):
    route = respx.get(BASE + "organizations").mock(
        return_value=httpx.Response(
            200, json={"value": [{"pricingdecimalprecision": 3, "currencydecimalprecision": 2}]}
        )
    )
    org = await P.read_org_precision(client)
    assert org == P.OrgPrecision(pricing=3, currency=2)
    assert route.calls[0].request.url.params["$select"] == (
        "pricingdecimalprecision,currencydecimalprecision"
    )
    route.mock(return_value=httpx.Response(403, json={"error": {"message": "no"}}))
    assert await P.read_org_precision(client) == P.OrgPrecision()


def test_metadata_keeps_precision_and_range():
    core = {
        "LogicalName": "x_line",
        "EntitySetName": "x_lines",
        "PrimaryIdAttribute": "x_lineid",
        "Attributes": [
            {"LogicalName": "x_lineid", "AttributeType": "Uniqueidentifier"},
            {"LogicalName": "x_price", "AttributeType": "Money"},
            {"LogicalName": "x_qty", "AttributeType": "Integer"},
        ],
    }
    numbers = [
        {
            "LogicalName": "x_price",
            "Precision": 2,
            "PrecisionSource": 2,
            "MinValue": -922337203685477.0,
            "MaxValue": 922337203685477.0,
        },
        {"LogicalName": "x_qty", "MinValue": 0, "MaxValue": 1000},
    ]
    meta = parse_entity(core, number_attrs=numbers)
    price, qty = meta.attribute("x_price"), meta.attribute("x_qty")
    assert (price.precision, price.precision_source) == (2, 2)
    assert price.max_value == 922337203685477.0
    assert (qty.min_value, qty.max_value, qty.precision) == (0.0, 1000.0, None)
    assert meta.numeric_details
    assert not parse_entity(core).numeric_details


def test_numbers_outside_the_range_are_invalid():
    qty = AttributeMeta(logical_name="x_qty", attribute_type="Integer", min_value=0, max_value=10)
    assert coerce(qty, "10") == 10
    with pytest.raises(CoercionError) as e:
        coerce(qty, "11")
    assert e.value.code == "OUT_OF_RANGE"
    assert e.value.message == "x_qty: 11 is outside the allowed range 0 to 10"
    assert coerce(money(0, 2, max_value=100.0), "99.5") == 99.5
    with pytest.raises(CoercionError):
        coerce(money(0, 2, min_value=0.0), -1)
    assert coerce(money(0, 2), 10**12) == 10**12


def _entity() -> EntityMeta:
    attrs = [
        AttributeMeta(logical_name="x_lineid", attribute_type="Uniqueidentifier"),
        money(0, 2),
        AttributeMeta(logical_name="name", attribute_type="String"),
        AttributeMeta(
            logical_name="x_doc", attribute_type="Virtual", attribute_type_name="FileType"
        ),
        AttributeMeta(logical_name="x_parent", attribute_type="Lookup", targets=["account"]),
    ]
    return EntityMeta(
        logical_name="x_line",
        entity_set_name="x_lines",
        primary_id_attribute="x_lineid",
        attributes={a.logical_name: a for a in attrs},
    )


def test_read_back_compares_numbers_exactly_unless_rounding_was_allowed():
    cols = {k: a for k, a in _entity().attributes.items()}
    sent = {"price": 2.226, "name": "A", "x_doc": "a.pdf", "x_parent": "accounts(AA)"}
    stored = {"price": 2.23, "name": "A", "_x_parent_value": "aa"}
    assert differences(cols, sent, stored) == [("price", 2.226, 2.23)]
    assert differences(cols, sent, stored, expected={"price": 2.23}) == []
    assert differences(cols, {"price": 100}, {"price": 100.0}) == []
    assert differences(cols, {"name": "B"}, {"name": "A"}) == [("name", "B", "A")]
    assert differences(cols, {"name": ""}, {}) == []
