"""A synthetic job shaped like an imported SSIS data-fix flow, with a fake Dataverse.

CSV of discrepancies -> split -> key-filtered lookup -> create a historical copy ->
upsert the old line (chained on SavedRecordId) -> re-point related coupons (when-filter) ->
backfill a GUID text column; and an alternate-key upsert whose failures go to an xlsx log.
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import httpx

from d365tool.metadata.models import (
    AlternateKeyMeta,
    AttributeMeta,
    EntityMeta,
    InMemoryMetadata,
    OptionMeta,
    RelationshipMeta,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from write.batchfake import BatchFake  # noqa: E402

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"


def gid(prefix: str, n: int) -> str:
    return f"{prefix * 8}-0000-0000-0000-{n:012d}"


L1, L2, L3 = gid("a", 1), gid("a", 2), gid("a", 3)
L_UNKNOWN = gid("a", 9)
P1 = gid("b", 1)
S1, S2, S3 = gid("c", 1), gid("c", 2), gid("c", 3)
PL = gid("d", 1)
STEP = gid("e", 1)
CP1, CP2, CP3 = gid("e", 1), gid("e", 2), gid("e", 3)


def _a(name: str, kind: str, **kw: Any) -> AttributeMeta:
    return AttributeMeta(logical_name=name, attribute_type=kind, **kw)


def _rel(entity: str, attr: str, target: str) -> RelationshipMeta:
    return RelationshipMeta(
        schema_name=f"{entity}_{attr}",
        referenced_entity=target,
        referenced_attribute=f"{target}id",
        referencing_entity=entity,
        referencing_attribute=attr,
        referencing_navigation_property=attr,
    )


STATE = [OptionMeta(value=0, label="Active"), OptionMeta(value=1, label="Inactive")]


def _simple(name: str, entity_set: str) -> EntityMeta:
    return EntityMeta(
        logical_name=name,
        entity_set_name=entity_set,
        primary_id_attribute=f"{name}id",
        attributes={
            f"{name}id": _a(f"{name}id", "Uniqueidentifier", is_primary_id=True),
            "name": _a("name", "String"),
        },
    )


def entities() -> list[EntityMeta]:
    line_attrs = [
        _a("x_lineid", "Uniqueidentifier", is_primary_id=True),
        _a("x_name", "String", max_length=100, is_primary_name=True),
        _a("x_product", "Lookup", targets=["product"]),
        _a("x_subscription", "Lookup", targets=["x_subscription"]),
        _a("x_quantity", "Decimal"),
        _a("x_unitprice", "Money"),
        _a("x_subtotal", "Money"),
        _a("x_cbid", "String", max_length=100),
        _a("x_override", "Boolean", options=[OptionMeta(value=0, label="No")]),
        _a("x_enddate", "DateTime", datetime_behavior="UserLocal"),
        _a("x_lineguid", "String", max_length=40),
        _a("statecode", "State", options=STATE),
        _a(
            "statuscode",
            "Status",
            options=[
                OptionMeta(value=1, label="Active"),
                OptionMeta(value=2, label="Inactive"),
                OptionMeta(value=900, label="Historic"),
            ],
        ),
    ]
    line = EntityMeta(
        logical_name="x_line",
        entity_set_name="x_lines",
        primary_id_attribute="x_lineid",
        primary_name_attribute="x_name",
        attributes={a.logical_name: a for a in line_attrs},
        many_to_one=[
            _rel("x_line", "x_product", "product"),
            _rel("x_line", "x_subscription", "x_subscription"),
        ],
    )
    coupon = EntityMeta(
        logical_name="x_coupon",
        entity_set_name="x_coupons",
        primary_id_attribute="x_couponid",
        attributes={
            a.logical_name: a
            for a in [
                _a("x_couponid", "Uniqueidentifier", is_primary_id=True),
                _a("x_line", "Lookup", targets=["x_line"]),
                _a("statecode", "State", options=STATE),
            ]
        },
        many_to_one=[_rel("x_coupon", "x_line", "x_line")],
    )
    contact = EntityMeta(
        logical_name="contact",
        entity_set_name="contacts",
        primary_id_attribute="contactid",
        attributes={
            a.logical_name: a
            for a in [
                _a("contactid", "Uniqueidentifier", is_primary_id=True),
                _a("x_extid", "String", max_length=50),
                _a("defaultpricelevelid", "Lookup", targets=["pricelevel"]),
            ]
        },
        many_to_one=[_rel("contact", "defaultpricelevelid", "pricelevel")],
        keys=[AlternateKeyMeta(logical_name="x_extid_key", key_attributes=["x_extid"])],
    )
    return [
        line,
        coupon,
        contact,
        _simple("product", "products"),
        _simple("x_subscription", "x_subscriptions"),
        _simple("pricelevel", "pricelevels"),
    ]


def metadata() -> InMemoryMetadata:
    return InMemoryMetadata(entities())


JOB_YAML = """
job: line-fix
profile: dev
vars:
  inactive: 1
