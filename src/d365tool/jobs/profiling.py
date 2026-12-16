"""Data profiling: per-column statistics, candidate keys and column dependencies of a table
in a SQLite connection (the `profile` step and `d365 data-profile`).

Every statistic is a SQL query over the table, so a large staged table is profiled inside
SQLite without loading it into memory: per column one aggregate pass (non-empty, distinct,
lengths, minimum and maximum), one GROUP BY for the most common values, one for value shapes
and one for patterns. Candidate key pairs and dependencies need one GROUP BY per column pair,
so they look at `max_pair_columns` columns only.

- shape: what a value looks like: integer, decimal, boolean, date, datetime, time, guid,
  email, url, phone, uk_postcode, text (binary for blobs);
- pattern: the value with letters as `A` / `a`, digits as `9`, runs of spaces as one space
  (cut at 40 characters), e.g. `AA9 9AA` for a UK postcode;
- inferred type: the one shape every non-empty value has (integer + decimal is decimal,
  date + datetime is datetime), else text;
- key strength: distinct non-empty values (or value pairs) / rows; 1.0 is a key;
- dependency A -> B with strength s: keeping, for each value of A, its most common B, a
  share s of the rows agree (1.0: A decides B).
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from d365tool.jobs import datafuncs as df
from d365tool.oscompat import atomic_output, atomic_write_text

SHAPES = (
    "integer",
    "decimal",
    "boolean",
    "date",
    "datetime",
    "time",
    "guid",
    "email",
    "url",
    "phone",
    "uk_postcode",
    "text",
    "binary",
)
COLUMN_FIELDS = (
    "column",
    "position",
    "inferred_type",
    "rows",
    "nulls",
    "null_pct",
    "empty",
    "distinct",
    "distinct_pct",
    "min",
    "max",
    "min_length",
    "max_length",
    "key_strength",
    "top_values",
    "patterns",
    "shapes",
)
JSON_FIELDS = ("top_values", "patterns", "shapes")

_INT = re.compile(r"^[+-]?\d+$")
_DEC = re.compile(r"^[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?$")
_GUID = re.compile(r"^\{?[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\}?$")
_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2}|\d{1,2}[/.]\d{1,2}[/.]\d{4})$")
_DATETIME = re.compile(
    r"^(\d{4}-\d{2}-\d{2}|\d{1,2}[/.]\d{1,2}[/.]\d{4})[T ]\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?"
    r"(Z|[+-]\d{2}:?\d{2})?$"
)
_TIME = re.compile(r"^\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?$")
_URL = re.compile(r"^(https?|ftp)://\S+$", re.IGNORECASE)
_BOOL = frozenset(("true", "false", "yes", "no"))


def shape(v: Any) -> str | None:
    """What a value looks like (see the module docstring); None for an empty value."""
    if v is None:
        return None
    if isinstance(v, bytes):
        return "binary"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "integer" if v.is_integer() else "decimal"
    s = str(v).strip()
    if not s:
        return None
    if _INT.match(s):
        return "integer"
    if _DEC.match(s):
        return "decimal"
    if s.lower() in _BOOL:
        return "boolean"
    if _DATE.match(s):
        return "date"
    if _DATETIME.match(s):
        return "datetime"
    if _TIME.match(s):
        return "time"
    if _GUID.match(s):
        return "guid"
    if df.is_email(s):
        return "email"
    if _URL.match(s):
        return "url"
    if df.is_uk_postcode(s):
        return "uk_postcode"
    if sum(ch.isdigit() for ch in s) >= 7 and df.is_phone(s):
        return "phone"
    return "text"


_SPACES = re.compile(r"\s+")


def pattern(v: Any) -> str | None:
    """Letters as A / a, digits as 9, runs of spaces as one space; cut at 40 characters."""
    if v is None:
        return None
    s = _SPACES.sub(" ", str(v).strip())
    if not s:
        return None
    out = []
    for ch in s[:40]:
        if ch.isdigit():
            out.append("9")
        elif ch.isalpha():
            out.append("A" if ch.isupper() else "a")
        else:
            out.append(ch)
    return "".join(out) + ("…" if len(s) > 40 else "")


def inferred_type(shapes: dict[str, int]) -> str | None:
    kinds = set(shapes)
    if not kinds:
        return None
    if len(kinds) == 1:
        return next(iter(kinds))
    if kinds <= {"integer", "decimal"}:
        return "decimal"
    if kinds <= {"date", "datetime"}:
        return "datetime"
    return "text"


@dataclass
class ProfileOptions:
    columns: Sequence[str] = ()
    top: int = 10
    patterns: int = 5
    keys: bool = True
    key_threshold: float = 1.0
    dependencies: bool = True
    dependency_threshold: float = 0.95
    max_pair_columns: int = 12


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _cell(v: Any) -> Any:
    if isinstance(v, bytes):
        return "\\x" + v[:32].hex()
    return v


def _pct(n: int, d: int) -> float:
    return round(100.0 * n / d, 2) if d else 0.0


def table_columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [c[0] for c in con.execute(f"SELECT * FROM {_q(table)} LIMIT 0").description]


def profile_table(con: sqlite3.Connection, table: str, opts: ProfileOptions) -> dict[str, Any]:
    """The profile of `table`: {"table", "rows", "columns": [...], "keys": [...],
    "dependencies": [...]}."""
    con.create_function("profile_shape", 1, shape, deterministic=True)
    con.create_function("profile_pattern", 1, pattern, deterministic=True)
    all_cols = table_columns(con, table)
    if opts.columns:
        low = {c.lower(): c for c in all_cols}
        missing = [c for c in opts.columns if c.lower() not in low]
        if missing:
            raise ValueError(f"column(s) not in '{table}': {', '.join(missing)}")
        cols = [low[c.lower()] for c in opts.columns]
    else:
        cols = all_cols
    t = _q(table)
    rows = int(con.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
    out_cols = [_column(con, t, c, all_cols.index(c) + 1, rows, opts) for c in cols]
    keys: list[dict[str, Any]] = []
    deps: list[dict[str, Any]] = []
    if rows:
        if opts.keys:
            keys = _keys(con, t, out_cols, rows, opts)
        if opts.dependencies:
            deps = _dependencies(con, t, out_cols, rows, opts)
    return {"table": table, "rows": rows, "columns": out_cols, "keys": keys, "dependencies": deps}


def _column(
    con: sqlite3.Connection, t: str, col: str, position: int, rows: int, opts: ProfileOptions
) -> dict[str, Any]:
    c = _q(col)
    text = f"CAST({c} AS TEXT)"
    blank = f"({c} IS NULL OR trim({text}) = '')"
    nonnull, empty, distinct, mn_len, mx_len = con.execute(
        f"SELECT count({c}), "
        f"sum(CASE WHEN {c} IS NOT NULL AND trim({text}) = '' THEN 1 ELSE 0 END), "
        f"count(DISTINCT CASE WHEN {blank} THEN NULL ELSE {c} END), "
        f"min(CASE WHEN {blank} THEN NULL ELSE length({text}) END), "
        f"max(CASE WHEN {blank} THEN NULL ELSE length({text}) END) FROM {t}"
    ).fetchone()
    nulls = rows - int(nonnull or 0)
    empty = int(empty or 0)
    distinct = int(distinct or 0)
    shapes: dict[str, dict[str, Any]] = {}
    for s, n, sample in con.execute(
        f"SELECT profile_shape({c}) AS s, count(*), min({c}) FROM {t} "
        f"WHERE NOT {blank} GROUP BY s ORDER BY count(*) DESC, s"
    ):
        if s is not None:
            shapes[s] = {"count": n, "sample": _cell(sample)}
    typ = inferred_type({k: v["count"] for k, v in shapes.items()})
    if typ in ("integer", "decimal"):
        mn, mx = con.execute(
            f"SELECT min(CAST({c} AS REAL)), max(CAST({c} AS REAL)) FROM {t} WHERE NOT {blank}"
        ).fetchone()
        if typ == "integer" and mn is not None:
            mn, mx = int(mn), int(mx)
    else:
        mn, mx = con.execute(
            f"SELECT min({text}), max({text}) FROM {t} WHERE NOT {blank}"
        ).fetchone()
    top = []
    if opts.top:
        top = [
            {"value": _cell(v), "count": n}
            for v, n in con.execute(
                f"SELECT {c}, count(*) AS n FROM {t} WHERE NOT {blank} GROUP BY {c} "
                f"ORDER BY n DESC, {c} LIMIT {int(opts.top)}"
            )
        ]
    pats = []
    if opts.patterns:
        pats = [
            {"pattern": p, "count": n, "sample": _cell(sample)}
            for p, n, sample in con.execute(
                f"SELECT profile_pattern({c}) AS p, count(*) AS n, min({c}) FROM {t} "
                f"WHERE NOT {blank} GROUP BY p ORDER BY n DESC, p LIMIT {int(opts.patterns)}"
            )
        ]
    return {
        "column": col,
        "position": position,
        "inferred_type": typ,
        "rows": rows,
        "nulls": nulls,
        "null_pct": _pct(nulls + empty, rows),
        "empty": empty,
        "distinct": distinct,
        "distinct_pct": _pct(distinct, rows),
        "min": _cell(mn),
        "max": _cell(mx),
        "min_length": mn_len,
        "max_length": mx_len,
        "key_strength": round(distinct / rows, 4) if rows else None,
        "top_values": top,
        "patterns": pats,
        "shapes": shapes,
    }


def _pair_columns(cols: list[dict[str, Any]], rows: int, opts: ProfileOptions) -> list[str]:
    """Columns worth pairing: neither constant nor empty, most distinct first."""
    useful = [c for c in cols if c["distinct"] > 1 and c["inferred_type"] != "binary"]
    useful.sort(key=lambda c: (-c["distinct"], c["position"]))
    return [c["column"] for c in useful[: opts.max_pair_columns]]


def _keys(
    con: sqlite3.Connection,
    t: str,
    cols: list[dict[str, Any]],
    rows: int,
    opts: ProfileOptions,
) -> list[dict[str, Any]]:
    out = [
        {"columns": [c["column"]], "strength": c["key_strength"]}
        for c in cols
        if c["key_strength"] is not None and c["key_strength"] >= opts.key_threshold
    ]
    if any(k["strength"] >= 1.0 for k in out):
        return out
    cand = [c for c in _pair_columns(cols, rows, opts)]
    for i, a in enumerate(cand):
        for b in cand[i + 1 :]:
            qa, qb = _q(a), _q(b)
            n = con.execute(
                f"SELECT count(*) FROM (SELECT DISTINCT {qa}, {qb} FROM {t} "
                f"WHERE {qa} IS NOT NULL AND {qb} IS NOT NULL)"
            ).fetchone()[0]
            strength = round(n / rows, 4)
            if strength >= opts.key_threshold:
                out.append({"columns": [a, b], "strength": strength})
    out.sort(key=lambda k: (-k["strength"], len(k["columns"])))
    return out


def _dependencies(
    con: sqlite3.Connection,
    t: str,
    cols: list[dict[str, Any]],
    rows: int,
    opts: ProfileOptions,
) -> list[dict[str, Any]]:
    by_name = {c["column"]: c for c in cols}
    cand = [c for c in _pair_columns(cols, rows, opts) if by_name[c]["distinct"] < rows]
    out = []
    for i, a in enumerate(cand):
        for b in cand[i + 1 :]:
            qa, qb = _q(a), _q(b)
            ab, ba, total = con.execute(
                f"WITH g AS (SELECT {qa} AS a, {qb} AS b, count(*) AS n FROM {t} "
                f"WHERE {qa} IS NOT NULL AND {qb} IS NOT NULL GROUP BY {qa}, {qb}) "
                "SELECT (SELECT sum(m) FROM (SELECT max(n) AS m FROM g GROUP BY a)), "
                "(SELECT sum(m) FROM (SELECT max(n) AS m FROM g GROUP BY b)), "
                "(SELECT sum(n) FROM g)"
            ).fetchone()
            if not total:
                continue
            for det, dep, agree in ((a, b, ab), (b, a, ba)):
                if by_name[det]["distinct"] < by_name[dep]["distinct"]:
                    continue
                strength = round(agree / total, 4)
                if strength >= opts.dependency_threshold:
                    out.append({"determinant": det, "dependent": dep, "strength": strength})
    out.sort(key=lambda d: (-d["strength"], d["determinant"], d["dependent"]))
    return out


# The profile as tables (the profile step's outputs) and back


def column_row(c: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(
        json.dumps(c[f], default=str, ensure_ascii=False) if f in JSON_FIELDS else c[f]
        for f in COLUMN_FIELDS
    )


def from_tables(con: sqlite3.Connection, step: str, table: str | None = None) -> dict[str, Any]:
    """The profile a profile step left in its output tables."""
    cur = con.execute(f"SELECT * FROM {_q(step + '__columns')} ORDER BY position")
    names = [d[0] for d in cur.description]
    cols = []
    for row in cur:
        c = dict(zip(names, row, strict=True))
        for f in JSON_FIELDS:
            try:
                c[f] = json.loads(c[f]) if c.get(f) else []
            except ValueError:
                pass
        cols.append(c)
    keys = [
        {"columns": [x.strip() for x in str(cs).split(",")], "strength": s}
        for cs, s in con.execute(f"SELECT columns, strength FROM {_q(step + '__keys')}")
    ]
    deps = [
        {"determinant": a, "dependent": b, "strength": s}
        for a, b, s in con.execute(
            f"SELECT determinant, dependent, strength FROM {_q(step + '__dependencies')}"
        )
    ]
    rows = (
        cols[0]["rows"] if cols else con.execute(f"SELECT count(*) FROM {_q(step)}").fetchone()[0]
    )
    return {
        "table": table or step,
        "rows": rows,
        "columns": cols,
        "keys": keys,
        "dependencies": deps,
    }


def write_profile(profile: dict[str, Any], path: Path) -> None:
    """A .csv file gets a row per column (lists as JSON text); any other gets the JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".csv":
        with atomic_output(path) as tmp, tmp.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(COLUMN_FIELDS)
            for c in profile["columns"]:
                w.writerow(column_row(c))
        return
    atomic_write_text(path, json.dumps(profile, indent=2, default=str, ensure_ascii=False) + "\n")


def summary_lines(profile: dict[str, Any], limit: int = 50) -> list[str]:
    """Short text lines for a terminal or log: a line per column, then keys and dependencies."""
    out = []
    for c in profile["columns"][:limit]:
        top = ", ".join(f"{t['value']} ({t['count']})" for t in c.get("top_values", [])[:3])
        out.append(
            f"{c['column']}: {c.get('inferred_type') or 'empty'}, {c['null_pct']}% empty, "
            f"{c['distinct']} distinct"
            + (f", {c['min']} .. {c['max']}" if c.get("min") is not None else "")
            + (f"; top: {top}" if top else "")
        )
    for k in profile.get("keys", []):
        out.append(f"key: {', '.join(k['columns'])} (strength {k['strength']})")
    for d in profile.get("dependencies", []):
        out.append(f"{d['determinant']} -> {d['dependent']} (strength {d['strength']})")
    return out
