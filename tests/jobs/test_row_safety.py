"""Rows that silently vanish: staged column order, set operations over `*`, and the rows of
each source that reached no output.

The scenario: two Dataverse sources of order lines, one with a linked freeze reason whose
attribute comes first in the FetchXML. A step combines them with `UNION ALL` over `*`, which
matches columns by position; a later join on the product then drops every frozen line."""

from __future__ import annotations

import csv
import sqlite3
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx
import pytest
import respx
from openpyxl import load_workbook

from d365tool.config import Profile
from d365tool.jobs import load_job, rowusage
from d365tool.jobs.dvsource import FetchColumn, declared_order, order_columns
from d365tool.jobs.report import print_report
from d365tool.jobs.review import PREVIEW_FILE, load_preview, preview_view
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.jobs.sqlcheck import star_set_mismatches
from d365tool.jobs.validate import check_structure
from d365tool.metadata.models import AttributeMeta, EntityMeta, InMemoryMetadata
from d365tool.ui.runview import row_usage

API = "https://org.crm.dynamics.com/api/data/v9.2/"


def gid(prefix: str, n: int) -> str:
    return f"{prefix * 8}-0000-0000-0000-{n:012d}"


A1, A2 = gid("a", 1), gid("a", 2)
F1, F2 = gid("f", 1), gid("f", 2)
FREEZE = gid("e", 1)


def _a(name: str, kind: str, **kw) -> AttributeMeta:
    return AttributeMeta(logical_name=name, attribute_type=kind, **kw)


def meta() -> InMemoryMetadata:
    line = EntityMeta(
        logical_name="x_orderline",
        entity_set_name="x_orderlines",
        primary_id_attribute="x_orderlineid",
        primary_name_attribute="x_name",
        attributes={
            a.logical_name: a
            for a in [
                _a("x_orderlineid", "Uniqueidentifier", is_primary_id=True),
                _a("x_name", "String", is_primary_name=True),
                _a("x_product", "String"),
                _a("x_quantity", "Integer"),
                _a("x_status", "String"),
                _a("x_freezeid", "Lookup", targets=["x_freeze"]),
            ]
        },
    )
    freeze = EntityMeta(
        logical_name="x_freeze",
        entity_set_name="x_freezes",
        primary_id_attribute="x_freezeid",
        attributes={
            "x_freezeid": _a("x_freezeid", "Uniqueidentifier", is_primary_id=True),
            "x_reason": _a("x_reason", "String"),
        },
    )
    return InMemoryMetadata([line, freeze])


ACTIVE_FETCH = """<fetch>
  <entity name="x_orderline">
    <attribute name="x_orderlineid" />
    <attribute name="x_product" />
    <attribute name="x_quantity" />
    <filter><condition attribute="x_freezeid" operator="null" /></filter>
  </entity>
</fetch>"""

# The linked attribute comes before the line's own product and quantity.
FROZEN_FETCH = """<fetch>
  <entity name="x_orderline">
    <attribute name="x_orderlineid" />
    <link-entity name="x_freeze" from="x_freezeid" to="x_freezeid" alias="freeze">
      <attribute name="x_reason" />
    </link-entity>
    <attribute name="x_product" />
    <attribute name="x_quantity" />
  </entity>
</fetch>"""


def _indent(text: str, n: int) -> str:
    return "\n".join(" " * n + line for line in text.splitlines())