sources:
  input_csv:
    type: csv
    path: ./input.csv
    encoding: cp1252
    delimiter: ";"
    trim: true
    columns: [Issue, customer, name, sub_id, line_id, new_price]
  line_data:
    type: dataverse
    fetchxml: |-
      <fetch>
        <entity name="x_line">
          <attribute name="x_lineid" />
          <attribute name="x_product" />
          <attribute name="x_quantity" />
          <attribute name="x_unitprice" />
          <attribute name="x_cbid" />
          <attribute name="x_override" />
        </entity>
      </fetch>
    key_filter: {attribute: x_lineid, from: price_rows, column: line_id}
  coupon_data:
    type: dataverse
    fetchxml: |-
      <fetch>
        <entity name="x_coupon">
          <attribute name="x_couponid" />
          <attribute name="x_line" />
          <attribute name="statecode" />
        </entity>
      </fetch>
    key_filter: {attribute: x_line, from: update_old_line, column: line_id}
steps:
- name: price_rows
  sql: SELECT * FROM input_csv WHERE "Issue" = 'Wrong price'
- name: list_rows
  sql: SELECT *, 'dddddddd-0000-0000-0000-000000000001' AS "PL" FROM input_csv
    WHERE "Issue" = 'Wrong list'
- name: with_line
  sql: |-
    SELECT u.*,
           r."x_lineid" AS "Lookup.x_lineid",
           r."x_product" AS "Lookup.x_product",
           r."x_quantity" AS "Lookup.x_quantity",
           r."x_unitprice" AS "Lookup.x_unitprice",
           r."x_cbid" AS "Lookup.x_cbid",
           :inactive AS "StateCode",
           900 AS "StatusCode",
           datetime('now') AS "EndDate",
           round(CAST(r."x_quantity" AS REAL) * CAST(u."new_price" AS REAL), 2) AS "SubTotal",
           'new-' || substr(r."x_cbid", findstring(r."x_cbid", '-', 2) + 1) AS "CB-ID"
    FROM price_rows u
    LEFT JOIN line_data r ON lower(r."x_lineid") = lower(u."line_id")
- name: coupons
  sql: |-
    SELECT u."line_id",
           u."SavedRecordId" AS "Create.SavedRecordId",
           r."x_couponid" AS "L.x_couponid",
           r."statecode" AS "L.statecode"
    FROM update_old_line u
    LEFT JOIN coupon_data r ON lower(r."x_line") = lower(u."line_id")
- name: guid_set
  sql: SELECT *, upper(CAST("SavedRecordId" AS TEXT)) AS "GUID" FROM update_old_line
destinations:
- name: create_line
  entity: x_line
  from: with_line
  action: create
  columns:
    x_product: Lookup.x_product
    x_quantity: Lookup.x_quantity
    x_unitprice: Lookup.x_unitprice
    x_cbid: Lookup.x_cbid
    statecode: StateCode
    statuscode: StatusCode
    x_enddate: EndDate
    x_subscription: sub_id
  options:
    batch_size: 10
    concurrency: 4
    bypass: [power_automate]
    disable_plugins: true
  output: {record_id: SavedRecordId, is_new: IsNew}
- name: update_old_line
  entity: x_line
  from: create_line
  action: upsert
  match: {primary_key: x_lineid}
  columns:
    x_lineid: Lookup.x_lineid
    x_unitprice: new_price
    x_subtotal: SubTotal
    x_cbid: CB-ID
  output: {record_id: Update Old.SavedRecordId, is_new: Update Old.IsNew}
- name: contact_update
  entity: contact
  from: list_rows
  action: upsert
  match: {alternate_key: x_extid, key_name: x_extid_key}
  columns:
    x_extid: customer
    defaultpricelevelid: PL
  errors: {mode: redirect}
- type: xlsx
  description: Error log
  from: contact_update_errors
  path: ./errors.xlsx
  sheet: Sheet1
  mode: append
  columns: {Error: ErrorMessage, Customer: customer}
- description: Coupon Update
  entity: x_coupon
  from: coupons
  when: |-
    CASE WHEN "L.statecode" IS NULL THEN 0 ELSE "L.statecode" = 1 END
  action: upsert
  match: {primary_key: x_couponid}
  columns:
    x_couponid: L.x_couponid
    x_line: Create.SavedRecordId
- description: Update New Line
  entity: x_line
  from: guid_set
  action: upsert
  match: {primary_key: x_lineid}
  columns:
    x_lineid: SavedRecordId
    x_lineguid: GUID
