"""Compile transform steps to SQLite SQL.

A transform compiles to one or more `CREATE TABLE ... AS SELECT` statements (the step's
own table first, then its extra outputs), optional checks (a count that must be zero) and,
for row counts, a var to set. Some transforms first make helper TEMP tables (`prep`,
dropped afterwards) or run a Python step (`ops`: fuzzy matching, loading a masking key)
that fills a helper table the SELECTs read. Column names come from the input tables, so compiling
needs a `columns(table)` function; it returns None for a table whose columns aren't
known yet, and compiling then raises `NeedColumns`.

Every name in the generated SQL is quoted, every value is an escaped literal, and
expressions go through `compile_expression`, so nothing a user types is pasted into SQL.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from d365tool.jobs.expressions import Untranslatable, compile_expression, sql_string
from d365tool.jobs.transforms import (
    OUTPUT_SEP,
    Aggregate,
    ConditionalSplit,
    DataConversion,
    DerivedColumn,
    Distinct,
    Lookup,
    MergeJoin,
    Pivot,
    RowCount,
    Sample,
    SelectColumns,
    Sort,
    UnionAll,
    Unpivot,
    parse_sort_key,
    table_ref,
)

ColumnsFn = Callable[[str], list[str] | None]
# Job var names, or names -> values (values give comparisons their type); None: unchecked.
Vars = Collection[str] | Mapping[str, Any] | None
SPLIT_COLUMN = "_output"
SEP = ",\n       "


class CompileError(ValueError):
    pass


class NeedColumns(CompileError):
    """An input's columns are unknown (offline check of a source without a header)."""


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass
class PyOp:
    """Python work a transform does before its SELECTs run (on the step's connection, with
    the job vars); raises ValueError with a message for the user."""

    note: str
    run: Callable[[sqlite3.Connection, Mapping[str, Any]], None]


@dataclass
class Compiled:
    tables: list[tuple[str, str]] = field(default_factory=list)  # (table, SELECT)
    checks: list[tuple[str, str]] = field(default_factory=list)  # (SELECT count, message)
    var: tuple[str, str] | None = None  # (var name, SELECT of the value)
    prep: list[str] = field(default_factory=list)  # helper TEMP tables and indexes, first
    ops: list[PyOp] = field(default_factory=list)  # Python work, after prep
    drop: list[str] = field(default_factory=list)  # helper tables dropped at the end

    @property
    def plain(self) -> bool:
        """Only CREATE TABLE ... AS SELECT statements (can become plain SQL steps)."""
        return not (self.prep or self.ops or self.checks or self.var)

    def sql(self) -> str:
        """The statements as one SQL script (shown as "Generated SQL")."""
        parts = [f"{s};" for s in self.prep]
        parts += [f"-- runs in Python: {op.note}" for op in self.ops]
        parts += [f"CREATE TABLE {q(t)} AS\n{s};" for t, s in self.tables]
        parts += [f"-- must be 0: {m}\n{s};" for s, m in self.checks]
        if self.var:
            parts.append(f"-- sets :{self.var[0]}\n{self.var[1]};")
        parts += [f"DROP TABLE temp.{q(t)};" for t in self.drop]
        return "\n\n".join(parts)


class _Ctx:
    def __init__(self, step: str, columns: ColumnsFn, vars: Vars):
        self.step = step
        self._columns = columns
        self.vars = vars

    def cols(self, table: str) -> list[str]:
        got = self._columns(table_ref(table))
        if got is None:
            raise NeedColumns(f"the columns of '{table}' are not known")
        return list(got)

    def col(self, table: str, cols: list[str], name: str, what: str = "column") -> str:
        if name in cols:
            return name
        low = {c.lower(): c for c in cols}
        if name.lower() in low:
            return low[name.lower()]
        raise CompileError(f"{what} '{name}' is not in '{table}'")

    def expr(self, text: str, cols: list[str], where: str) -> str:
        try:
            return compile_expression(text, cols, self.vars)[0]
        except Untranslatable as e:
            raise CompileError(f"{where}: {e}") from None


def _t(ref: str) -> str:
    return q(table_ref(ref))


def compile_transform(step: str, t: BaseModel, columns: ColumnsFn, vars: Vars = None) -> Compiled:
    """SQL for a transform step named `step`; raises CompileError / NeedColumns."""
    cx = _Ctx(step, columns, vars)
    fn = _COMPILERS.get(type(t))
    if fn is None:
        raise CompileError(f"unknown transform {type(t).__name__}")
    return fn(cx, t)