def job_yaml(
    combine: str, *, declared: bool = False, extra: str = "", products_extra: str = ""
) -> str:
    cols = (
        "    columns: [x_orderlineid, x_product, x_quantity, freeze.x_reason]\n" if declared else ""
    )
    return f"""\
job: line-review
compare: false
{extra}sources:
  active_lines:
    type: dataverse
    fetchxml: |
{_indent(ACTIVE_FETCH, 6)}
  frozen_lines:
    type: dataverse
    fetchxml: |
{_indent(FROZEN_FETCH, 6)}
{cols}  products:
    type: csv
    path: ./products.csv
{products_extra}steps:
- name: all_lines
  sql: |
    {combine}
- name: to_write
  sql: |
    SELECT l.x_orderlineid, l.kind, p.code, p.code AS product, p.family, l.x_quantity
    FROM all_lines l JOIN products p ON p.code = l.x_product
destinations:
- name: set_status
  entity: x_orderline
  from: to_write
  action: update
  match: {{primary_key: x_orderlineid}}
  columns:
    x_orderlineid: x_orderlineid
    x_status: kind
"""


STAR_UNION = (
    "SELECT 'active' AS kind, *, NULL AS \"freeze.x_reason\" FROM active_lines "
    "UNION ALL SELECT 'frozen' AS kind, * FROM frozen_lines"
)
EXPLICIT_UNION = (
    "SELECT 'active' AS kind, x_orderlineid, x_product, x_quantity FROM active_lines "
    "UNION ALL SELECT 'frozen' AS kind, x_orderlineid, x_product, x_quantity FROM frozen_lines"
)