"""

CSV_ROWS = [
    ["Issue", "customer", "name", "sub_id", "line_id", "new_price"],
    ["Wrong price", "C1", "Café One ", S1, L1.upper(), "1.60"],
    ["Wrong price", "C2", "Two", S2, L2, "2.10"],
    ["Wrong price ", "C3", "Three", S3, L_UNKNOWN, "1.00"],
    ["", "", "", "", "", ""],
    ["Wrong list", "C4", "Four", "", "", ""],
    ["Wrong list", "BAD", "Bad", "", "", ""],
    ["Other", "C5", "Five", "", "", ""],
]


def write_input(folder: Path, rows: list[list[str]] | None = None) -> Path:
    p = folder / "input.csv"
    text = "\r\n".join(";".join(r) for r in (rows or CSV_ROWS)) + "\r\n"
    p.write_bytes(text.encode("cp1252"))
    return p


LINES = {
    L1: {
        "x_lineid": L1,
        "_x_product_value": P1,
        "x_quantity": 2,
        "x_unitprice": 1.5,
        "x_cbid": "gbp-old-milk-1l",
        "x_override": False,
    },
    L2: {
        "x_lineid": L2,
        "_x_product_value": P1,
        "x_quantity": 3,
        "x_unitprice": 2.0,
        "x_cbid": "gbp-old-bread",
        "x_override": True,
    },
    L3: {
        "x_lineid": L3,
        "_x_product_value": P1,
        "x_quantity": 1,
        "x_unitprice": 9.0,
        "x_cbid": "x-y-z",
        "x_override": False,
    },
}
COUPONS = [
    {"x_couponid": CP1, "_x_line_value": L1, "statecode": 1},
    {"x_couponid": CP2, "_x_line_value": L1, "statecode": 0},
    {"x_couponid": CP3, "_x_line_value": L2, "statecode": 1},
]


class FakeDataverse:
    """respx side effects: FetchXML reads with `in` filters, and xMultiple writes."""

    def __init__(self) -> None:
        self.fetches: dict[str, list[list[str]]] = {}
        self.writes: dict[str, list[dict[str, Any]]] = {}
        self.created: list[str] = []
        self.batch = BatchFake()
        # (step id, statecode) of plug-in step switches (disable_plugins).
        self.step_switches: list[tuple[str, int]] = []

    def install(self, router: Any) -> None:
        router.post(BASE + "$batch").mock(side_effect=self.batch)
        router.get(BASE + "sdkmessageprocessingsteps").mock(
            return_value=httpx.Response(
                200, json={"value": [{"sdkmessageprocessingstepid": STEP, "name": "Line audit"}]}
            )
        )
        router.patch(f"{BASE}sdkmessageprocessingsteps({STEP})").mock(side_effect=self._switch)
        router.get(BASE + "x_lines").mock(side_effect=self._read("x_lines", "x_lineid", LINES))
        router.get(BASE + "x_coupons").mock(
            side_effect=self._read("x_coupons", "_x_line_value", COUPONS)
        )
        for es in ("x_lines", "x_coupons", "contacts"):
            for msg in ("CreateMultiple", "UpsertMultiple", "UpdateMultiple"):
                router.post(f"{BASE}{es}/Microsoft.Dynamics.CRM.{msg}").mock(
                    side_effect=self._write(es, msg)
                )

    def _switch(self, request: httpx.Request) -> httpx.Response:
        self.step_switches.append((STEP, json.loads(request.content)["statecode"]))
        return httpx.Response(204)

    def _read(self, entity_set: str, key: str, data: Any):
        rows = list(data.values()) if isinstance(data, dict) else data

        def handler(request: httpx.Request) -> httpx.Response:
            root = ET.fromstring(request.url.params["fetchXml"])
            cond = root.find(".//condition[@operator='in']")
            values = [v.text or "" for v in cond.findall("value")] if cond is not None else []
            self.fetches.setdefault(entity_set, []).append(values)
            wanted = {v.lower() for v in values}
            out = []
            for r in rows:
                if cond is None or str(r[key]).lower() in wanted:
                    rec = dict(r)
                    if "statecode" in rec:
                        rec["statecode@OData.Community.Display.V1.FormattedValue"] = (
                            "Inactive" if rec["statecode"] else "Active"
                        )
                    out.append(rec)
            return httpx.Response(200, json={"value": out})

        return handler

    def _write(self, entity_set: str, message: str):
        def handler(request: httpx.Request) -> httpx.Response:
            targets = json.loads(request.content)["Targets"]
            if any(t.get("x_extid") == "BAD" for t in targets):
                return httpx.Response(
                    400, json={"error": {"code": "0x80040217", "message": "Bad customer"}}
                )
            self.writes.setdefault(f"{entity_set}.{message}", []).extend(targets)
            if message == "CreateMultiple":
                ids = [str(uuid.uuid4()) for _ in targets]
                self.created += ids
                return httpx.Response(200, json={"Ids": ids})
            return httpx.Response(204)

        return handler