def _derived(cx: _Ctx, t: DerivedColumn) -> Compiled:
    cols = cx.cols(t.input)
    low = {c.lower(): c for c in cols}
    exprs = {k.strip(): cx.expr(v, cols, k.strip()) for k, v in t.columns.items()}
    replaced = {k: e for k, e in exprs.items() if k.lower() in low}
    added = [(k, e) for k, e in exprs.items() if k.lower() not in low]
    if replaced:
        by_low = {k.lower(): e for k, e in replaced.items()}
        items = [f"{by_low[c.lower()]} AS {q(c)}" if c.lower() in by_low else q(c) for c in cols]
    else:
        items = ["*"]
    items += [f"{e} AS {q(k)}" for k, e in added]
    return Compiled([(cx.step, f"SELECT {SEP.join(items)}\nFROM {_t(t.input)}")])


def _truthy(cond: str) -> str:
    return f"ifnull(({cond}), 0)"


def _split(cx: _Ctx, t: ConditionalSplit) -> Compiled:
    cols = cx.cols(t.input)
    if SPLIT_COLUMN in {c.lower() for c in cols}:
        raise CompileError(f"the input already has a column '{SPLIT_COLUMN}'")
    conds = [(o.name, cx.expr(o.condition, cols, f"output {o.name}")) for o in t.outputs]
    whens = "\n".join(f"  WHEN {_truthy(c)} THEN {sql_string(n)}" for n, c in conds)
    case = f"CASE\n{whens}\n  ELSE {sql_string(t.default_output)}\nEND"
    src = _t(t.input)
    out = Compiled([(cx.step, f"SELECT *,\n{case} AS {q(SPLIT_COLUMN)}\nFROM {src}")])
    prior: list[str] = []
    for n, c in conds:
        where = "\n  AND ".join([f"NOT {_truthy(p)}" for p in prior] + [_truthy(c)])
        out.tables.append((cx.step + OUTPUT_SEP + n, f"SELECT *\nFROM {src}\nWHERE {where}"))
        prior.append(c)
    where = "\n  AND ".join(f"NOT {_truthy(p)}" for p in prior)
    out.tables.append(
        (cx.step + OUTPUT_SEP + t.default_output, f"SELECT *\nFROM {src}\nWHERE {where}")
    )
    return out


def _lookup(cx: _Ctx, t: Lookup) -> Compiled:
    icols, rcols = cx.cols(t.input), cx.cols(t.reference)
    pairs = [
        (cx.col(t.input, icols, a, "key column"), cx.col(t.reference, rcols, b, "key column"))
        for a, b in t.keys.items()
    ]
    ilow = {c.lower() for c in icols}
    if t.columns:
        copy = [(o, cx.col(t.reference, rcols, r)) for o, r in t.columns.items()]
    else:
        keys = {b.lower() for _, b in pairs}
        copy = [(c, c) for c in rcols if c.lower() not in keys and c.lower() not in ilow]
    for o, _ in copy:
        if o.lower() in ilow:
            raise CompileError(f"output column '{o}' is already in '{t.input}'; rename it")

    def eq(a: str, b: str) -> str:
        if t.ignore_case:
            return f"lower(u.{q(a)}) = lower(r.{q(b)})"
        return f"u.{q(a)} = r.{q(b)}"

    on = "\n  AND ".join(eq(a, b) for a, b in pairs)
    ref = _t(t.reference)
    if t.match == "first":
        group = ", ".join(q(b) for _, b in pairs)
        rsrc = (
            f"(SELECT * FROM {ref} WHERE rowid IN (SELECT min(rowid) FROM {ref} GROUP BY {group}))"
        )
    else:
        rsrc = ref
    items = SEP.join(["u.*"] + [f"r.{q(r)} AS {q(o)}" for o, r in copy])
    join = "LEFT JOIN" if t.no_match == "null" else "JOIN"
    src = _t(t.input)
    main = f"SELECT {items}\nFROM {src} u\n{join} {rsrc} r\n  ON {on}"
    out = Compiled([(cx.step, main + "\nORDER BY u.rowid")])
    out.tables.append((cx.step + OUTPUT_SEP + "matched", f"SELECT *\nFROM {q(cx.step)}"))
    missing = f"NOT EXISTS (SELECT 1 FROM {ref} r WHERE {on})"
    unmatched = f"SELECT u.*\nFROM {src} u\nWHERE {missing}"
    if t.no_match == "redirect":
        out.tables.append((cx.step + OUTPUT_SEP + "unmatched", unmatched))
    elif t.no_match == "error":
        out.checks.append(
            (
                f"SELECT count(*)\nFROM {src} u\nWHERE {missing}",
                f"input rows have no match in '{t.reference}'",
            )
        )
    if t.match == "error":
        out.checks.append(
            (
                "SELECT count(*)\n"
                f"FROM {src} u\nWHERE (SELECT count(*) FROM {ref} r WHERE {on}) > 1",
                f"input rows match more than one row of '{t.reference}'",
            )
        )
    return out