def write_products(folder: Path, codes: list[str]) -> None:
    with (folder / "products.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["code", "family"])
        for c in codes:
            w.writerow([c, "tools"])


def respond(request: httpx.Request) -> httpx.Response:
    fetch = ET.fromstring(request.url.params["fetchXml"])
    if fetch.find(".//link-entity") is not None:
        rows = [
            {
                "x_orderlineid": F1,
                "freeze.x_reason": "stock check",
                "x_product": "P-100",
                "x_quantity": 4,
            },
            {
                "x_orderlineid": F2,
                "freeze.x_reason": "price check",
                "x_product": "P-200",
                "x_quantity": 1,
            },
        ]
    else:
        rows = [
            {"x_orderlineid": A1, "x_product": "P-100", "x_quantity": 2},
            {"x_orderlineid": A2, "x_product": "P-300", "x_quantity": 7},
        ]
    return httpx.Response(200, json={"value": rows})


@pytest.fixture
def work(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    write_products(d, ["P-100", "P-200", "P-300", "P-400"])
    return d


async def run(text: str, store, client, work, tmp_path, *, dry_run: bool = True):
    with respx.mock(assert_all_mocked=True) as router:
        router.get(API + "x_orderlines").mock(side_effect=respond)
        return await run_job(
            load_job(text),
            profile_name="dev",
            profile=Profile(url="https://org.crm.dynamics.com", allow_writes=True),
            store=store,
            client=client,
            options=RunOptions(base_dir=work, log_root=tmp_path / "logs", dry_run=dry_run),
            metadata=meta(),
        )


def table(rep, name: str) -> tuple[list[str], list[dict]]:
    con = sqlite3.connect(rep.database)
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(f'SELECT * FROM "{name}" ORDER BY rowid')
        return [d[0] for d in cur.description], [dict(r) for r in cur]
    finally:
        con.close()


# 1. Staged column order


def test_declared_order_puts_listed_columns_first_and_keeps_the_rest_after():
    names = ["id", "freeze.x_reason", "x_product", "x_quantity", "statecode"]
    assert declared_order(names, ["id", "X_Product", "x_quantity", "freeze.x_reason"]) == [
        "id",
        "x_product",
        "x_quantity",
        "freeze.x_reason",
        "statecode",
    ]
    assert declared_order(names, []) == names
    assert declared_order(names, ["missing", "statecode"]) == ["statecode", *names[:4]]
    cols = [FetchColumn(n, (n,)) for n in names]
    assert [c.name for c in order_columns(cols, ["x_quantity"])][0] == "x_quantity"


async def test_a_source_is_staged_in_its_declared_column_order(store, client, work, tmp_path):
    rep = await run(job_yaml(EXPLICIT_UNION, declared=True), store, client, work, tmp_path)
    assert rep.status == "planned", rep.errors
    cols, rows = table(rep, "frozen_lines")
    assert cols == ["x_orderlineid", "x_product", "x_quantity", "freeze.x_reason"]
    assert rows[0]["x_product"] == "P-100" and rows[0]["freeze.x_reason"] == "stock check"
    # Without `columns:` the FetchXML's order stays.
    rep = await run(job_yaml(EXPLICIT_UNION), store, client, work, tmp_path)
    cols, _ = table(rep, "frozen_lines")
    assert cols == ["x_orderlineid", "freeze.x_reason", "x_product", "x_quantity"]


async def test_columns_the_list_leaves_out_follow_the_listed_ones(store, client, work, tmp_path):
    text = job_yaml(EXPLICIT_UNION).replace(
        "  products:", "    columns: [x_quantity, x_orderlineid]\n  products:", 1
    )
    rep = await run(text, store, client, work, tmp_path)
    cols, _ = table(rep, "frozen_lines")
    assert cols == ["x_quantity", "x_orderlineid", "freeze.x_reason", "x_product"]


def test_validation_knows_the_declared_order(work):
    job = load_job(job_yaml(EXPLICIT_UNION, declared=True))
    _, st = check_structure(job, base_dir=work)
    assert st.columns["frozen_lines"] == [
        "x_orderlineid",
        "x_product",
        "x_quantity",
        "freeze.x_reason",
    ]


# 2. Set operations over `*`


@pytest.fixture
def con():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE a (id, product, qty)")
    c.execute('CREATE TABLE b (id, "freeze.reason", product, qty)')
    c.execute("CREATE TABLE same (id, product, qty)")
    c.execute("CREATE TABLE swapped (id, qty, product)")
    yield c
    c.close()


def test_star_union_over_tables_with_different_columns_is_found(con):
    sql = "SELECT 'x' AS kind, *, NULL AS extra FROM a UNION ALL SELECT 'y' AS kind, * FROM b"
    [m] = star_set_mismatches(sql, con)
    assert m.message() == (
        "UNION ALL combines columns by position: list the columns in each SELECT "
        "(tables a and b have different columns)"
    )
    detail = m.message(columns=True)
    assert "a: kind, id, product, qty, extra" in detail
    assert "b: kind, id, freeze.reason, product, qty" in detail


@pytest.mark.parametrize(
    "sql, op",
    [
        ("SELECT * FROM a UNION SELECT * FROM swapped", "UNION"),
        ("SELECT * FROM a INTERSECT SELECT * FROM swapped", "INTERSECT"),
        ("SELECT * FROM a EXCEPT SELECT * FROM swapped", "EXCEPT"),
        ("SELECT t.* FROM a t UNION ALL SELECT s.* FROM swapped s", "UNION ALL"),
        ("SELECT id, product, qty FROM a UNION ALL SELECT * FROM swapped", "UNION ALL"),
        (
            "WITH c AS (SELECT * FROM swapped) SELECT * FROM a UNION ALL SELECT * FROM c",
            "UNION ALL",
        ),
        (
            "SELECT * FROM a UNION ALL SELECT * FROM same UNION ALL SELECT * FROM swapped",
            "UNION ALL",
        ),
    ],
)
def test_every_set_operator_and_form_is_checked(con, sql, op):
    [m] = star_set_mismatches(sql, con)
    assert m.op == op


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM a",
        "SELECT * FROM a JOIN b ON a.id = b.id",
        "SELECT * FROM a UNION ALL SELECT * FROM same",
        "SELECT 'x', * FROM a UNION ALL SELECT 'y', * FROM same",
        "SELECT id, product FROM a UNION ALL SELECT id, product FROM b",
        "SELECT * FROM (SELECT * FROM a UNION ALL SELECT id, product, qty FROM b)",
        "not sql at all (",
    ],
)
def test_no_finding_without_a_risky_star(con, sql):
    assert star_set_mismatches(sql, con) == []


