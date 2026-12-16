"""Compile the data-quality transforms (slowly changing dimension, profile, net changes) to
SQLite SQL. Same rules as `d365tool.jobs.compile` and `compile_data`: names quoted, values
escaped literals, helper tables TEMP `_d365tmp_<step>_...` dropped after the step.

`net_changes` compares with the previous snapshot in the table `_d365snap_<step>`: the
runner fills it from the store before the step runs (`d365tool.jobs.snapshots`); elsewhere
(preview, offline check, first run) it is empty, so every row is new.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel

from d365tool.jobs import datafuncs as df
from d365tool.jobs.compile import SEP, Compiled, CompileError, PyOp, _Ctx, _t, q
from d365tool.jobs.compile_data import _free, _lit, _tmp
from d365tool.jobs.expressions import sql_string
from d365tool.jobs.transforms import OUTPUT_SEP, NetChanges, Profile, Scd, table_ref

SNAPSHOT_PREFIX = "_d365snap_"


def snapshot_table(step: str) -> str:
    return SNAPSHOT_PREFIX + step


def _flags(t: Scd) -> int:
    return (
        (df.IGNORE_CASE if t.ignore_case else 0)
        | (df.WHITESPACE if t.ignore_whitespace else 0)
        | (df.EMPTY_NULL if t.empty_as_null else 0)
    )


def _truthy(v: str) -> str:
    return (
        f"(CASE WHEN {v} IS NULL THEN 0 WHEN lower(trim(CAST({v} AS TEXT))) "
        "IN ('1', '-1', 'true', 'yes', 'y') THEN 1 ELSE 0 END)"
    )


def _blank(v: str) -> str:
    return f"({v} IS NULL OR trim(CAST({v} AS TEXT)) = '')"


def _changes(names: list[tuple[int, str]]) -> str:
    if not names:
        return "NULL"
    parts = " || ".join(
        f"CASE WHEN _a{i} THEN {sql_string(', ' + n)} ELSE '' END" for i, n in names
    )
    return f"nullif(substr({parts}, 3), '')"


# Slowly changing dimension


def _scd(cx: _Ctx, t: Scd) -> Compiled:
    icols, dcols = cx.cols(t.input), cx.cols(t.dimension)
    keys = [
        (cx.col(t.input, icols, k, "key column"), cx.col(t.dimension, dcols, k, "key column"))
        for k in t.keys
    ]
    attrs = [
        (
            cx.col(t.input, icols, c, "attribute column"),
            cx.col(t.dimension, dcols, c, "attribute column"),
            kind,
        )
        for c, kind in t.columns.items()
    ]

    def dim(name: str | None, what: str) -> str | None:
        return cx.col(t.dimension, dcols, name, what) if name else None

    cur = dim(t.current_column, "current_column")
    start = dim(t.start_column, "start_column")
    end = dim(t.end_column, "end_column")
    sk = dim(t.surrogate_key, "surrogate_key")
    infc = dim(t.inferred_column, "inferred_column")
    _free(cx, t.input, icols, [t.action_column, t.changes_column])
    if t.changes_column and t.changes_column.lower() == t.action_column.lower():
        raise CompileError("action_column and changes_column are the same")
    flags = _flags(t)
    src, ref = _t(t.input), _t(t.dimension)
    ku, kd, p0, pairs = (q(_tmp(cx, s)) for s in ("ku", "kd", "p0", "p"))
    kcols = [f"_k{i}" for i in range(len(keys))]

    if cur:
        current = f"same(d.{q(cur)}, {_lit(_flag_value(t.current_value))}, 0)"
    elif end:
        current = _blank(f"d.{q(end)}")
    else:
        current = "1"
    compared = [(i, a, b, k) for i, (a, b, k) in enumerate(attrs)]
    if t.fixed_change == "ignore":
        compared = [x for x in compared if x[3] != "fixed"]
    diffs = [f"NOT same(u.{q(a)}, d.{q(b)}, {flags}) AS _a{i}" for i, a, b, _ in compared]
    if not t.inferred_member:
        inferred = "0"
    elif infc:
        inferred = _truthy(f"d.{q(infc)}")
    else:
        tracked = [b for _, b, k in attrs if k != "fixed"]
        inferred = " AND ".join(_blank(f"d.{q(b)}") for b in tracked) if tracked else "0"

    def any_of(kind: str) -> str:
        got = [f"_a{i}" for i, _, _, k in compared if k == kind]
        return " OR ".join(got) if got else "0"

    prep = [
        f"CREATE TEMP TABLE {ku} AS\nSELECT rowid AS _rid, "
        + ", ".join(
            f"key_text({q(a)}, {flags}) AS {k}" for (a, _), k in zip(keys, kcols, strict=True)
        )
        + f"\nFROM {src}",
        f"CREATE TEMP TABLE {kd} AS\nSELECT d.rowid AS _rid, "
        + ", ".join(
            f"key_text(d.{q(b)}, {flags}) AS {k}" for (_, b), k in zip(keys, kcols, strict=True)
        )
        + f"\nFROM {ref} d\nWHERE {current}",
        f"CREATE INDEX {q(_tmp(cx, 'kd_ix'))} ON {kd} ({', '.join(kcols)})",
        f"CREATE TEMP TABLE {p0} AS\nSELECT ku._rid AS _u, kd._rid AS _d, "
        + SEP.join([*diffs, f"{inferred} AS _inf"])
        + f"\nFROM {ku} ku\nJOIN {kd} kd ON "
        + " AND ".join(f"kd.{k} = ku.{k}" for k in kcols)
        + f"\nJOIN {src} u ON u.rowid = ku._rid\nJOIN {ref} d ON d.rowid = kd._rid",
        f"CREATE TEMP TABLE {pairs} AS\nSELECT _u, _d, _inf,\n"
        f"  ({any_of('fixed')}) AS _fx, ({any_of('changing')}) AS _c, "
        f"({any_of('historical')}) AS _h,\n"
        "  CASE WHEN _inf THEN 'inferred' "
        f"WHEN {any_of('fixed')} THEN 'fixed' "
        f"WHEN {any_of('historical')} THEN 'type2' "
        f"WHEN {any_of('changing')} THEN 'type1' ELSE 'unchanged' END AS _act,\n"
        f"  {_changes([(i, a) for i, a, _, _ in compared])} AS _chg\nFROM {p0}",
        f"CREATE INDEX {q(_tmp(cx, 'p_ix'))} ON {pairs} (_u)",
    ]
    out = Compiled(prep=prep, drop=[_tmp(cx, s) for s in ("ku", "kd", "p0", "p")])

    if t.effective_date:
        e = cx.expr(t.effective_date, icols, "effective_date")
        eff = f"(SELECT {e} FROM {src} WHERE rowid = {{rid}})"
    else:
        eff = "run_info('run_started')"

    def with_input(extra: dict[str, str], rid: str = "u.rowid") -> list[str]:
        """Input columns (replaced where `extra` names them), then the other `extra` ones."""
        low = {k.lower(): (k, v.replace("{rid}", rid)) for k, v in extra.items()}
        items = [
            f"{low[c.lower()][1]} AS {q(c)}" if c.lower() in low else f"u.{q(c)}" for c in icols
        ]
        ilow = {c.lower() for c in icols}
        items += [f"{v} AS {q(k)}" for k, v in low.values() if k.lower() not in ilow]
        return items

    version: dict[str, str] = {}
    if cur:
        version[cur] = _lit(_flag_value(t.current_value))
    if start:
        version[start] = eff
    if end:
        version[end] = "NULL"
    ident = {sk: f"d.{q(sk)}"} if sk else {}
    act = q(t.action_column)
    own_items = ["u.*", f"coalesce(p._act, 'new') AS {act}"]
    if t.changes_column:
        own_items.append(f"p._chg AS {q(t.changes_column)}")
    base = f"FROM {pairs} p\nJOIN {src} u ON u.rowid = p._u"
    with_dim = base + f"\nJOIN {ref} d ON d.rowid = p._d"
    order = "\nORDER BY p._u"
    type1_where = "p._act = 'type1'"
    if t.update_all_history:
        type1_where += " OR (p._act = 'type2' AND p._c)"
    inferred_extra = dict(ident)
    if infc:
        inferred_extra[infc] = "0"
    expire: dict[str, str] = {}
    if cur:
        expire[cur] = _lit(_flag_value(t.expired_value))
    if end:
        expire[end] = eff.replace("{rid}", "p._u")
    expire_items = [f"{expire[c]} AS {q(c)}" if c in expire else f"d.{q(c)}" for c in dcols]
    fixed_items = ["u.*"] + ([f"p._chg AS {q(t.changes_column)}"] if t.changes_column else [])
    out.tables = [
        (
            cx.step,
            f"SELECT {SEP.join(own_items)}\nFROM {src} u\nLEFT JOIN {pairs} p ON p._u = u.rowid"
            "\nORDER BY u.rowid",
        ),
        (
            cx.step + OUTPUT_SEP + "new",
            f"SELECT {SEP.join(with_input(version))}\nFROM {src} u"
            f"\nWHERE u.rowid NOT IN (SELECT _u FROM {pairs})\nORDER BY u.rowid",
        ),
        (
            cx.step + OUTPUT_SEP + "type1",
            f"SELECT {SEP.join(with_input(ident))}\n{with_dim}\nWHERE {type1_where}{order}",
        ),
        (
            cx.step + OUTPUT_SEP + "expire",
            f"SELECT {SEP.join(expire_items)}\n{with_dim}\nWHERE p._act = 'type2'{order}",
        ),
        (
            cx.step + OUTPUT_SEP + "type2",
            f"SELECT {SEP.join(with_input(version))}\n{base}\nWHERE p._act = 'type2'{order}",
        ),
        (
            cx.step + OUTPUT_SEP + "inferred",
            f"SELECT {SEP.join(with_input(inferred_extra))}\n{with_dim}"
            f"\nWHERE p._act = 'inferred'{order}",
        ),
        (
            cx.step + OUTPUT_SEP + "fixed",
            f"SELECT {SEP.join(fixed_items)}\n{base}\nWHERE p._act = 'fixed'{order}",
        ),
        (
            cx.step + OUTPUT_SEP + "unchanged",
            f"SELECT u.*\n{base}\nWHERE p._act = 'unchanged'{order}",
        ),
    ]
    out.checks.append(
        (
            f"SELECT count(*) FROM (SELECT _u FROM {pairs} GROUP BY _u HAVING count(*) > 1)",
            f"input rows match more than one current row of '{t.dimension}'; the business "
            "key must be unique among current rows",
        )
    )
    knull = " OR ".join(f"{k} IS NULL" for k in kcols)
    out.checks.append(
        (
            f"SELECT count(*) FROM (SELECT 1 FROM {ku} WHERE NOT ({knull}) "
            f"GROUP BY {', '.join(kcols)} HAVING count(*) > 1)",
            "business keys appear on more than one input row; dedupe the input first",
        )
    )
    if t.fixed_change == "fail":
        out.checks.append(
            (
                f"SELECT count(*) FROM {pairs} WHERE _act = 'fixed'",
                "input rows change a fixed attribute (fixed_change: fail)",
            )
        )
    return out


def _flag_value(v: Any) -> Any:
    return int(v) if isinstance(v, bool) else v


# Profile


def _profile(cx: _Ctx, t: Profile) -> Compiled:
    from d365tool.jobs import profiling

    cols = cx.cols(t.input)
    chosen = [cx.col(t.input, cols, c) for c in t.columns]
    tmp = {k: _tmp(cx, k) for k in ("cols", "keys", "deps")}
    opts = profiling.ProfileOptions(
        columns=chosen,
        top=t.top,
        patterns=t.patterns,
        keys=t.keys,
        key_threshold=t.key_threshold,
        dependencies=t.dependencies,
        dependency_threshold=t.dependency_threshold,
        max_pair_columns=t.max_pair_columns,
    )

    def run(con: sqlite3.Connection, params: Mapping[str, Any]) -> None:
        got = profiling.profile_table(con, table_ref(t.input), opts)
        fields = ", ".join(q(f) for f in profiling.COLUMN_FIELDS)
        marks = ", ".join(["?"] * len(profiling.COLUMN_FIELDS))
        for name in tmp.values():
            con.execute(f"DROP TABLE IF EXISTS temp.{q(name)}")
        con.execute(f"CREATE TEMP TABLE {q(tmp['cols'])} ({fields})")
        con.executemany(
            f"INSERT INTO {q(tmp['cols'])} VALUES ({marks})",
            (profiling.column_row(c) for c in got["columns"]),
        )
        con.execute(f"CREATE TEMP TABLE {q(tmp['keys'])} (columns, size, strength)")
        con.executemany(
            f"INSERT INTO {q(tmp['keys'])} VALUES (?, ?, ?)",
            ((", ".join(k["columns"]), len(k["columns"]), k["strength"]) for k in got["keys"]),
        )
        con.execute(f"CREATE TEMP TABLE {q(tmp['deps'])} (determinant, dependent, strength)")
        con.executemany(
            f"INSERT INTO {q(tmp['deps'])} VALUES (?, ?, ?)",
            ((d["determinant"], d["dependent"], d["strength"]) for d in got["dependencies"]),
        )

    out = Compiled(
        [
            (cx.step, f"SELECT *\nFROM {_t(t.input)}"),
            (cx.step + OUTPUT_SEP + "columns", f"SELECT *\nFROM {q(tmp['cols'])}"),
            (cx.step + OUTPUT_SEP + "keys", f"SELECT *\nFROM {q(tmp['keys'])}"),
            (cx.step + OUTPUT_SEP + "dependencies", f"SELECT *\nFROM {q(tmp['deps'])}"),
        ],
        drop=list(tmp.values()),
    )
    out.ops.append(PyOp(f"profile '{t.input}' into {', '.join(tmp.values())}", run))
    return out


# Net changes


def _net_flags(t: NetChanges) -> tuple[int, int]:
    """(fingerprint flags, key flags)."""
    fp = (
        (df.TRIM if t.trim else 0)
        | (df.IGNORE_CASE if t.ignore_case else 0)
        | (df.NUMBERS if t.normalize_numbers else 0)
        | (df.EMPTY_NULL if t.empty_as_null else 0)
    )
    key = (df.IGNORE_CASE if t.ignore_case else 0) | (df.WHITESPACE if t.trim else 0)
    return fp, key


def _net_changes(cx: _Ctx, t: NetChanges) -> Compiled:
    cols = cx.cols(t.input)
    keys = [cx.col(t.input, cols, k, "key column") for k in t.keys]
    klow = {k.lower() for k in keys}
    hashed = (
        [cx.col(t.input, cols, c) for c in t.columns]
        if t.columns
        else [c for c in cols if c.lower() not in klow]
    )
    _free(cx, t.input, cols, [t.change_column])
    fp, kf = _net_flags(t)
    src, cur, prev = _t(t.input), q(_tmp(cx)), q(snapshot_table(cx.step))
    key = "json_array(" + ", ".join(f"key_text({q(k)}, {kf})" for k in keys) + ")"
    vals = "json_array(" + ", ".join(q(k) for k in keys) + ")"
    digest = f"fingerprint('sha256', {fp}" + "".join(f", {q(c)}" for c in hashed) + ")"
    bad = " OR ".join(f"key_text({q(k)}, {kf}) IS NULL" for k in keys)
    prep = [
        f"CREATE TEMP TABLE {cur} AS\nSELECT rowid AS _rid, {key} AS _key, {vals} AS _vals, "
        f"{digest} AS _hash, ({bad}) AS _bad\nFROM {src}",
        f"CREATE INDEX {q(_tmp(cx, 'ix'))} ON {cur} (_key)",
    ]
    snap = snapshot_table(cx.step)

    def ensure(con: sqlite3.Connection, params: Mapping[str, Any]) -> None:
        con.execute(
            f"CREATE TABLE IF NOT EXISTS {q(snap)} (_key TEXT PRIMARY KEY, _vals TEXT, _hash TEXT)"
        )

    ch = q(t.change_column)
    joined = (
        f"FROM {src} u\nJOIN {cur} c ON c._rid = u.rowid\nLEFT JOIN {prev} p ON p._key = c._key"
    )
    status = (
        f"CASE WHEN p._key IS NULL THEN 'insert' WHEN p._hash = c._hash THEN 'unchanged' "
        f"ELSE 'update' END AS {ch}"
    )
    gone = f"p._key NOT IN (SELECT _key FROM {cur})" if t.detect_deletes else "0"
    key_items = [f"json_extract(p._vals, '$[{i}]') AS {q(k)}" for i, k in enumerate(keys)]
    pos = {k: i for i, k in enumerate(keys)}
    as_input = [
        f"json_extract(p._vals, '$[{pos[c]}]') AS {q(c)}" if c in pos else f"NULL AS {q(c)}"
        for c in cols
    ]
    snapshot_sql = f"SELECT _key, _vals, _hash\nFROM {cur}"
    if not t.detect_deletes:
        snapshot_sql += (
            f"\nUNION ALL\nSELECT _key, _vals, _hash\nFROM {prev}\n"
            f"WHERE _key NOT IN (SELECT _key FROM {cur})"
        )
    out = Compiled(prep=prep, drop=[_tmp(cx)])
    out.ops.append(PyOp(f"make sure the previous snapshot {snap} exists", ensure))
    out.tables = [
        (
            cx.step,
            f"SELECT * FROM (\n  SELECT u.*, {status}\n  {joined}\n  ORDER BY u.rowid\n)"
            f"\nUNION ALL\nSELECT * FROM (\n  SELECT {', '.join(as_input)}, 'delete'"
            f"\n  FROM {prev} p\n  WHERE {gone}\n  ORDER BY p._key\n)",
        ),
        (
            cx.step + OUTPUT_SEP + "inserted",
            f"SELECT u.*\n{joined}\nWHERE p._key IS NULL\nORDER BY u.rowid",
        ),
        (
            cx.step + OUTPUT_SEP + "updated",
            f"SELECT u.*\n{joined}\nWHERE p._hash <> c._hash\nORDER BY u.rowid",
        ),
        (
            cx.step + OUTPUT_SEP + "deleted",
            f"SELECT {', '.join(key_items)}\nFROM {prev} p\nWHERE {gone}\nORDER BY p._key",
        ),
        (
            cx.step + OUTPUT_SEP + "unchanged",
            f"SELECT u.*\n{joined}\nWHERE p._hash = c._hash\nORDER BY u.rowid",
        ),
        (cx.step + OUTPUT_SEP + "snapshot", snapshot_sql),
    ]
    out.checks += [
        (f"SELECT count(*) FROM {cur} WHERE _bad", "input rows have an empty key"),
        (
            f"SELECT count(*) FROM (SELECT _key FROM {cur} WHERE NOT _bad "
            "GROUP BY _key HAVING count(*) > 1)",
            "keys appear on more than one input row; net_changes needs unique keys",
        ),
    ]
    return out


COMPILERS: dict[type, Callable[[_Ctx, BaseModel], Compiled]] = {
    Scd: _scd,  # type: ignore[dict-item]
    Profile: _profile,  # type: ignore[dict-item]
    NetChanges: _net_changes,  # type: ignore[dict-item]
}