def _sort(cx: _Ctx, t: Sort) -> Compiled:
    cols = cx.cols(t.input)
    keys = []
    for item in t.by:
        name, desc = parse_sort_key(item)
        keys.append(q(cx.col(t.input, cols, name)) + (" DESC" if desc else ""))
    distinct = "DISTINCT " if t.remove_duplicates else ""
    return Compiled(
        [(cx.step, f"SELECT {distinct}*\nFROM {_t(t.input)}\nORDER BY {', '.join(keys)}")]
    )


def _aggregate(cx: _Ctx, t: Aggregate) -> Compiled:
    cols = cx.cols(t.input)
    group = [q(cx.col(t.input, cols, g)) for g in t.group_by]
    items = list(group)
    names = {g.lower() for g in t.group_by}
    for a in t.aggregations:
        if a.name.lower() in names:
            raise CompileError(f"output column '{a.name}' is used twice")
        names.add(a.name.lower())
        c = q(cx.col(t.input, cols, a.column)) if a.column else ""
        e = {
            "count_all": "count(*)",
            "count": f"count({c})",
            "count_distinct": f"count(DISTINCT {c})",
        }.get(a.function, f"{a.function}({c})")
        items.append(f"{e} AS {q(a.name)}")
    sql = f"SELECT {SEP.join(items)}\nFROM {_t(t.input)}"
    if group:
        sql += f"\nGROUP BY {', '.join(group)}"
    return Compiled([(cx.step, sql)])


def _merge_join(cx: _Ctx, t: MergeJoin) -> Compiled:
    lcols, rcols = cx.cols(t.left), cx.cols(t.right)
    pairs = [
        (cx.col(t.left, lcols, a, "key column"), cx.col(t.right, rcols, b, "key column"))
        for a, b in t.keys.items()
    ]
    left = [cx.col(t.left, lcols, c) for c in t.left_columns] if t.left_columns else lcols
    taken = {c.lower() for c in left}
    if t.right_columns:
        right = [cx.col(t.right, rcols, c) for c in t.right_columns]
        clash = [c for c in right if c.lower() in taken]
        if clash:
            raise CompileError(
                f"right column(s) {', '.join(clash)} clash with left columns; "
                "rename one side first (select_columns)"
            )
    else:
        right = [c for c in rcols if c.lower() not in taken]
    op = "IS" if t.nulls_equal else "="
    on = "\n  AND ".join(f"l.{q(a)} {op} r.{q(b)}" for a, b in pairs)
    items = [f"l.{q(c)}" for c in left] + [f"r.{q(c)}" for c in right]
    join = {"inner": "JOIN", "left": "LEFT JOIN", "full": "FULL JOIN"}[t.join]
    sql = f"SELECT {SEP.join(items)}\nFROM {_t(t.left)} l\n{join} {_t(t.right)} r\n  ON {on}"
    return Compiled([(cx.step, sql)])


def _union(cx: _Ctx, t: UnionAll) -> Compiled:
    first = cx.cols(t.inputs[0])
    out_cols = list(t.columns) or first
    selects = []
    for ref in t.inputs:
        cols = cx.cols(ref)
        low = {c.lower(): c for c in cols}
        mapping = t.mapping.get(ref) or t.mapping.get(table_ref(ref)) or {}
        for o in mapping:
            if o.lower() not in {c.lower() for c in out_cols}:
                raise CompileError(f"mapping for '{ref}': '{o}' is not an output column")
        mlow = {k.lower(): v for k, v in mapping.items()}
        items = []
        for o in out_cols:
            src = mlow.get(o.lower())
            if src is not None:
                items.append(f"{q(cx.col(ref, cols, src))} AS {q(o)}")
            elif o.lower() in low:
                c = low[o.lower()]
                items.append(q(c) if c == o else f"{q(c)} AS {q(o)}")
            else:
                items.append(f"NULL AS {q(o)}")
        selects.append(f"SELECT {', '.join(items)}\nFROM {_t(ref)}")
    return Compiled([(cx.step, "\nUNION ALL\n".join(selects))])


