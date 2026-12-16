"""Run data-quality checks (`checks:` on sources, steps and the job) against the staging
database. Every check is one or two SQL queries, so it costs no memory however big the
table is; only the `sample` of failing rows is read into Python.
"""

from __future__ import annotations

import csv
import re
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from d365tool.jobs.expressions import Untranslatable, compile_expression
from d365tool.jobs.models import Check, parse_age, sql_tables
from d365tool.oscompat import atomic_output


class CheckResult(BaseModel):
    node: str  # e.g. "source:people", "step:clean", "job"
    table: str | None
    check: str  # label
    type: str
    severity: str
    passed: bool
    failing: int = 0
    message: str = ""
    sample_file: str | None = None


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _resolve(con: sqlite3.Connection, name: str) -> str | None:
    row = con.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND lower(name)=?",
        (name.lower(),),
    ).fetchone()
    return str(row[0]) if row else None


def _columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [c[0] for c in con.execute(f"SELECT * FROM {q(table)} LIMIT 0").description]


def _col(cols: list[str], name: str, table: str) -> str:
    low = {c.lower(): c for c in cols}
    if name.lower() not in low:
        raise ValueError(f"column '{name}' not in {table}")
    return low[name.lower()]


def _empty(col: str, alias: str = "") -> str:
    ref = alias + q(col)
    return f"({ref} IS NULL OR CAST({ref} AS TEXT) = '')"


def _parse_ts(v: Any) -> datetime | None:
    if v is None or v == "":
        return None
    if isinstance(v, int | float):
        return datetime.fromtimestamp(float(v), UTC)
    text = str(v).strip().replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def check_tables(check: Check, owner: str | None) -> set[str]:
    """Lower-cased tables a check reads (its own and, for references / sql, the others)."""
    out = {owner.lower()} if owner else set()
    if check.table:
        out.add(check.table.lower())
    if check.type == "references" and check.to:
        out.add(check.to.rsplit(".", 1)[0].lower())
    if check.type == "sql" and check.sql:
        try:
            out |= sql_tables(check.sql)
        except Exception:
            pass
    return out


def failing_query(
    con: sqlite3.Connection, check: Check, table: str | None, vars: Mapping[str, Any]
) -> tuple[str | None, str]:
    """(SELECT of the failing rows or None, description) for a check; raises ValueError."""
    t = check.type
    if t == "sql":
        assert check.sql is not None
        return check.sql.strip().rstrip(";"), "rows returned by the query"
    if table is None:
        raise ValueError("no table to check")
    real = _resolve(con, table)
    if real is None:
        raise ValueError(f"table '{table}' doesn't exist")
    cols = _columns(con, real)
    src = q(real)
    if t == "row_count":
        return None, "row count"
    if t == "not_null":
        names = [_col(cols, c, real) for c in check.columns]
        cond = " OR ".join(_empty(c) for c in names)
        return f"SELECT * FROM {src} WHERE {cond}", f"rows with empty {', '.join(names)}"
    if t == "unique":
        names = [_col(cols, c, real) for c in check.columns]
        key = ", ".join(q(c) for c in names)
        notnull = " AND ".join(f"{q(c)} IS NOT NULL" for c in names)
        sql = (
            f"SELECT * FROM {src} WHERE ({key}) IN (SELECT {key} FROM {src} WHERE {notnull} "
            f"GROUP BY {key} HAVING count(*) > 1)"
            if len(names) > 1
            else f"SELECT * FROM {src} WHERE {q(names[0])} IN (SELECT {q(names[0])} FROM {src} "
            f"WHERE {notnull} GROUP BY {q(names[0])} HAVING count(*) > 1)"
        )
        return sql, f"rows sharing a {', '.join(names)} value"
    if t == "accepted_values":
        assert check.column is not None
        c = _col(cols, check.column, real)
        vals = ", ".join("'" + str(_text(v)).replace("'", "''") + "'" for v in check.values)
        return (
            f"SELECT * FROM {src} WHERE NOT {_empty(c)} AND CAST({q(c)} AS TEXT) NOT IN ({vals})",
            f"rows whose {c} is not one of the accepted values",
        )
    if t == "references":
        assert check.column is not None and check.to is not None
        c = _col(cols, check.column, real)
        other, _, ocol = check.to.rpartition(".")
        oreal = _resolve(con, other)
        if oreal is None:
            raise ValueError(f"referenced table '{other}' doesn't exist yet")
        oc = _col(_columns(con, oreal), ocol, oreal)
        idx = q(f"ix_{oreal}_{oc}_ref")
        con.execute(
            f"CREATE INDEX IF NOT EXISTS {idx} ON {q(oreal)} (lower(CAST({q(oc)} AS TEXT)))"
        )
        return (
            f"SELECT s.* FROM {src} s WHERE NOT {_empty(c, 's.')} AND NOT "
            f"EXISTS (SELECT 1 FROM {q(oreal)} o WHERE lower(CAST(o.{q(oc)} AS TEXT)) = "
            f"lower(CAST(s.{q(c)} AS TEXT)))",
            f"rows whose {c} is not in {oreal}.{oc}",
        )
    if t == "expression":
        assert check.expression is not None
        try:
            sql, _ = compile_expression(check.expression, cols, dict(vars))
        except Untranslatable as e:
            raise ValueError(f"expression: {e}") from None
        return f"SELECT * FROM {src} WHERE NOT ifnull(({sql}), 0)", "rows where it doesn't hold"
    if t == "freshness":
        return None, "newest value"
    raise ValueError(f"unknown check type {t}")


