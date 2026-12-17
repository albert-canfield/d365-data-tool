"""Rows that reached no output: per source, how many of the rows it read made it into a
destination's input.

A source's rows are traced by an id column: the Dataverse primary id when the source has
it, else the first column whose values are all distinct GUIDs, else the first distinct,
never-empty column named like a key (`...id`, `..._key`, `...code`). A row reached an output
when its id is in the input table of a destination that (through the steps) reads the
source, after that destination's `when:` filter. GUIDs are found under any column name, so
renaming the id in a step is fine; other ids only under their own name.

A source whose id column doesn't reach any destination's input at all (no value and no
column of that name) is "not measured": nothing can be said about it.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from typing import Any

from d365tool.jobs.models import DataverseChangesSource, DataverseSource, Job

_GUID = re.compile(
    r"^\{?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}?$"
)
_KEY_NAME = re.compile(r"(?i)(^id$|id$|_key$|^key$|code$)")
# Values sampled to tell whether a column holds GUIDs.
SAMPLE = 20
HINT = "check the steps that read it, or set expect_unused: true on a lookup source"


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _norm(expr: str) -> str:
    return f"lower(trim(CAST({expr} AS TEXT), '{{}} '))"


def _columns(db: sqlite3.Connection, table: str) -> list[str]:
    cur = db.execute(f"SELECT * FROM {_q(table)} LIMIT 0")
    return [d[0] for d in cur.description]


def _tables(db: sqlite3.Connection) -> dict[str, str]:
    rows = db.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
    return {r[0].lower(): r[0] for r in rows}


def _all_guids(db: sqlite3.Connection, table: str, col: str) -> bool:
    vals = [
        r[0]
        for r in db.execute(
            f"SELECT {_q(col)} FROM {_q(table)} WHERE {_q(col)} IS NOT NULL LIMIT {SAMPLE}"
        )
    ]
    return bool(vals) and all(_GUID.match(str(v).strip()) for v in vals)


def _unique(db: sqlite3.Connection, table: str, col: str, rows: int) -> bool:
    n, d = db.execute(
        f"SELECT count({_q(col)}), count(DISTINCT {_norm(_q(col))}) FROM {_q(table)}"
    ).fetchone()
    return n == rows and d == rows


def key_column(
    db: sqlite3.Connection, table: str, rows: int, primary_id: str | None
) -> tuple[str, bool] | None:
    """(id column, holds GUIDs) of a staged source, or None when it has none."""
    cols = _columns(db, table)
    if primary_id:
        for c in cols:
            if c.lower() == primary_id.lower():
                return c, True
    for c in cols:
        if _all_guids(db, table, c) and _unique(db, table, c, rows):
            return c, True
    for c in cols:
        if _KEY_NAME.search(c) and _unique(db, table, c, rows):
            return c, False
    return None


def _upstream(deps: dict[str, set[str]], node: str) -> set[str]:
    seen: set[str] = set()
    todo = [node]
    while todo:
        n = todo.pop()
        for d in deps.get(n, ()):
            if d not in seen:
                seen.add(d)
                todo.append(d)
    return seen


def _reached(
    db: sqlite3.Connection,
    source: str,
    key: str,
    guid: bool,
    inputs: list[tuple[str, str | None]],
    params: dict[str, Any],
) -> tuple[int, bool]:
    """(rows of `source` whose id is in one of the `inputs` (table, when), whether the
    id reaches any of them at all)."""
    keys, seen = "_rowusage_keys", "_rowusage_seen"
    for t in (keys, seen):
        db.execute(f"DROP TABLE IF EXISTS temp.{t}")
        db.execute(f"CREATE TEMP TABLE {t} (k TEXT PRIMARY KEY) WITHOUT ROWID")
    try:
        db.execute(
            f"INSERT OR IGNORE INTO temp.{keys} SELECT {_norm(_q(key))} FROM {_q(source)} "
            f"WHERE {_q(key)} IS NOT NULL"
        )
        carried = False
        for table, when in inputs:
            for c in _columns(db, table):
                same = c.lower() == key.lower()
                if not same and (not guid or not _all_guids(db, table, c)):
                    continue
                carried = carried or same
                sql = (
                    f"INSERT OR IGNORE INTO temp.{seen} SELECT {_norm(_q(c))} FROM {_q(table)} "
                    f"WHERE {_norm(_q(c))} IN temp.{keys}"
                )
                if when:
                    try:
                        db.execute(f"{sql} AND ({when})", params)
                        continue
                    except sqlite3.Error:
                        pass
                db.execute(sql)
        n = db.execute(
            f"SELECT count(*) FROM {_q(source)} WHERE {_norm(_q(key))} IN temp.{seen}"
        ).fetchone()[0]
        return int(n), carried or n > 0
    finally:
        for t in (keys, seen):
            db.execute(f"DROP TABLE IF EXISTS temp.{t}")


def entity_of(src: Any) -> str | None:
    """The root table of a Dataverse source (None for other sources)."""
    if isinstance(src, DataverseChangesSource):
        return src.entity
    if isinstance(src, DataverseSource) and src.fetchxml:
        from xml.etree import ElementTree as ET

        try:
            e = ET.fromstring(src.fetchxml).find("entity")
        except ET.ParseError:
            return None
        return e.get("name") if e is not None else None
    return None


def measure(
    db: sqlite3.Connection,
    job: Job,
    params: dict[str, Any],
    primary_ids: dict[str, str | None],
    log: Callable[[str], None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Source -> {read, reached, unused, key, expect_unused, flagged, note}; `reached` is
    None when it couldn't be measured. Empty when no enabled destination has its input."""
    tables = _tables(db)
    dests = [
        (i, d) for i, d in enumerate(job.destinations) if d.enabled and d.from_.lower() in tables
    ]
    if not dests:
        return {}
    deps = job._deps()
    ups = {i: _upstream(deps, f"dest[{i}]") for i, _ in dests}
    out: dict[str, dict[str, Any]] = {}
    for name, src in job.sources.items():
        table = tables.get(name.lower())
        if table is None:
            continue
        read = int(db.execute(f"SELECT count(*) FROM {_q(table)}").fetchone()[0])
        e: dict[str, Any] = {
            "read": read,
            "reached": None,
            "unused": None,
            "key": None,
            "expect_unused": bool(getattr(src, "expect_unused", False)),
            "flagged": False,
            "note": "",
        }
        out[name] = e
        feeding = [d for i, d in dests if name.lower() in ups[i]]
        if not feeding:
            e["note"] = "no destination reads it"
            continue
        if read == 0:
            e.update(reached=0, unused=0)
            continue
        key = key_column(db, table, read, primary_ids.get(name))
        if key is None:
            e["note"] = "not measured: no id column"
            continue
        col, guid = key
        inputs = list(dict.fromkeys((tables[d.from_.lower()], d.when) for d in feeding))
        reached, carried = _reached(db, table, col, guid, inputs, params)
        e["key"] = col
        if not carried:
            e["note"] = f"not measured: {col} doesn't reach a destination's input"
            continue
        e.update(reached=reached, unused=read - reached)
        if log is not None:
            log(f"source {name}: {reached:,} of {read:,} rows reached an output (by {col})")
    return out


def flag(job: Job, usage: dict[str, dict[str, Any]]) -> list[str]:
    """Mark the sources whose unused share is at least the job's `unused_rows_share`
    (sources expected to be partly unused aside); returns their messages."""
    msgs = []
    for name, e in usage.items():
        read, unused = e.get("read") or 0, e.get("unused")
        if e.get("reached") is None or e.get("expect_unused") or not read or not unused:
            continue
        if unused / read >= job.unused_rows_share - 1e-9:
            e["flagged"] = True
            msgs.append(message(name, e))
    return msgs


def message(name: str, e: dict[str, Any]) -> str:
    return f"source {name}: {e['read']:,} rows read, {e['reached']:,} reached an output; {HINT}"