def conversion_sql(column_sql: str, to: str, scale: int | None = None) -> str:
    if to == "text":
        return f"CAST({column_sql} AS TEXT)"
    if to == "integer":
        return f"CAST({column_sql} AS INTEGER)"
    if to == "real":
        return f"CAST({column_sql} AS REAL)"
    if to == "decimal":
        return f"round(CAST({column_sql} AS REAL), {int(scale or 0)})"
    if to == "boolean":
        return (
            f"CASE WHEN {column_sql} IS NULL THEN NULL "
            f"WHEN lower(trim(CAST({column_sql} AS TEXT))) IN ('true', '1', '-1', 'yes', 'y') "
            "THEN 1 ELSE 0 END"
        )
    return f"{to}({column_sql})"


def _convert(cx: _Ctx, t: DataConversion) -> Compiled:
    cols = cx.cols(t.input)
    low = {c.lower() for c in cols}
    inplace: dict[str, str] = {}
    added: list[tuple[str, str]] = []
    for cv in t.conversions:
        src = cx.col(t.input, cols, cv.column)
        e = conversion_sql(q(src), cv.to, cv.scale)
        if cv.name and cv.name.lower() != src.lower():
            if cv.name.lower() in low:
                raise CompileError(f"output column '{cv.name}' is already in '{t.input}'")
            added.append((cv.name, e))
        else:
            inplace[src.lower()] = e
    items = (
        [f"{inplace[c.lower()]} AS {q(c)}" if c.lower() in inplace else q(c) for c in cols]
        if inplace
        else ["*"]
    )
    items += [f"{e} AS {q(n)}" for n, e in added]
    return Compiled([(cx.step, f"SELECT {SEP.join(items)}\nFROM {_t(t.input)}")])


def _pivot(cx: _Ctx, t: Pivot) -> Compiled:
    cols = cx.cols(t.input)
    keys = [q(cx.col(t.input, cols, k)) for k in t.keys]
    pc = q(cx.col(t.input, cols, t.pivot_column))
    vc = q(cx.col(t.input, cols, t.value_column))
    items = list(keys)
    seen = {k.lower() for k in t.keys}
    for v in t.values:
        name = t.names.get(v) or t.prefix + v
        if not name or name.lower() in seen:
            raise CompileError(f"pivot column name '{name}' is empty or used twice")
        seen.add(name.lower())
        case = f"CASE WHEN CAST({pc} AS TEXT) = {sql_string(v)} THEN {vc} END"
        items.append(f"{t.aggregate}({case}) AS {q(name)}")
    sql = f"SELECT {SEP.join(items)}\nFROM {_t(t.input)}"
    if keys:
        sql += f"\nGROUP BY {', '.join(keys)}"
    return Compiled([(cx.step, sql)])


def _unpivot(cx: _Ctx, t: Unpivot) -> Compiled:
    cols = cx.cols(t.input)
    pivoted = [cx.col(t.input, cols, c) for c in t.columns]
    plow = {c.lower() for c in pivoted}
    keep = (
        [cx.col(t.input, cols, c) for c in t.keep]
        if t.keep
        else [c for c in cols if c.lower() not in plow]
    )
    names = [c.lower() for c in keep] + [t.name_column.lower(), t.value_column.lower()]
    if len(set(names)) != len(names):
        raise CompileError("name_column / value_column clash with kept columns")
    kept = "".join(f"{q(c)}, " for c in keep)
    labels = {k.lower(): v for k, v in t.labels.items()}
    parts = []
    for i, c in enumerate(pivoted):
        where = f" WHERE {q(c)} IS NOT NULL" if t.skip_nulls else ""
        parts.append(
            f"  SELECT rowid AS _r, {i} AS _c, {kept}{sql_string(labels.get(c.lower(), c))} "
            f"AS {q(t.name_column)}, "
            f"{q(c)} AS {q(t.value_column)} FROM {_t(t.input)}{where}"
        )
    outer = SEP.join([q(c) for c in keep] + [q(t.name_column), q(t.value_column)])
    inner = "\n  UNION ALL\n".join(parts)
    return Compiled([(cx.step, f"SELECT {outer}\nFROM (\n{inner}\n)\nORDER BY _r, _c")])