def test_unknown_columns_are_named(con):
    [m] = star_set_mismatches("SELECT * FROM a UNION ALL SELECT * FROM b", con, unknown={"b"})
    assert m.message().endswith("(the columns of b are unknown)")


def test_validate_warns_about_the_star_union_and_not_the_explicit_one(work):
    findings, _ = check_structure(load_job(job_yaml(STAR_UNION)), base_dir=work)
    warned = [f for f in findings if "combines columns by position" in f.message]
    assert [(f.level, f.where) for f in warned] == [("warning", "step all_lines")]
    assert "tables active_lines and frozen_lines have different columns" in warned[0].message
    findings, _ = check_structure(load_job(job_yaml(EXPLICIT_UNION)), base_dir=work)
    assert not [f for f in findings if "combines columns by position" in f.message]


# 3. Rows that reached no output (the vanished-rows scenario)


async def test_vanished_rows_are_reported_after_a_dry_run(store, client, work, tmp_path, capsys):
    rep = await run(job_yaml(STAR_UNION), store, client, work, tmp_path)
    assert rep.status == "planned", rep.errors
    # The run warns at the step, with both column lists.
    union = [w for w in rep.warnings if "combines columns by position" in w]
    assert len(union) == 1 and union[0].startswith("step all_lines: UNION ALL")
    assert "frozen_lines: kind, x_orderlineid, freeze.x_reason, x_product, x_quantity" in union[0]
    # Every frozen line was dropped by the join on the shifted product column.
    _, rows = table(rep, "to_write")
    assert {r["x_orderlineid"] for r in rows} == {A1, A2}
    unused = [w for w in rep.warnings if "reached an output" in w]
    assert unused == [f"source frozen_lines: 2 rows read, 0 reached an output; {rowusage.HINT}"]
    use = rep.row_usage
    assert use["frozen_lines"] | {"note": ""} == {
        "read": 2,
        "reached": 0,
        "unused": 2,
        "key": "x_orderlineid",
        "expect_unused": False,
        "flagged": True,
        "note": "",
    }
    assert use["active_lines"]["reached"] == 2 and not use["active_lines"]["flagged"]
    # products: 2 of 4 codes used, below the default share (only none-used is flagged).
    assert use["products"]["reached"] == 2 and not use["products"]["flagged"]
    md = (Path(rep.log_dir) / "dryrun.md").read_text(encoding="utf-8")
    assert "## Rows not used" in md and "**frozen_lines**: 2 rows read, 0 reached" in md
    assert "| frozen_lines | dataverse | 2 |" in md and "0 of 2 (flagged)" in md
    # The review workbook's Summary.
    wb = load_workbook(rep.review_file, read_only=True)
    values = [list(r) for r in wb["Summary"].iter_rows(values_only=True)]
    at = next(i for i, r in enumerate(values) if r and r[0] == "Rows not used")
    assert values[at + 1][:4] == ["Source", "Rows read", "Reached an output", "Not used"]
    assert values[at + 2][:4] == ["frozen_lines", 2, 0, 2]
    preview = load_preview(rep.log_dir)
    assert preview["summary"]["unused"]["rows"][0][0] == "frozen_lines"
    # The run page lists the flagged source first.
    page = row_usage(rep.model_dump(mode="json"))
    assert page[0]["source"] == "frozen_lines" and page[0]["flagged"]
    # The command line's table.
    from rich.console import Console

    print_report(rep, Console(width=200))
    out = capsys.readouterr().out
    assert "0 of 2 (flagged)" in out and "source frozen_lines: 2 rows read" in out


