"""Transform and script steps through SSIS: native components where SSIS has one, and an
exact round trip back to the same transforms."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sim import simulate

from d365tool.exporters.ssis import ExportOptions, export_ssis
from d365tool.exporters.ssis.normalize import diff_jobs
from d365tool.importers.ssis import import_ssis
from d365tool.jobs import Job, load_job

FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

ORDERS = """
job: contoso-orders
vars:
  min_amount: 50
sources:
  orders:
    type: csv
    path: ./orders.csv
    columns: [order_id, customer, region, amount, status]
  regions:
    type: csv
    path: ./regions.csv
    columns: [region, manager]
steps:
- name: priced
  transform:
    type: derived_column
    input: orders
    columns:
      label: "UPPER([customer]) + ' / ' + region"
      status: "TRIM(status)"
- name: by_size
  transform:
    type: conditional_split
    input: priced
    outputs:
    - {name: big, condition: "amount >= @min_amount"}
    - {name: north, condition: "region == 'North'"}
    default_output: small
- name: ordered
  transform: {type: sort, input: by_size.big, by: [customer, amount desc]}
- name: totals
  transform:
    type: aggregate
    input: by_size.small
    group_by: [customer]
    aggregations:
    - {name: orders, function: count_all}
    - {name: total, function: sum, column: amount}
- name: everything
  transform:
    type: union_all
    inputs: [by_size.north, by_size.small]
- name: joined
  transform:
    type: merge_join
    left: ordered
    right: regions
    join: left
    keys: {region: region}
    right_columns: [manager]
- name: typed
  transform:
    type: data_conversion
    input: everything
    conversions:
    - {column: amount, to: decimal, name: amount_dec, scale: 2}
    - {column: order_id, to: integer, name: order_no}
- name: counted
  transform: {type: row_count, input: typed, variable: typed_rows}
- name: managed
  transform: {type: lookup, input: counted, reference: regions, keys: {region: region}}
- name: wide
  transform:
    type: pivot
    input: orders
    keys: [customer]
    pivot_column: region
    value_column: amount
    values: [North, South]
    aggregate: sum
- name: tall
  transform: {type: unpivot, input: wide, columns: [North, South], name_column: region}
- name: picked
  transform:
    type: select_columns
    input: managed
    columns: [order_no, manager]
    rename: {manager: boss}
- name: scored
  script:
    inputs: [picked]
    columns: [order_no, boss, score]
    code: |
      def process(row, ctx):
          row["score"] = 1
          return row
destinations:
- {type: csv, from: joined, path: ./out/joined.csv}
- {type: csv, from: totals, path: ./out/totals.csv}
- {type: csv, from: scored, path: ./out/scored.csv}
- {type: csv, from: tall, path: ./out/tall.csv}
"""

DATA = {
    "orders": [
        {
            "order_id": "1",
            "customer": "Contoso",
            "region": "North",
            "amount": 120,
            "status": " open",
        },
        {"order_id": "2", "customer": "Fabrikam", "region": "South", "amount": 30, "status": "x"},
        {"order_id": "3", "customer": "Contoso", "region": "South", "amount": 75, "status": "y "},
        {"order_id": "4", "customer": "Northwind", "region": "North", "amount": 10, "status": "z"},
    ],
    "regions": [{"region": "North", "manager": "Ana"}, {"region": "South", "manager": "Ben"}],
}


@pytest.fixture
def job() -> Job:
    return load_job(ORDERS)


def export(job: Job, tmp: Path):
    res = export_ssis(
        [job], tmp / "ssis", ExportOptions(project_name="Contoso Transforms", created=FIXED)
    )
    assert res.problems == []
    return res


def test_native_components(job, tmp_path):
    res = export(job, tmp_path)
    items = {i.construct: (i.component, i.status) for i in res.items}
    assert items["step priced"] == ("Derived Column", "exact")
    assert items["step by_size"][0] == "Conditional Split"
    assert items["step ordered"] == ("Sort", "exact")
    assert items["step totals"] == ("Aggregate", "exact")
    assert items["step everything"] == ("Union All", "exact")
    assert items["step joined"][0] == "Merge Join"
    assert items["step typed"] == ("Data Conversion", "exact")
    assert items["step counted"] == ("Row Count", "exact")
    for name in ("managed", "wide", "tall", "picked", "scored"):
        assert items[f"step {name}"] == ("Script Component placeholder", "placeholder"), name
    pkg = next(res.project_dir.glob("*.dtsx")).read_text(encoding="utf-8")
    root = ET.fromstring(pkg)
    split = next(
        c
        for c in root.iter("component")
        if c.get("componentClassID") == "Microsoft.ConditionalSplit"
    )
    outs = [o.get("name") for o in split.iter("output")]
    assert outs[:3] == ["big", "north", "small"]
    assert "User::typed_rows" in pkg and 'DTS:ObjectName="typed_rows"' in pkg


def test_transforms_round_trip(job, tmp_path):
    res = export(job, tmp_path)
    back = {
        f.job.job: f.job
        for f in import_ssis(res.solution, tmp_path / "back", files_folder=".").flows
    }
    again = back["contoso-orders"]
    by_name = {s.name: s for s in again.steps}
    for name in (
        "priced",
        "by_size",
        "ordered",
        "totals",
        "everything",
        "joined",
        "typed",
        "counted",
    ):
        assert by_name[name].transform is not None, name
    for name in ("managed", "wide", "tall", "picked"):
        assert by_name[name].transform == next(s for s in job.steps if s.name == name).transform
    assert by_name["scored"].script == job.steps[-1].script
    # Destinations get explicit columns and flat paths; merge join inputs get sort steps;
    # the row count's variable becomes a job var.
    for d in diff_jobs(job, again):
        assert d.startswith(("destinations[", "steps:", "vars.typed_rows: None != 0")), d
    extra = {s.name: s for s in again.steps if s.name not in {x.name for x in job.steps}}
    assert sorted(extra) == ["joined_sort_left", "joined_sort_right"]
    assert all(s.transform.type == "sort" for s in extra.values())
    assert by_name["joined"].transform.left == "joined_sort_left"
    want = _rows(job)
    got = _rows(again)
    assert got == want


def _rows(job: Job) -> dict:
    con, _ = simulate(job, DATA)
    out = {}
    for t in ("joined", "totals", "scored", "tall", "by_size__north", "counted"):
        cur = con.execute(f'SELECT * FROM "{t}"')
        names = [c[0] for c in cur.description]
        out[t] = sorted(repr(sorted(zip(names, r, strict=True))) for r in cur.fetchall())
    return out