def _row_count(cx: _Ctx, t: RowCount) -> Compiled:
    cx.cols(t.input)
    src = _t(t.input)
    return Compiled(
        [(cx.step, f"SELECT *\nFROM {src}")], var=(t.variable, f"SELECT count(*) FROM {src}")
    )


def _select(cx: _Ctx, t: SelectColumns) -> Compiled:
    cols = cx.cols(t.input)
    base = [cx.col(t.input, cols, c) for c in t.columns] if t.columns else list(cols)
    drop = {cx.col(t.input, cols, c).lower() for c in t.drop}
    base = [c for c in base if c.lower() not in drop]
    rename: dict[str, str] = {}
    for old, new in t.rename.items():
        src = cx.col(t.input, cols, old)
        if src.lower() in drop:
            raise CompileError(f"'{old}' is both dropped and renamed")
        rename[src.lower()] = new
    names = [rename.get(c.lower(), c) for c in base]
    if len({n.lower() for n in names}) != len(names):
        raise CompileError("two output columns have the same name")
    if not names:
        raise CompileError("no columns left")
    items = [q(c) if n == c else f"{q(c)} AS {q(n)}" for c, n in zip(base, names, strict=True)]
    return Compiled([(cx.step, f"SELECT {SEP.join(items)}\nFROM {_t(t.input)}")])


def _distinct(cx: _Ctx, t: Distinct) -> Compiled:
    cols = cx.cols(t.input)
    src = _t(t.input)
    if not t.columns:
        return Compiled([(cx.step, f"SELECT DISTINCT *\nFROM {src}")])
    group = ", ".join(q(cx.col(t.input, cols, c)) for c in t.columns)
    sql = (
        f"SELECT *\nFROM {src}\nWHERE rowid IN (SELECT min(rowid) FROM {src} GROUP BY {group})"
        "\nORDER BY rowid"
    )
    return Compiled([(cx.step, sql)])


def _sample(cx: _Ctx, t: Sample) -> Compiled:
    cx.cols(t.input)
    src = _t(t.input)
    key = f"sample_key({int(t.seed)}, rowid)"
    if t.percent is not None:
        if t.random:
            sql = f"SELECT *\nFROM {src}\nWHERE {key} < {float(t.percent) / 100!r}\nORDER BY rowid"
        else:
            pct = float(t.percent)
            n = f"(SELECT CAST(ceiling(count(*) * {pct!r} / 100.0) AS INTEGER) FROM {src})"
            sql = f"SELECT *\nFROM {src}\nORDER BY rowid\nLIMIT {n}"
    elif t.random:
        sql = (
            f"SELECT *\nFROM {src}\nWHERE rowid IN "
            f"(SELECT rowid FROM {src} ORDER BY {key} LIMIT {int(t.rows or 0)})\nORDER BY rowid"
        )
    else:
        sql = f"SELECT *\nFROM {src}\nORDER BY rowid\nLIMIT {int(t.rows or 0)}"
    return Compiled([(cx.step, sql)])


_COMPILERS: dict[type, Callable[[_Ctx, BaseModel], Compiled]] = {
    DerivedColumn: _derived,  # type: ignore[dict-item]
    ConditionalSplit: _split,  # type: ignore[dict-item]
    Lookup: _lookup,  # type: ignore[dict-item]
    Sort: _sort,  # type: ignore[dict-item]
    Aggregate: _aggregate,  # type: ignore[dict-item]
    MergeJoin: _merge_join,  # type: ignore[dict-item]
    UnionAll: _union,  # type: ignore[dict-item]
    DataConversion: _convert,  # type: ignore[dict-item]
    Pivot: _pivot,  # type: ignore[dict-item]
    Unpivot: _unpivot,  # type: ignore[dict-item]
    RowCount: _row_count,  # type: ignore[dict-item]
    SelectColumns: _select,  # type: ignore[dict-item]
    Distinct: _distinct,  # type: ignore[dict-item]
    Sample: _sample,  # type: ignore[dict-item]
}

# The data transforms (compare, mask, fuzzy matching, ...) live in their own module.
from d365tool.jobs.compile_data import COMPILERS as _DATA_COMPILERS  # noqa: E402

_COMPILERS.update(_DATA_COMPILERS)

from d365tool.jobs.compile_quality import COMPILERS as _QUALITY_COMPILERS  # noqa: E402

_COMPILERS.update(_QUALITY_COMPILERS)

from d365tool.jobs.compile_adjust import COMPILERS as _ADJUST_COMPILERS  # noqa: E402

_COMPILERS.update(_ADJUST_COMPILERS)