async def test_explicit_columns_leave_nothing_unused(store, client, work, tmp_path):
    rep = await run(job_yaml(EXPLICIT_UNION), store, client, work, tmp_path)
    assert rep.status == "planned", rep.errors
    assert not [w for w in rep.warnings if "combines columns" in w or "reached an output" in w]
    _, rows = table(rep, "to_write")
    assert {r["x_orderlineid"] for r in rows} == {A1, A2, F1, F2}
    assert rep.row_usage["frozen_lines"]["reached"] == 2
    assert not any(e["flagged"] for e in rep.row_usage.values())
    md = (Path(rep.log_dir) / "dryrun.md").read_text(encoding="utf-8")
    assert "## Rows not used" not in md and "2 of 2" in md


async def test_unused_rows_error_fails_the_dry_run(store, client, work, tmp_path):
    text = job_yaml(STAR_UNION, extra="unused_rows: error\n")
    rep = await run(text, store, client, work, tmp_path)
    assert rep.status == "failed"
    assert [e for e in rep.errors if e.startswith("source frozen_lines: 2 rows read, 0 reached")]
    assert not rep.ok


async def test_unused_rows_ignore_measures_nothing(store, client, work, tmp_path):
    rep = await run(
        job_yaml(STAR_UNION, extra="unused_rows: ignore\n"), store, client, work, tmp_path
    )
    assert rep.status == "planned" and rep.row_usage == {}
    assert not [w for w in rep.warnings if "reached an output" in w]


async def test_the_share_and_expect_unused(store, client, work, tmp_path):
    # A quarter of the product list is unused: flagged once the share is 0.25 ...
    text = job_yaml(EXPLICIT_UNION, extra="unused_rows_share: 0.25\n")
    rep = await run(text, store, client, work, tmp_path)
    assert rep.row_usage["products"]["flagged"]
    assert [w for w in rep.warnings if w.startswith("source products: 4 rows read, 3 reached")]
    # ... unless the source says it is a lookup.
    text = job_yaml(
        EXPLICIT_UNION,
        extra="unused_rows_share: 0.25\n",
        products_extra="    expect_unused: true\n",
    )
    rep = await run(text, store, client, work, tmp_path)
    e = rep.row_usage["products"]
    assert e["expect_unused"] and not e["flagged"] and e["unused"] == 1
    assert not [w for w in rep.warnings if "reached an output" in w]


async def test_a_real_run_reports_unused_rows_too(store, client, work, tmp_path):
    text = job_yaml(STAR_UNION).replace(
        "destinations:\n- name: set_status\n  entity: x_orderline",
        ("destinations:\n- name: set_status\n  type: csv\n  path: ./out.csv"),
    )
    text = text.replace(
        "  action: update\n  match: {primary_key: x_orderlineid}\n  columns:\n"
        "    x_orderlineid: x_orderlineid\n    x_status: kind\n",
        "",
    )
    rep = await run(text, store, client, work, tmp_path, dry_run=False)
    assert rep.status == "ok", rep.errors
    assert rep.row_usage["frozen_lines"]["flagged"]
    assert [w for w in rep.warnings if w.startswith("source frozen_lines: 2 rows read")]


