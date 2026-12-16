"""Transform steps: each compiles to the expected SQL and gives the expected rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from d365tool.jobs.compile import CompileError, NeedColumns, compile_transform
from d365tool.jobs.models import Job, Step
from d365tool.jobs.sqlfuncs import connect
from d365tool.jobs.steps import StepError, execute_step

ORDERS = (
    ["order_id", "customer", "region", "amount", "status"],
    [
        (1, "Contoso", "North", 120, "open"),
        (2, "Fabrikam", "South", 30, "closed"),
        (3, "Contoso", "South", 75, "open"),
        (4, "Northwind", "East", None, "open"),
    ],
)
REGIONS = (["region", "manager"], [("North", "Ana"), ("South", "Ben"), ("South", "Bea")])


def db(**tables: tuple[list[str], list[tuple]]) -> Any:
    con = connect()
    for name, (cols, rows) in tables.items():
        quoted = ", ".join('"' + c.replace('"', '""') + '"' for c in cols)
        con.execute(f'CREATE TABLE "{name}" ({quoted})')
        con.executemany(f'INSERT INTO "{name}" VALUES ({", ".join("?" * len(cols))})', rows)
    return con


def step(name: str, transform: dict[str, Any]) -> Step:
    return Step.model_validate({"name": name, "transform": transform})


def run(con, s: Step, params: dict[str, Any] | None = None) -> dict[str, int]:
    return execute_step(con, s, params if params is not None else {}, base_dir=Path.cwd())


def rows(con, table: str) -> list[tuple]:
    return con.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()


def cols(con, table: str) -> list[str]:
    return [c[0] for c in con.execute(f'SELECT * FROM "{table}" LIMIT 0').description]


def sql_of(con, s: Step, vars: set[str] | None = None) -> str:
    def columns(t: str) -> list[str] | None:
        try:
            return cols(con, t)
        except Exception:
            return None

    return compile_transform(s.name, s.transform, columns, vars).sql()


def test_derived_column_adds_and_replaces():
    con = db(orders=ORDERS)
    s = step(
        "d",
        {
            "type": "derived_column",
            "input": "orders",
            "columns": {
                "customer": "UPPER(customer)",
                "label": "[customer] + ' (' + region + ')'",
                "big": "IIF(amount >= 100, 'yes', 'no')",
            },
        },
    )
    assert sql_of(con, s) == (
        'CREATE TABLE "d" AS\n'
        'SELECT "order_id",\n'
        '       upper("customer") AS "customer",\n'
        '       "region",\n'
        '       "amount",\n'
        '       "status",\n'
        '       "customer" || \' (\' || "region" || \')\' AS "label",\n'
        "       CASE WHEN as_number(\"amount\") >= 100 THEN 'yes' ELSE 'no' END AS \"big\"\n"
        'FROM "orders";'
    )
    run(con, s)
    assert cols(con, "d") == ["order_id", "customer", "region", "amount", "status", "label", "big"]
    assert rows(con, "d")[0] == (1, "CONTOSO", "North", 120, "open", "Contoso (North)", "yes")
    assert rows(con, "d")[3][-1] == "no"


def test_derived_column_add_only_uses_star():
    con = db(orders=ORDERS)
    s = step("d", {"type": "derived_column", "input": "orders", "columns": {"x": "amount * 2"}})
    assert 'SELECT *,\n       "amount" * 2 AS "x"' in sql_of(con, s)


def test_conditional_split_outputs_in_order():
    con = db(orders=ORDERS)
    s = step(
        "split",
        {
            "type": "conditional_split",
            "input": "orders",
            "outputs": [
                {"name": "big", "condition": "amount >= @limit"},
                {"name": "contoso", "condition": "customer = 'Contoso'"},
            ],
            "default_output": "rest",
        },
    )
    assert s.outputs() == ["split", "split__big", "split__contoso", "split__rest"]
    sql = sql_of(con, s, {"limit"})
    assert "WHEN ifnull((\"amount\" >= :limit), 0) THEN 'big'" in sql
    assert 'CREATE TABLE "split__contoso" AS\nSELECT *\nFROM "orders"\nWHERE NOT ifnull(' in sql
    counts = run(con, s, {"limit": 100})
    assert counts == {"split": 4, "split__big": 1, "split__contoso": 1, "split__rest": 2}
    assert [r[0] for r in rows(con, "split__contoso")] == [3]  # order 1 went to big first
    assert [r[0] for r in rows(con, "split__rest")] == [2, 4]  # NULL amount: not big
    assert [r[-1] for r in rows(con, "split")] == ["big", "rest", "contoso", "rest"]


def test_lookup_first_match_and_null():
    con = db(orders=ORDERS, regions=REGIONS)
    s = step(
        "l",
        {"type": "lookup", "input": "orders", "reference": "regions", "keys": {"region": "region"}},
    )
    sql = sql_of(con, s)
    assert 'LEFT JOIN (SELECT * FROM "regions" WHERE rowid IN (SELECT min(rowid)' in sql
    run(con, s)
    assert [(r[0], r[-1]) for r in rows(con, "l")] == [
        (1, "Ana"),
        (2, "Ben"),
        (3, "Ben"),
        (4, None),
    ]
    assert rows(con, "l__matched") == rows(con, "l")


def test_lookup_all_matches_redirect_and_rename():
    con = db(orders=ORDERS, regions=REGIONS)
    s = step(
        "l",
        {
            "type": "lookup",
            "input": "orders",
            "reference": "regions",
            "keys": {"region": "REGION"},
            "columns": {"boss": "manager"},
            "match": "all",
            "no_match": "redirect",
        },
    )
    assert run(con, s) == {"l": 5, "l__matched": 5, "l__unmatched": 1}
    assert cols(con, "l")[-1] == "boss"
    assert [r[0] for r in rows(con, "l__unmatched")] == [4]


def test_lookup_error_modes():
    con = db(orders=ORDERS, regions=REGIONS)
    nomatch = step(
        "l",
        {
            "type": "lookup",
            "input": "orders",
            "reference": "regions",
            "keys": {"region": "region"},
            "no_match": "error",
        },
    )
    with pytest.raises(StepError, match="1 input rows have no match in 'regions'"):
        run(con, nomatch)
    many = step(
        "m",
        {
            "type": "lookup",
            "input": "orders",
            "reference": "regions",
            "keys": {"region": "region"},
            "match": "error",
        },
    )
    with pytest.raises(StepError, match="2 input rows match more than one row"):
        run(con, many)


def test_lookup_ignore_case_and_column_clash():
    con = db(orders=ORDERS, regions=(["region", "status"], [("north", "x")]))
    s = step(
        "l",
        {
            "type": "lookup",
            "input": "orders",
            "reference": "regions",
            "keys": {"region": "region"},
            "columns": {"status": "status"},
        },
    )
    with pytest.raises(StepError, match="already in 'orders'"):
        run(con, s)
    s = step(
        "l",
        {
            "type": "lookup",
            "input": "orders",
            "reference": "regions",
            "keys": {"region": "region"},
            "ignore_case": True,
        },
    )
    run(con, s)
    assert cols(con, "l") == ORDERS[0]  # status clashes, so nothing new is copied
    s = step(
        "l2",
        {
            "type": "lookup",
            "input": "orders",
            "reference": "regions",
            "keys": {"region": "region"},
            "columns": {"region_status": "status"},
            "ignore_case": True,
        },
    )
    run(con, s)
    assert [r[-1] for r in rows(con, "l2")] == ["x", None, None, None]


def test_sort_and_remove_duplicates():
    con = db(orders=ORDERS)
    s = step("s", {"type": "sort", "input": "orders", "by": ["customer", "amount desc"]})
    assert sql_of(con, s).endswith('ORDER BY "customer", "amount" DESC;')
    run(con, s)
    assert [r[0] for r in rows(con, "s")] == [1, 3, 2, 4]
    dup = db(t=(["a"], [(2,), (1,), (2,)]))
    s = step("u", {"type": "sort", "input": "t", "by": ["a"], "remove_duplicates": True})
    run(dup, s)
    assert rows(dup, "u") == [(1,), (2,)]


def test_aggregate():
    con = db(orders=ORDERS)
    s = step(
        "a",
        {
            "type": "aggregate",
            "input": "orders",
            "group_by": ["customer"],
            "aggregations": [
                {"name": "n", "function": "count_all"},
                {"name": "priced", "function": "count", "column": "amount"},
                {"name": "regions", "function": "count_distinct", "column": "region"},
                {"name": "total", "function": "sum", "column": "amount"},
                {"name": "avg", "function": "avg", "column": "amount"},
                {"name": "lo", "function": "min", "column": "amount"},
                {"name": "hi", "function": "max", "column": "amount"},
            ],
        },
    )
    sql = sql_of(con, s)
    assert 'count(DISTINCT "region") AS "regions"' in sql and sql.endswith('GROUP BY "customer";')
    run(con, s)
    got = {r[0]: r[1:] for r in rows(con, "a")}
    assert got["Contoso"] == (2, 2, 2, 195, 97.5, 75, 120)
    assert got["Northwind"] == (1, 0, 1, None, None, None, None)


def test_merge_join_inner_left_full():
    left = (["id", "name"], [(1, "a"), (2, "b"), (3, "c")])
    right = (["key", "name", "score"], [(1, "x", 10), (3, "z", 30), (4, "w", 40)])
    for join, expected in (
        ("inner", [(1, "a", 10), (3, "c", 30)]),
        ("left", [(1, "a", 10), (2, "b", None), (3, "c", 30)]),
        ("full", [(1, "a", 10), (2, "b", None), (3, "c", 30), (None, None, 40)]),
    ):
        con = db(l=left, r=right)
        s = step(
            "j",
            {
                "type": "merge_join",
                "left": "l",
                "right": "r",
                "join": join,
                "keys": {"id": "key"},
                "right_columns": ["score"],
            },
        )
        run(con, s)
        assert sorted(rows(con, "j"), key=lambda r: (r[0] is None, r[0] or 0)) == expected, join
    con = db(l=left, r=right)
    s = step("j", {"type": "merge_join", "left": "l", "right": "r", "keys": {"id": "key"}})
    assert 'FROM "l" l\nJOIN "r" r\n  ON l."id" = r."key"' in sql_of(con, s)
    run(con, s)
    assert cols(con, "j") == ["id", "name", "key", "score"]  # right 'name' clashes: dropped
    bad = step(
        "k",
        {
            "type": "merge_join",
            "left": "l",
            "right": "r",
            "keys": {"id": "key"},
            "right_columns": ["name"],
        },
    )
    with pytest.raises(StepError, match="clash"):
        run(con, bad)


def test_union_all_with_mapping():
    con = db(a=(["id", "name"], [(1, "x")]), b=(["code", "label", "extra"], [(2, "y", 0)]))
    s = step(
        "u",
        {
            "type": "union_all",
            "inputs": ["a", "b"],
            "mapping": {"b": {"id": "code", "name": "label"}},
        },
    )
    assert sql_of(con, s) == (
        'CREATE TABLE "u" AS\nSELECT "id", "name"\nFROM "a"\nUNION ALL\n'
        'SELECT "code" AS "id", "label" AS "name"\nFROM "b";'
    )
    run(con, s)
    assert rows(con, "u") == [(1, "x"), (2, "y")]
    s = step("v", {"type": "union_all", "inputs": ["a", "b"], "columns": ["name", "extra"]})
    run(con, s)
    assert rows(con, "v") == [("x", None), (None, 0)]


def test_data_conversion_and_cast_alias():
    con = db(t=(["n", "flag", "when_", "price"], [("42", "Yes", "2024-05-06 10:11:12", "3.14159")]))
    s = step(
        "c",
        {
            "type": "cast",
            "input": "t",
            "conversions": [
                {"column": "n", "to": "integer"},
                {"column": "flag", "to": "boolean", "name": "is_flag"},
                {"column": "when_", "to": "date", "name": "day"},
                {"column": "price", "to": "decimal", "scale": 2},
            ],
        },
    )
    assert s.transform.type == "cast"
    run(con, s)
    assert cols(con, "c") == ["n", "flag", "when_", "price", "is_flag", "day"]
    assert rows(con, "c") == [(42, "Yes", "2024-05-06 10:11:12", 3.14, 1, "2024-05-06")]


def test_pivot_and_unpivot():
    con = db(
        sales=(
            ["customer", "quarter", "amount"],
            [
                ("Contoso", "Q1", 10),
                ("Contoso", "Q2", 20),
                ("Contoso", "Q2", 5),
                ("Fabrikam", "Q1", 7),
            ],
        )
    )
    p = step(
        "p",
        {
            "type": "pivot",
            "input": "sales",
            "keys": ["customer"],
            "pivot_column": "quarter",
            "value_column": "amount",
            "values": ["Q1", "Q2"],
            "aggregate": "sum",
            "prefix": "amt_",
        },
    )
    assert (
        'sum(CASE WHEN CAST("quarter" AS TEXT) = \'Q1\' THEN "amount" END) AS "amt_Q1"'
        in sql_of(con, p)
    )
    run(con, p)
    assert rows(con, "p") == [("Contoso", 10, 25), ("Fabrikam", 7, None)]
    u = step(
        "u",
        {
            "type": "unpivot",
            "input": "p",
            "columns": ["amt_Q1", "amt_Q2"],
            "name_column": "quarter",
            "value_column": "amount",
        },
    )
    run(con, u)
    assert rows(con, "u") == [
        ("Contoso", "amt_Q1", 10),
        ("Contoso", "amt_Q2", 25),
        ("Fabrikam", "amt_Q1", 7),
    ]
    u2 = step(
        "u2",
        {
            "type": "unpivot",
            "input": "p",
            "columns": ["amt_Q2"],
            "keep": ["customer"],
            "skip_nulls": False,
        },
    )
    run(con, u2)
    assert rows(con, "u2") == [("Contoso", "amt_Q2", 25), ("Fabrikam", "amt_Q2", None)]


def test_row_count_sets_var():
    con = db(orders=ORDERS)
    params: dict[str, Any] = {}
    s = step("n", {"type": "row_count", "input": "orders", "variable": "orders_seen"})
    assert run(con, s, params) == {"n": 4}
    assert params["orders_seen"] == 4
    d = step("d", {"type": "derived_column", "input": "n", "columns": {"of": "@orders_seen"}})
    run(con, d, params)
    assert {r[-1] for r in rows(con, "d")} == {4}


def test_select_columns():
    con = db(orders=ORDERS)
    s = step(
        "s",
        {
            "type": "select_columns",
            "input": "orders",
            "columns": ["amount", "order_id", "customer"],
            "drop": ["customer"],
            "rename": {"order_id": "id"},
        },
    )
    assert (
        sql_of(con, s)
        == 'CREATE TABLE "s" AS\nSELECT "amount",\n       "order_id" AS "id"\nFROM "orders";'
    )
    run(con, s)
    assert rows(con, "s")[0] == (120, 1)
    bad = step("b", {"type": "select_columns", "input": "orders", "rename": {"customer": "region"}})
    with pytest.raises(StepError, match="same name"):
        run(con, bad)


def test_distinct():
    con = db(t=(["a", "b"], [(1, "x"), (1, "x"), (1, "y"), (2, "y")]))
    run(con, step("d", {"type": "distinct", "input": "t"}))
    assert rows(con, "d") == [(1, "x"), (1, "y"), (2, "y")]
    run(con, step("e", {"type": "distinct", "input": "t", "columns": ["a"]}))
    assert rows(con, "e") == [(1, "x"), (2, "y")]


def test_sample_top_percent_and_seeded_random():
    con = db(t=(["n"], [(i,) for i in range(1, 101)]))
    run(con, step("top", {"type": "sample", "input": "t", "rows": 3}))
    assert rows(con, "top") == [(1,), (2,), (3,)]
    run(con, step("pct", {"type": "sample", "input": "t", "percent": 2.5}))
    assert rows(con, "pct") == [(1,), (2,), (3,)]
    run(con, step("r1", {"type": "sample", "input": "t", "rows": 10, "random": True, "seed": 7}))
    run(con, step("r2", {"type": "sample", "input": "t", "rows": 10, "random": True, "seed": 7}))
    run(con, step("r3", {"type": "sample", "input": "t", "rows": 10, "random": True, "seed": 8}))
    first = rows(con, "r1")
    assert len(first) == 10 and first == rows(con, "r2") and first != rows(con, "r3")
    assert first == sorted(first) and first != rows(con, "top")
    run(con, step("rp", {"type": "sample", "input": "t", "percent": 30, "random": True}))
    assert 15 <= len(rows(con, "rp")) <= 45
    with pytest.raises(ValidationError, match="exactly one of rows or percent"):
        step("x", {"type": "sample", "input": "t"})


def test_unknown_columns_and_need_columns():
    con = db(orders=ORDERS)
    with pytest.raises(StepError, match="column 'nope' is not in 'orders'"):
        run(con, step("s", {"type": "sort", "input": "orders", "by": ["nope"]}))
    with pytest.raises(StepError, match="unknown column \\[nope\\]"):
        run(
            con,
            step("d", {"type": "derived_column", "input": "orders", "columns": {"x": "nope + 1"}}),
        )
    s = step("s", {"type": "sort", "input": "missing", "by": ["a"]})
    with pytest.raises(NeedColumns):
        compile_transform("s", s.transform, lambda t: None)


def test_injection_through_names_is_quoted():
    evil = 'x" FROM orders; DROP TABLE orders; --'
    con = db(orders=(["id", evil], [(1, "v")]))
    s = step("s", {"type": "select_columns", "input": "orders", "rename": {evil: "safe"}})
    run(con, s)
    assert rows(con, "s") == [(1, "v")] and rows(con, "orders") == [(1, "v")]
    with pytest.raises(CompileError):
        compile_transform(
            "d",
            step(
                "d",
                {
                    "type": "derived_column",
                    "input": "orders",
                    "columns": {"y": "id; DROP TABLE orders"},
                },
            ).transform,
            lambda t: ["id"],
        )


def test_step_model_rules():
    with pytest.raises(ValidationError, match="exactly one of sql, transform, script"):
        Step.model_validate(
            {"name": "s", "sql": "SELECT 1", "transform": {"type": "distinct", "input": "t"}}
        )
    with pytest.raises(ValidationError):
        Step.model_validate({"name": "s", "transform": {"type": "nosuch", "input": "t"}})
    with pytest.raises(ValidationError, match="unique"):
        step(
            "s",
            {
                "type": "conditional_split",
                "input": "t",
                "outputs": [{"name": "default", "condition": "1"}],
            },
        )


def test_job_graph_with_outputs_and_vars():
    job = Job.model_validate(
        {
            "job": "contoso",
            "sources": {"orders": {"type": "csv", "path": "orders.csv"}},
            "steps": [
                {"name": "late", "sql": "SELECT * FROM orders WHERE :seen > 0"},
                {
                    "name": "split",
                    "transform": {
                        "type": "conditional_split",
                        "input": "orders",
                        "outputs": [{"name": "big", "condition": "1"}],
                    },
                },
                {
                    "name": "count",
                    "transform": {"type": "row_count", "input": "split.big", "variable": "seen"},
                },
            ],
            "destinations": [{"type": "csv", "from": "split.default", "path": "out.csv"}],
        }
    )
    assert job.destinations[0].from_ == "split__default"
    order = job.execution_order()
    assert order.index("count") < order.index("late")
    assert order.index("split") < order.index("count")
    assert not job.problems()
    with pytest.raises(ValidationError, match="duplicate table name 'split__big'"):
        Job.model_validate(
            {
                "job": "x",
                "sources": {"split__big": {"type": "csv", "path": "a.csv"}},
                "steps": [
                    {
                        "name": "split",
                        "transform": {
                            "type": "conditional_split",
                            "input": "split__big",
                            "outputs": [{"name": "big", "condition": "1"}],
                        },
                    }
                ],
            }
        )
    bad = Job.model_validate(
        {
            "job": "x",
            "sources": {"t": {"type": "csv", "path": "a.csv"}},
            "steps": [{"name": "s", "transform": {"type": "distinct", "input": "t.nope"}}],
        }
    )
    assert bad.problems() == ["step s: unknown table 't__nope'"]
