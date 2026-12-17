"""SQL safety checks on a step's SQL.

UNION, INTERSECT and EXCEPT combine the SELECTs on each side by position, not by name.
A branch that uses `*` (or `t.*`) takes the table's columns in whatever order the table
has them, so two tables with the same columns in another order, or with a column more,
shift every value after it into the wrong column without an error.

`star_set_mismatches` finds such set operations: it works out every branch's column names
against a SQLite connection whose tables have the columns (the offline check's empty
tables, or the run's staged ones), with `LIMIT 0` so no rows are read.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp


@dataclass
class SetMismatch:
    """Two branches of a set operation that use `*` and whose columns don't line up."""

    op: str
    left: str
    right: str
    left_columns: list[str] | None = None
    right_columns: list[str] | None = None
    unknown: list[str] = field(default_factory=list)

    def message(self, columns: bool = False) -> str:
        head = f"{self.op} combines columns by position: list the columns in each SELECT"
        if self.unknown:
            return f"{head} (the columns of {', '.join(self.unknown)} are unknown)"
        text = f"{head} (tables {self.left} and {self.right} have different columns)"
        if columns and self.left_columns is not None and self.right_columns is not None:
            text += (
                f"; {self.left}: {', '.join(self.left_columns)}; "
                f"{self.right}: {', '.join(self.right_columns)}"
            )
        return text


def _op_name(node: exp.Expression) -> str:
    if isinstance(node, exp.Intersect):
        return "INTERSECT"
    if isinstance(node, exp.Except):
        return "EXCEPT"
    return "UNION" if node.args.get("distinct") else "UNION ALL"


def _unwrap(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Subquery | exp.Paren) and node.this is not None:
        node = node.this
    return node


def _leaves(node: exp.Expression, seen: set[int]) -> list[exp.Expression]:
    """The SELECTs a chain of set operations combines (nested ones flattened)."""
    node = _unwrap(node)
    if isinstance(node, exp.SetOperation):
        seen.add(id(node))
        return _leaves(node.left, seen) + _leaves(node.right, seen)
    return [node]


def _is_star(e: exp.Expression) -> bool:
    return isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star))


def _from_names(sel: exp.Select) -> list[str]:
    """The tables (or subquery aliases) a SELECT's `*` covers."""
    out: list[str] = []
    items: list[Any] = []
    f = sel.args.get("from_") or sel.args.get("from")
    if f is not None:
        items.append(f.this)
    items += [j.this for j in sel.args.get("joins") or []]
    for it in items:
        if isinstance(it, exp.Table):
            out.append(it.name)
        elif it is not None:
            out.append(it.alias_or_name or "a subquery")
    return out


def _star_names(sel: exp.Select) -> list[str]:
    aliases: dict[str, str] = {}
    for t in sel.find_all(exp.Table):
        aliases[(t.alias_or_name or t.name).lower()] = t.name
    names: list[str] = []
    for e in sel.expressions:
        if isinstance(e, exp.Star):
            names += _from_names(sel)
        elif isinstance(e, exp.Column) and isinstance(e.this, exp.Star):
            names.append(aliases.get(e.table.lower(), e.table))
    return list(dict.fromkeys(names)) or _from_names(sel)


def _reads(sel: exp.Expression, ctes: dict[str, exp.Expression]) -> set[str]:
    """Tables a SELECT reads, through the CTEs it names."""
    out: set[str] = set()
    todo = [t.name.lower() for t in sel.find_all(exp.Table)]
    while todo:
        n = todo.pop()
        if n in out:
            continue
        out.add(n)
        body = ctes.get(n)
        if body is not None:
            todo += [t.name.lower() for t in body.find_all(exp.Table)]
    return out


def _wild(sel: exp.Select, width: int) -> set[int]:
    """Output positions whose name doesn't matter (an expression without an alias)."""
    projections = sel.expressions
    stars = [i for i, e in enumerate(projections) if _is_star(e)]
    if len(stars) != 1:
        return set()
    star_width = width - (len(projections) - 1)
    out: set[int] = set()
    pos = 0
    for i, e in enumerate(projections):
        if i == stars[0]:
            pos += star_width
            continue
        if not isinstance(e, exp.Column | exp.Alias):
            out.add(pos)
        pos += 1
    return out


def _columns(
    con: sqlite3.Connection, sel: exp.Select, with_: exp.Expression | None, params: Any
) -> list[str]:
    q = sel.copy()
    if with_ is not None:
        q.set("with_" if "with_" in exp.Select.arg_types else "with", with_.copy())
    q = q.limit(0, copy=False)
    cur = con.execute(q.sql(dialect="sqlite"), params or {})
    try:
        return [d[0] for d in cur.description or []]
    finally:
        cur.close()


def star_set_mismatches(
    sql: str,
    con: sqlite3.Connection,
    params: Any = None,
    unknown: Iterable[str] = (),
) -> list[SetMismatch]:
    """Set operations in `sql` with a branch that uses `*` and branches whose columns
    differ by name or order, or whose tables' columns are `unknown` (lower-case names).
    Anything that can't be worked out is left alone."""
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.SqlglotError:
        return []
    if tree is None:
        return []
    unknown_set = {u.lower() for u in unknown}
    ctes = {c.alias_or_name.lower(): c.this for c in tree.find_all(exp.CTE)}
    with_ = tree.args.get("with_") or tree.args.get("with")
    out: list[SetMismatch] = []
    seen: set[int] = set()
    for node in tree.find_all(exp.SetOperation):
        if id(node) in seen:
            continue
        leaves = _leaves(node, seen)
        if not all(isinstance(x, exp.Select) for x in leaves):
            continue
        sels: list[exp.Select] = leaves  # type: ignore[assignment]
        if not any(_is_star(e) for s in sels for e in s.expressions):
            continue
        op = _op_name(node)
        missing = sorted(
            {t for s in sels if any(_is_star(e) for e in s.expressions) for t in _reads(s, ctes)}
            & unknown_set
        )
        if missing:
            names = {t.name.lower(): t.name for s in sels for t in s.find_all(exp.Table)}
            out.append(SetMismatch(op, "", "", unknown=[names.get(m, m) for m in missing]))
            continue
        try:
            cols = [_columns(con, s, with_, params) for s in sels]
        except (sqlite3.Error, sqlglot.errors.SqlglotError):
            continue
        first = sels[0]
        wild0 = _wild(first, len(cols[0]))
        for s, c in zip(sels[1:], cols[1:], strict=True):
            if len(c) != len(cols[0]):
                continue
            wild = wild0 | _wild(s, len(c))
            differ = any(
                a.lower() != b.lower()
                for i, (a, b) in enumerate(zip(cols[0], c, strict=True))
                if i not in wild
            )
            if differ:
                out.append(
                    SetMismatch(
                        op,
                        " + ".join(_star_names(first)) or "the first SELECT",
                        " + ".join(_star_names(s)) or "the next SELECT",
                        list(cols[0]),
                        list(c),
                    )
                )
                break
    return out