def _text(v: Any) -> Any:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def run_check(
    con: sqlite3.Connection,
    check: Check,
    *,
    node: str,
    table: str | None,
    vars: Mapping[str, Any],
    sample_dir: Path | None = None,
    now: datetime | None = None,
) -> CheckResult:
    """Run one check; a check that can't run (missing column, bad SQL) fails with why."""
    res = CheckResult(
        node=node,
        table=table,
        check=check.label,
        type=check.type,
        severity=check.severity,
        passed=False,
    )
    params = dict(vars)
    try:
        select, what = failing_query(con, check, table, vars)
        if check.type == "row_count":
            real = _resolve(con, table or "")
            assert real is not None
            n = int(con.execute(f"SELECT count(*) FROM {q(real)}").fetchone()[0])
            lo, hi = check.min, check.max
            res.passed = (lo is None or n >= lo) and (hi is None or n <= hi)
            bounds = " and ".join(
                x for x in (f">= {lo}" if lo is not None else "", f"<= {hi}" if hi else "") if x
            )
            res.message = f"{n} rows" + ("" if res.passed else f"; expected {bounds}")
            return res
        if check.type == "freshness":
            real = _resolve(con, table or "")
            assert real is not None and check.column and check.max_age
            c = _col(_columns(con, real), check.column, real)
            newest = None
            for (v,) in con.execute(
                f"SELECT {q(c)} FROM {q(real)} WHERE NOT {_empty(c)} ORDER BY {q(c)} DESC LIMIT 1"
            ):
                newest = _parse_ts(v)
            if newest is None:
                res.message = f"no dates in {c}"
                return res
            age = ((now or datetime.now(UTC)) - newest).total_seconds()
            res.passed = age <= parse_age(check.max_age)
            res.message = f"newest {c} is {newest.isoformat()} ({_age(age)} old)" + (
                "" if res.passed else f"; max_age {check.max_age}"
            )
            return res
        assert select is not None
        n = int(con.execute(f"SELECT count(*) FROM ({select})", params).fetchone()[0])
        res.failing = n
        res.passed = n == 0
        res.message = "ok" if n == 0 else f"{n} {what}"
        if n and check.sample and sample_dir is not None:
            res.sample_file = str(_save_sample(con, select, params, check, node, sample_dir))
    except (ValueError, sqlite3.Error) as e:
        res.message = f"could not run: {e}"
    return res


def _age(seconds: float) -> str:
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if abs(seconds) >= n:
            return f"{seconds / n:.1f}{unit}"
    return f"{seconds:.0f}s"


def _save_sample(
    con: sqlite3.Connection,
    select: str,
    params: dict[str, Any],
    check: Check,
    node: str,
    folder: Path,
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w.-]+", "_", f"{node.split(':', 1)[-1]}.{check.label}")
    path = folder / f"{safe}.csv"
    cur = con.execute(f"SELECT * FROM ({select}) LIMIT {int(check.sample)}", params)
    names = [c[0] for c in cur.description]
    with atomic_output(path) as tmp, tmp.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(names)
        while True:
            rows = cur.fetchmany(1000)
            if not rows:
                break
            w.writerows(rows)
    return path