def test_measure_traces_renamed_guids_and_leaves_untraceable_sources_alone(tmp_path):
    job = load_job(
        """\
job: t
sources:
  src: {type: csv, path: ./a.csv}
  codes: {type: csv, path: ./b.csv}
  notes: {type: csv, path: ./c.csv}
  idle: {type: csv, path: ./d.csv}
steps:
- name: mid
  sql: SELECT src.line AS renamed, codes.code FROM src JOIN codes ON codes.code = src.code
- name: out
  sql: SELECT renamed, code FROM mid, notes
destinations:
- {name: o, type: csv, path: ./o.csv, from: out, when: "code <> 'C3'"}
"""
    )
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE src (line, code)")
    db.executemany("INSERT INTO src VALUES (?, ?)", [(gid("1", i), f"C{i}") for i in (1, 2, 3)])
    db.execute("CREATE TABLE codes (code)")
    db.executemany("INSERT INTO codes VALUES (?)", [("C1",), ("C3",), ("C9",)])
    db.execute("CREATE TABLE notes (text)")
    db.execute("INSERT INTO notes VALUES ('x')")
    db.execute("CREATE TABLE idle (code)")
    db.execute("INSERT INTO idle VALUES ('C1')")
    db.execute(
        "CREATE TABLE mid AS SELECT src.line AS renamed, codes.code "
        "FROM src JOIN codes ON codes.code = src.code"
    )
    db.execute("CREATE TABLE out AS SELECT renamed, code FROM mid, notes")
    use = rowusage.measure(db, job, {}, {})
    # The GUID is found under its new name; C3 is filtered out by the destination's when.
    assert use["src"] | {"note": ""} == {
        "read": 3,
        "reached": 1,
        "unused": 2,
        "key": "line",
        "expect_unused": False,
        "flagged": False,
        "note": "",
    }
    # A key named like one is matched under its own name only.
    assert use["codes"]["key"] == "code" and use["codes"]["reached"] == 1
    assert use["notes"]["reached"] is None and use["notes"]["note"] == "not measured: no id column"
    assert use["idle"]["note"] == "no destination reads it"
    assert rowusage.flag(job, use) == []
    job.unused_rows_share = 0.6
    assert [m.split(":")[0] for m in rowusage.flag(job, use)] == ["source src", "source codes"]


# 4. Review columns


async def test_review_columns_sit_next_to_the_key(store, client, work, tmp_path):
    text = job_yaml(EXPLICIT_UNION).replace(
        "  columns:\n    x_orderlineid: x_orderlineid\n",
        "  review_columns: [product, family, missing]\n"
        "  columns:\n    x_orderlineid: x_orderlineid\n",
    )
    rep = await run(text, store, client, work, tmp_path)
    assert rep.status == "planned", rep.errors
    d = rep.destinations[0]
    assert d.change_context == ["product", "family"]
    assert "review_columns not in 'to_write': missing" in d.warnings
    with open(d.change_file, encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0][:5] == ["action", "table", "x_orderlineid", "product", "family"]
    by_id = {r[2]: r for r in rows[1:]}
    assert by_id[F1][3:5] == ["P-100", "tools"]
    wb = load_workbook(rep.review_file, read_only=True)
    sheet = wb["x_orderline"]
    head = next(sheet.iter_rows(values_only=True))
    assert list(head[:4]) == ["action", "x_orderlineid", "product", "family"]
    assert "x_status (was)" in head and head.index("x_status (was)") > head.index("family")
    view = preview_view(load_preview(rep.log_dir))
    assert view["sheets"][0]["head"][:4] == ["action", "x_orderlineid", "product", "family"]
    assert (Path(rep.log_dir) / PREVIEW_FILE).exists()


async def test_a_review_column_named_like_a_written_one_is_marked_input(
    store, client, work, tmp_path
):
    text = job_yaml(EXPLICIT_UNION).replace(
        "  columns:\n    x_orderlineid: x_orderlineid\n",
        "  review_columns: [x_status, kind]\n  columns:\n    x_orderlineid: x_orderlineid\n",
    )
    text = text.replace(
        "SELECT l.x_orderlineid, l.kind,", "SELECT l.x_orderlineid, l.kind, l.kind AS x_status,"
    )
    rep = await run(text, store, client, work, tmp_path)
    d = rep.destinations[0]
    assert d.change_context == ["x_status (input)", "kind"]


def test_validate_flags_review_columns_the_input_lacks(work):
    text = job_yaml(EXPLICIT_UNION).replace(
        "  columns:\n    x_orderlineid: x_orderlineid\n",
        "  review_columns: [family, nope]\n  columns:\n    x_orderlineid: x_orderlineid\n",
    )
    findings, _ = check_structure(load_job(text), base_dir=work)
    assert any(
        f.level == "warning" and f.message == "review_columns not in 'to_write': nope"
        for f in findings
    )
