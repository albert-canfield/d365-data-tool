from __future__ import annotations

import csv
from xml.etree import ElementTree as ET

import pytest
from openpyxl import Workbook, load_workbook

from d365tool.jobs.dvsource import (
    FORMATTED,
    add_in_filter,
    distinct_keys,
    prepare_fetch,
    record_row,
)
from d365tool.jobs.files import FileError, read_csv_source, write_csv, write_xlsx
from d365tool.jobs.models import CsvSource
from d365tool.metadata.models import AttributeMeta, EntityMeta

FETCH = """
<fetch>
  <entity name="x_line">
    <attribute name="x_lineid" />
    <attribute name="x_product" />
    <attribute name="statuscode" />
    <attribute name="x_quantity" alias="qty" />
    <filter><condition attribute="statecode" operator="eq" value="0" /></filter>
    <link-entity name="x_subscription" from="x_subscriptionid" to="x_subscription" alias="sub">
      <attribute name="x_cbid" />
      <attribute name="x_owner" />
    </link-entity>
    <link-entity name="product" from="productid" to="x_product">
      <attribute name="x_group" />
    </link-entity>
  </entity>
</fetch>
"""


def _meta(name: str, lookups: list[str]) -> EntityMeta:
    return EntityMeta(
        logical_name=name,
        entity_set_name=name + "s",
        primary_id_attribute=name + "id",
        attributes={
            a: AttributeMeta(logical_name=a, attribute_type="Lookup", targets=["x"])
            for a in lookups
        },
    )


def test_column_naming_like_ssis_sources():
    metas = {"x_line": _meta("x_line", ["x_product"]), "x_subscription": _meta("s", ["x_owner"])}
    root, shape = prepare_fetch(
        FETCH, metas.get, wanted={"statuscodename", "product.x_groupname", "x_productname"}
    )
    names = [c.name for c in shape.columns]
    assert names == [
        "x_lineid",
        "x_product",
        "x_productname",
        "statuscode",
        "statuscodename",
        "qty",
        "sub.x_cbid",
        "sub.x_owner",
        "product.x_group",
        "product.x_groupname",
    ]
    # Link-entities without an alias get one, so result keys are predictable.
    assert root.find(".//link-entity[@name='product']").get("alias") == "product"
    rec = {
        "x_lineid": "L",
        "_x_product_value": "P",
        "_x_product_value" + FORMATTED: "Milk",
        "statuscode": 1,
        "statuscode" + FORMATTED: "Active",
        "qty": 2.5,
        "sub.x_cbid": "cb",
        "sub.x_owner": "O",
        "product.x_group": 3,
        "product.x_group" + FORMATTED: "Dairy",
    }
    assert record_row(rec, shape.columns) == {
        "x_lineid": "L",
        "x_product": "P",
        "x_productname": "Milk",
        "statuscode": 1,
        "statuscodename": "Active",
        "qty": 2.5,
        "sub.x_cbid": "cb",
        "sub.x_owner": "O",
        "product.x_group": 3,
        "product.x_groupname": "Dairy",
    }


def test_in_filter_is_anded_with_the_existing_filter():
    root, _ = prepare_fetch(FETCH, lambda n: None)
    text = add_in_filter(root, "x_lineid", ["a", "b"])
    entity = ET.fromstring(text).find("entity")
    outer = entity.findall("filter")
    assert len(outer) == 1 and outer[0].get("type") == "and"
    assert outer[0].find("filter/condition").get("attribute") == "statecode"
    cond = outer[0].find("condition")
    assert cond.get("operator") == "in" and [v.text for v in cond] == ["a", "b"]
    # The source element is not modified.
    assert root.find("entity/filter/condition").get("attribute") == "statecode"


def test_distinct_keys_normalise_guids():
    g = "AAAAAAAA-0000-0000-0000-000000000001"
    assert distinct_keys([g, "{" + g.lower() + "}", None, " ", "x", "x "]) == [g.lower(), "x"]


def test_csv_source_options(tmp_path):
    p = tmp_path / "in.csv"
    p.write_bytes("'a b'|  x  |\n'1|2'| é |\n\n".encode("cp1252"))
    src = CsvSource(
        type="csv",
        path="in.csv",
        header=False,
        delimiter="|",
        quote="'",
        encoding="cp1252",
        trim=True,
        empty_as_null=True,
        columns=["c1", "c2", "c3"],
    )
    cols, rows = read_csv_source(src, p)
    assert cols == ["c1", "c2", "c3"]
    assert rows == [{"c1": "a b", "c2": "x", "c3": None}, {"c1": "1|2", "c2": "é", "c3": None}]

    hdr = CsvSource(type="csv", path="in.csv", columns=["missing"])
    p.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(FileError, match="missing"):
        read_csv_source(hdr, p)
    p.write_bytes("name\nCaf\xe9\n".encode("latin-1"))
    with pytest.raises(FileError, match="encoding"):
        read_csv_source(CsvSource(type="csv", path="in.csv"), p)


def test_xlsx_append_keeps_header_and_adds_sheet(tmp_path):
    p = tmp_path / "log.xlsx"
    write_xlsx(p, "Sheet1", ["A", "B"], [[1, 2]], mode="append", header=True)
    write_xlsx(p, "Sheet1", ["B", "A", "C"], [[20, 10, 30]], mode="append", header=True)
    write_xlsx(p, "Other", ["X"], [["x"]], mode="append", header=True)
    wb = load_workbook(p)
    assert list(wb["Sheet1"].iter_rows(values_only=True)) == [
        ("A", "B", "C"),
        (1, 2, None),
        (10, 20, 30),
    ]
    assert list(wb["Other"].iter_rows(values_only=True)) == [("X",), ("x",)]
    write_xlsx(p, None, ["Z"], [[1]], mode="overwrite", header=True)
    assert load_workbook(p).sheetnames == ["Sheet1"]


def test_xlsx_append_after_last_used_row(tmp_path):
    p = tmp_path / "log.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["A"])
    ws.append(["one"])
    ws.cell(row=10, column=1).style = "Good"
    wb.save(p)
    write_xlsx(p, None, ["A"], [["two"]], mode="append", header=True)
    rows = list(load_workbook(p).active.iter_rows(values_only=True))
    assert rows[:3] == [("A",), ("one",), ("two",)]


def test_csv_append_follows_existing_header(tmp_path):
    p = tmp_path / "out.csv"
    write_csv(
        p, ["a", "b"], [[1, None]], mode="append", header=True, delimiter=",", encoding="utf-8"
    )
    warnings = write_csv(
        p, ["b", "a", "c"], [[2, 3, 4]], mode="append", header=True, delimiter=",", encoding="utf-8"
    )
    assert "c" in warnings[0]
    with p.open(encoding="utf-8-sig", newline="") as fh:
        assert list(csv.reader(fh)) == [["a", "b"], ["1", ""], ["3", "2"]]
    assert p.read_bytes().count(b"\xef\xbb\xbf") == 1
