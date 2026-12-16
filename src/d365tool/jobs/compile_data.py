"""Compile the data transforms (compare, fingerprint, mask, validate, dedupe, row_number,
split / join rows, JSON / XML, audit columns, fuzzy lookup / group) to SQLite SQL.

Same rules as `d365tool.jobs.compile`: names are quoted, values are escaped literals.
Helper tables are TEMP tables named `_d365tmp_<step>_...`, dropped after the step. The
fuzzy transforms and mask keys need Python (`PyOp`), which fills a helper table or loads
a key before the SELECTs run.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel

from d365tool.jobs import datafuncs as df
from d365tool.jobs.compile import SEP, Compiled, CompileError, PyOp, _Ctx, _t, q
from d365tool.jobs.expressions import sql_string
from d365tool.jobs.transforms import (
    OUTPUT_SEP,
    AuditColumns,
    Compare,
    Dedupe,
    Fingerprint,
    FuzzyGroup,
    FuzzyLookup,
    JoinRows,
    JsonBuild,
    JsonExtract,
    Mask,
    RowNumber,
    SplitRows,
    ValidateRows,
    XmlExtract,
    parse_sort_key,
)

FILE_COLUMN = "_file"
STATUS_COLUMN = "_status"


def _tmp(cx: _Ctx, suffix: str = "") -> str:
    return f"_d365tmp_{cx.step}" + (f"_{suffix}" if suffix else "")


def _lit(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return str(int(v))
    if isinstance(v, int | float):
        return repr(v)
    return sql_string(str(v))


def _free(cx: _Ctx, table: str, cols: list[str], names: list[str | None]) -> None:
    """New output columns must not clash with the input's or each other."""
    low = {c.lower() for c in cols}
    seen: set[str] = set()
    for n in names:
        if not n:
            continue
        if n.lower() in low:
            raise CompileError(f"output column '{n}' is already in '{table}'; rename it")
        if n.lower() in seen:
            raise CompileError(f"output column '{n}' is used twice")
        seen.add(n.lower())


def _order(
    cx: _Ctx, table: str, cols: list[str], items: list[str], flip: bool = False
) -> list[str]:
    out = []
    for item in items:
        name, desc = parse_sort_key(item)
        col = q(cx.col(table, cols, name))
        out.append(f"as_number({col})" + (" DESC" if desc != flip else ""))
    return out


def _replace_or_add(cols: list[str], exprs: dict[str, str]) -> list[str]:
    """Select items: input columns (replaced in place where `exprs` names them), then the
    new ones."""
    low = {c.lower() for c in cols}
    by_low = {k.lower(): e for k, e in exprs.items()}
    if not low & set(by_low):
        return ["*"] + [f"{e} AS {q(k)}" for k, e in exprs.items()]
    items = [f"{by_low[c.lower()]} AS {q(c)}" if c.lower() in by_low else q(c) for c in cols]
    items += [f"{e} AS {q(k)}" for k, e in exprs.items() if k.lower() not in low]
    return items


# Compare


def _compare(cx: _Ctx, t: Compare) -> Compiled:
    icols, rcols = cx.cols(t.input), cx.cols(t.compare_to)
    keys = [
        (cx.col(t.input, icols, k, "key column"), cx.col(t.compare_to, rcols, k, "key column"))
        for k in t.keys
    ]
    klow = {a.lower() for a, _ in keys}
    if t.columns:
        pairs = [(cx.col(t.input, icols, c), cx.col(t.compare_to, rcols, c)) for c in t.columns]
    else:
        rlow = {c.lower(): c for c in rcols}
        pairs = [(c, rlow[c.lower()]) for c in icols if c.lower() in rlow and c.lower() not in klow]
    _free(cx, t.input, icols, [STATUS_COLUMN, t.changes_column])
    flags = (
        (df.IGNORE_CASE if t.ignore_case else 0)
        | (df.WHITESPACE if t.ignore_whitespace else 0)
        | (df.EMPTY_NULL if t.empty_as_null else 0)
    )
    src, ref = _t(t.input), _t(t.compare_to)
    ku, kr, pairs_t = q(_tmp(cx, "ku")), q(_tmp(cx, "kr")), q(_tmp(cx))
    kcols = [f"_k{i}" for i in range(len(keys))]
    prep = [
        f"CREATE TEMP TABLE {ku} AS\nSELECT rowid AS _rid, "
        + ", ".join(
            f"key_text({q(a)}, {flags}) AS {k}" for (a, _), k in zip(keys, kcols, strict=True)
        )
        + f"\nFROM {src}",
        f"CREATE TEMP TABLE {kr} AS\nSELECT rowid AS _rid, "
        + ", ".join(
            f"key_text({q(b)}, {flags}) AS {k}" for (_, b), k in zip(keys, kcols, strict=True)
        )
        + f"\nFROM {ref}",
        f"CREATE INDEX {q(_tmp(cx, 'kr_ix'))} ON {kr} ({', '.join(kcols)})",
    ]
    diffs = [
        f"NOT same(u.{q(a)}, r.{q(b)}, {flags}) AS _d{i}" for i, (a, b) in enumerate(pairs)
    ] or ["0 AS _d0"]
    on = " AND ".join(f"kr.{k} = ku.{k}" for k in kcols)
    prep.append(
        f"CREATE TEMP TABLE {pairs_t} AS\nSELECT ku._rid AS _u, kr._rid AS _r, "
        + SEP.join(diffs)
        + f"\nFROM {ku} ku\nJOIN {kr} kr ON {on}\nJOIN {src} u ON u.rowid = ku._rid"
        f"\nJOIN {ref} r ON r.rowid = kr._rid"
    )
    prep += [
        f"CREATE INDEX {q(_tmp(cx, 'u_ix'))} ON {pairs_t} (_u)",
        f"CREATE INDEX {q(_tmp(cx, 'r_ix'))} ON {pairs_t} (_r)",
    ]
    changed = " OR ".join(f"p._d{i}" for i in range(len(pairs))) or "0"
    extra, extra_null = "", ""
    if t.changes_column:
        parts = (
            " || ".join(
                f"CASE WHEN p._d{i} THEN {sql_string(', ' + a)} ELSE '' END"
                for i, (a, _) in enumerate(pairs)
            )
            or "''"
        )
        extra = f",\n       nullif(substr({parts}, 3), '') AS {q(t.changes_column)}"
        extra_null = f", NULL AS {q(t.changes_column)}"
    rlow = {c.lower(): c for c in rcols}
    as_input = ", ".join(
        f"r.{q(rlow[c.lower()])} AS {q(c)}" if c.lower() in rlow else f"NULL AS {q(c)}"
        for c in icols
    )
    unmatched_r = f"r.rowid NOT IN (SELECT _r FROM {pairs_t})"
    status = (
        f"CASE WHEN p._u IS NULL THEN 'new' WHEN {changed} THEN 'changed' "
        f"ELSE 'unchanged' END AS {q(STATUS_COLUMN)}"
    )
    own = (
        f"SELECT * FROM (\n  SELECT u.*, {status}"
        + (extra.replace(",\n       ", ", ") if extra else "")
        + f"\n  FROM {src} u\n  LEFT JOIN {pairs_t} p ON p._u = u.rowid"
        "\n  ORDER BY u.rowid, p._r\n)"
        f"\nUNION ALL\nSELECT * FROM (\n  SELECT {as_input}, 'missing'{extra_null}"
        f"\n  FROM {ref} r\n  WHERE {unmatched_r}\n  ORDER BY r.rowid\n)"
    )
    base = f"FROM {pairs_t} p\nJOIN {src} u ON u.rowid = p._u"
    out = Compiled(prep=prep, drop=[_tmp(cx, "ku"), _tmp(cx, "kr"), _tmp(cx)])
    out.tables = [
        (cx.step, own),
        (
            cx.step + OUTPUT_SEP + "new",
            f"SELECT u.*\nFROM {src} u\nWHERE u.rowid NOT IN (SELECT _u FROM {pairs_t})"
            "\nORDER BY u.rowid",
        ),
        (
            cx.step + OUTPUT_SEP + "changed",
            f"SELECT u.*{extra}\n{base}\nWHERE {changed}\nORDER BY p._u, p._r",
        ),
        (
            cx.step + OUTPUT_SEP + "unchanged",
            f"SELECT u.*\n{base}\nWHERE NOT ({changed})\nORDER BY p._u, p._r",
        ),
        (
            cx.step + OUTPUT_SEP + "missing",
            f"SELECT r.*\nFROM {ref} r\nWHERE {unmatched_r}\nORDER BY r.rowid",
        ),
    ]
    return out


# Fingerprint and mask


def _fingerprint(cx: _Ctx, t: Fingerprint) -> Compiled:
    cols = cx.cols(t.input)
    chosen = (
        [cx.col(t.input, cols, c) for c in t.columns]
        if t.columns
        else [c for c in cols if c.lower() != t.name.lower()]
    )
    flags = (
        (df.TRIM if t.trim else 0)
        | (df.IGNORE_CASE if t.ignore_case else 0)
        | (df.NUMBERS if t.normalize_numbers else 0)
        | (df.EMPTY_NULL if t.empty_as_null else 0)
    )
    args = ", ".join(q(c) for c in chosen)
    e = f"fingerprint({sql_string(t.algorithm)}, {flags}, {args})"
    items = _replace_or_add(cols, {t.name: e})
    return Compiled([(cx.step, f"SELECT {SEP.join(items)}\nFROM {_t(t.input)}")])


_KEYED = {"fake_name", "fake_email", "fake_phone", "hash", "shift_date", "random_number_in_range"}


def _mask(cx: _Ctx, t: Mask) -> Compiled:
    cols = cx.cols(t.input)
    slot = sql_string(cx.step)
    exprs: dict[str, str] = {}
    for r in t.columns:
        c = cx.col(t.input, cols, r.column)
        v = q(c)
        if r.strategy == "fake_name":
            e = f"mask_fake_name({slot}, {v}, {sql_string(r.part)})"
        elif r.strategy == "fake_email":
            e = f"mask_fake_email({slot}, {v}, {int(r.keep_domain)})"
        elif r.strategy == "fake_phone":
            e = f"mask_fake_phone({slot}, {v}, {int(r.keep_country_code)})"
        elif r.strategy == "hash":
            e = f"mask_hash({slot}, {v})"
        elif r.strategy == "redact":
            e = f"CASE WHEN {v} IS NULL THEN NULL ELSE {sql_string(r.text)} END"
        elif r.strategy == "partial":
            e = f"mask_partial({v}, {r.keep_first}, {r.keep_last}, {sql_string(r.mask_char)})"
        elif r.strategy == "shift_date":
            by = q(cx.col(t.input, cols, r.key_column, "key column")) if r.key_column else "NULL"
            e = f"mask_shift_date({slot}, {v}, {r.days}, {by})"
        elif r.strategy == "random_number_in_range":
            e = f"mask_number({slot}, {v}, {r.min!r}, {r.max!r}, {r.decimals})"
        else:
            e = "NULL"
        exprs[c] = e
    out = Compiled(
        [(cx.step, f"SELECT {SEP.join(_replace_or_add(cols, exprs))}\nFROM {_t(t.input)}")]
    )
    if any(r.strategy in _KEYED for r in t.columns):
        out.ops.append(
            PyOp(f"load the masking key ({t.seed})", _mask_key(cx.step, t.input, t.seed))
        )
    return out


def _mask_key(
    step: str, table: str, seed: str
) -> Callable[[sqlite3.Connection, Mapping[str, Any]], None]:
    def run(con: sqlite3.Connection, params: Mapping[str, Any]) -> None:
        from d365tool.jobs.masking import resolve_seed
        from d365tool.jobs.sqlfuncs import set_mask_key

        if con.execute(f"SELECT 1 FROM {_t(table)} LIMIT 1").fetchone() is None:
            return
        set_mask_key(con, step, resolve_seed(seed, params))

    return run


# Validate


def _validate(cx: _Ctx, t: ValidateRows) -> Compiled:
    cols = cx.cols(t.input)
    ec = t.errors_column
    _free(cx, t.input, cols, [ec])
    parts = []
    for r in t.rules:
        c = q(cx.col(t.input, cols, r.column))
        label = sql_string("; " + (r.message or f"{r.column}: {r.rule}"))
        present = f"{c} IS NOT NULL AND trim(CAST({c} AS TEXT)) <> ''"
        if r.rule == "required":
            fail = f"NOT ({present})"
        else:
            if r.rule in ("email", "phone", "uk_postcode", "vat"):
                ok = f"is_{r.rule}({c})"
            elif r.rule == "regex":
                pattern = ("(?i)" if r.ignore_case else "") + (r.pattern or "")
                ok = f"regex_full({c}, {sql_string(pattern)})"
            elif r.rule == "range":
                ok = f"in_range({c}, {_lit(r.min)}, {_lit(r.max)})"
            elif r.rule == "length":
                n = f"length(CAST({c} AS TEXT))"
                conds = []
                if r.min is not None:
                    conds.append(f"{n} >= {int(float(r.min))}")
                if r.max is not None:
                    conds.append(f"{n} <= {int(float(r.max))}")
                ok = " AND ".join(conds)
            else:
                vals = [v.lower() for v in r.values] if r.ignore_case else list(r.values)
                lhs = f"lower(CAST({c} AS TEXT))" if r.ignore_case else f"CAST({c} AS TEXT)"
                ok = f"{lhs} IN ({', '.join(sql_string(v) for v in vals)})"
            fail = f"{present} AND NOT ifnull({ok}, 0)"
        parts.append(f"CASE WHEN {fail} THEN {label} ELSE '' END")
    errors = "nullif(substr(" + "\n    || ".join(parts) + ", 3), '')"
    src = _t(t.input)
    own = f"SELECT *,\n  {errors} AS {q(ec)}\nFROM {src}"
    keep = ", ".join(q(c) for c in cols)
    me = q(cx.step)
    return Compiled(
        [
            (cx.step, own),
            (
                cx.step + OUTPUT_SEP + "valid",
                f"SELECT {keep}\nFROM {me}\nWHERE {q(ec)} IS NULL\nORDER BY rowid",
            ),
            (
                cx.step + OUTPUT_SEP + "invalid",
                f"SELECT *\nFROM {me}\nWHERE {q(ec)} IS NOT NULL\nORDER BY rowid",
            ),
        ]
    )


# Dedupe and window functions


def _dedupe(cx: _Ctx, t: Dedupe) -> Compiled:
    cols = cx.cols(t.input)
    keys = [q(cx.col(t.input, cols, k, "key column")) for k in t.keys]
    part = ", ".join(f"lower({k})" if t.ignore_case else k for k in keys)
    last = t.keep == "last"
    order = _order(cx, t.input, cols, t.order_by, flip=last) + ["rowid DESC" if last else "rowid"]
    src, tmp = _t(t.input), q(_tmp(cx))
    prep = [
        f"CREATE TEMP TABLE {tmp} AS\nSELECT rowid AS _rid,\n       row_number() OVER "
        f"(PARTITION BY {part} ORDER BY {', '.join(order)}) AS _n\nFROM {src}"
    ]
    pick = f"SELECT *\nFROM {src}\nWHERE rowid IN (SELECT _rid FROM {tmp} WHERE _n {{}})"
    kept = pick.format("= 1") + "\nORDER BY rowid"
    dups = pick.format("> 1") + "\nORDER BY rowid"
    return Compiled(
        [(cx.step, kept), (cx.step + OUTPUT_SEP + "duplicates", dups)], prep=prep, drop=[_tmp(cx)]
    )


def _row_number(cx: _Ctx, t: RowNumber) -> Compiled:
    cols = cx.cols(t.input)
    _free(cx, t.input, cols, [c.name for c in t.columns])
    part = [q(cx.col(t.input, cols, p)) for p in t.partition_by]
    order = _order(cx, t.input, cols, t.order_by)
    pspec = f"PARTITION BY {', '.join(part)} " if part else ""
    w_peer = f"{pspec}ORDER BY {', '.join(order)}" if order else f"{pspec}ORDER BY rowid"
    w_row = f"{pspec}ORDER BY {', '.join([*order, 'rowid'])}"
    items = ["*"]
    for c in t.columns:
        v = q(cx.col(t.input, cols, c.column)) if c.column else ""
        f = c.function
        if f == "row_number":
            e = f"row_number() OVER ({w_row})"
        elif f in ("rank", "dense_rank"):
            e = f"{f}() OVER ({w_peer})"
        elif f in ("running_sum", "running_avg"):
            agg = "sum" if f == "running_sum" else "avg"
            e = f"{agg}(as_number({v})) OVER ({w_row} ROWS UNBOUNDED PRECEDING)"
        elif f == "running_count":
            e = f"count({v}) OVER ({w_row} ROWS UNBOUNDED PRECEDING)"
        else:
            e = f"{f}({v}, {c.offset}, {_lit(c.default)}) OVER ({w_row})"
        items.append(f"{e} AS {q(c.name)}")
    return Compiled([(cx.step, f"SELECT {SEP.join(items)}\nFROM {_t(t.input)}\nORDER BY rowid")])


# Rows and documents


def _split_rows(cx: _Ctx, t: SplitRows) -> Compiled:
    cols = cx.cols(t.input)
    col = cx.col(t.input, cols, t.column)
    others = [c for c in cols if c.lower() != col.lower()] if not t.name else cols
    _free(cx, t.input, others, [t.name, t.position_column])
    items = []
    for c in cols:
        if c == col and not t.name:
            items.append(f"j.value AS {q(c)}")
        else:
            items.append(f"u.{q(c)}")
    if t.name:
        items.append(f"j.value AS {q(t.name)}")
    if t.position_column:
        items.append(f"j.key + 1 AS {q(t.position_column)}")
    join = "LEFT JOIN" if t.keep_empty_rows else "JOIN"
    split = f"split_json(u.{q(col)}, {sql_string(t.separator)}, {int(t.trim)}, {int(t.skip_empty)})"
    sql = (
        f"SELECT {SEP.join(items)}\nFROM {_t(t.input)} u\n{join} json_each({split}) j"
        "\nORDER BY u.rowid, j.key"
    )
    return Compiled([(cx.step, sql)])


def _join_rows(cx: _Ctx, t: JoinRows) -> Compiled:
    cols = cx.cols(t.input)
    groups = [cx.col(t.input, cols, g) for g in t.group_by]
    col = cx.col(t.input, cols, t.column)
    name = t.name or col
    if name.lower() in {g.lower() for g in groups}:
        raise CompileError(f"output column '{name}' is also a group column")
    keys, dirs = [], ""
    for item in t.order_by:
        c, desc = parse_sort_key(item)
        keys.append(q(cx.col(t.input, cols, c)))
        dirs += "d" if desc else "a"
    keys.append("rowid")
    dirs += "a"
    agg = (
        f"join_text({q(col)}, {sql_string(t.separator)}, {int(t.distinct)}, "
        f"{sql_string(dirs)}, {', '.join(keys)})"
    )
    gq = [q(g) for g in groups]
    sql = f"SELECT {SEP.join([*gq, f'{agg} AS {q(name)}'])}\nFROM {_t(t.input)}"
    if gq:
        sql += f"\nGROUP BY {', '.join(gq)}\nORDER BY {', '.join(gq)}"
    return Compiled([(cx.step, sql)])


def _extract(cx: _Ctx, table: str, column: str, keep: bool, exprs: dict[str, str]) -> Compiled:
    cols = cx.cols(table)
    src = cx.col(table, cols, column)
    base = cols if keep else [c for c in cols if c != src]
    _free(cx, table, base, list(exprs))
    items = [q(c) for c in base] + [f"{e} AS {q(k)}" for k, e in exprs.items()]
    return Compiled([(cx.step, f"SELECT {SEP.join(items)}\nFROM {_t(table)}")])


def _json_extract(cx: _Ctx, t: JsonExtract) -> Compiled:
    col = q(cx.col(t.input, cx.cols(t.input), t.column))
    exprs = {k: f"json_value({col}, {sql_string(p)})" for k, p in t.fields.items()}
    return _extract(cx, t.input, t.column, t.keep_source, exprs)


def _xml_extract(cx: _Ctx, t: XmlExtract) -> Compiled:
    col = q(cx.col(t.input, cx.cols(t.input), t.column))
    strip = int(t.ignore_namespaces)
    exprs = {k: f"xml_value({col}, {sql_string(p)}, {strip})" for k, p in t.fields.items()}
    return _extract(cx, t.input, t.column, t.keep_source, exprs)


def _json_build(cx: _Ctx, t: JsonBuild) -> Compiled:
    cols = cx.cols(t.input)
    used = [(k, cx.col(t.input, cols, c)) for k, c in t.fields.items()]
    ulow = {c.lower() for _, c in used}
    base = [c for c in cols if c.lower() not in ulow] if t.drop_columns else cols
    _free(cx, t.input, base, [t.name])
    args = ", ".join(f"{sql_string(k)}, {q(c)}" for k, c in used)
    e = f"json_build({sql_string(t.shape)}, {int(t.skip_nulls)}, {args})"
    items = [q(c) for c in base] + [f"{e} AS {q(t.name)}"]
    return Compiled([(cx.step, f"SELECT {SEP.join(items)}\nFROM {_t(t.input)}")])


def _audit(cx: _Ctx, t: AuditColumns) -> Compiled:
    cols = cx.cols(t.input)
    low = {c.lower(): c for c in cols}
    exprs: dict[str, str] = {}
    for name, item in t.columns.items():
        if item == "step":
            e = sql_string(cx.step)
        elif item == "now":
            e = "datetime('now')"
        elif item == "source_file" and FILE_COLUMN in low and name.lower() != FILE_COLUMN:
            e = q(low[FILE_COLUMN])
        else:
            e = f"run_info({sql_string(item)})"
        exprs[name] = e
    return Compiled(
        [(cx.step, f"SELECT {SEP.join(_replace_or_add(cols, exprs))}\nFROM {_t(t.input)}")]
    )


# Fuzzy matching


def _weights(cx: _Ctx, names: list[str], weights: dict[str, float]) -> list[float]:
    low = {n.lower(): i for i, n in enumerate(names)}
    out = [1.0] * len(names)
    for k, w in weights.items():
        if k.lower() not in low:
            raise CompileError(f"weight for '{k}': not a compared column")
        if w < 0:
            raise CompileError(f"weight for '{k}' is negative")
        out[low[k.lower()]] = float(w)
    if not any(out):
        raise CompileError("every weight is 0")
    return out


def _normalize(t: FuzzyLookup | FuzzyGroup) -> Any:
    from d365tool.jobs.fuzzy import Normalize

    return Normalize(
        ignore_accents=t.ignore_accents,
        ignore_punctuation=t.ignore_punctuation,
        remove_suffixes=t.remove_suffixes,
        stopwords=frozenset(w.strip().casefold() for w in t.stopwords if w.strip()),
    )


def _fuzzy_lookup(cx: _Ctx, t: FuzzyLookup) -> Compiled:
    icols, rcols = cx.cols(t.input), cx.cols(t.reference)
    match = [
        (cx.col(t.input, icols, a, "match column"), cx.col(t.reference, rcols, b, "match column"))
        for a, b in t.match.items()
    ]
    block = [
        (cx.col(t.input, icols, a, "block column"), cx.col(t.reference, rcols, b, "block column"))
        for a, b in t.block.items()
    ]
    weights = _weights(cx, [a for a, _ in match], {k: v for k, v in t.weights.items()})
    if t.columns:
        copy = [(o, cx.col(t.reference, rcols, r)) for o, r in t.columns.items()]
    else:
        copy = [(t.prefix + c, c) for c in rcols]
    rank = t.rank_column if t.top > 1 else None
    sims = [(f"{t.similarity_prefix}{a}", i) for i, (a, _) in enumerate(match)]
    if not t.similarity_prefix:
        sims = []
    _free(
        cx,
        t.input,
        icols,
        [o for o, _ in copy] + [t.score_column, rank, t.confidence_column] + [n for n, _ in sims],
    )
    tmp = _tmp(cx)
    opts = _normalize(t)
    ncols = len(match)

    def run(con: sqlite3.Connection, params: Mapping[str, Any]) -> None:
        from d365tool.jobs import fuzzy

        def read(table: str, cols: list[str]) -> list[tuple[Any, ...]]:
            sel = ", ".join(["rowid", *(q(c) for c in cols)])
            return con.execute(f"SELECT {sel} FROM {_t(table)} ORDER BY rowid").fetchall()

        n = len(match)
        ins = read(t.input, [a for a, _ in match] + [a for a, _ in block])
        refs = read(t.reference, [b for _, b in match] + [b for _, b in block])
        found = fuzzy.lookup_matches(
            [(r[1 : 1 + n], r[1 + n :]) for r in ins],
            [(r[1 : 1 + n], r[1 + n :]) for r in refs],
            opts=opts,
            weights=weights,
            method=t.method,
            threshold=t.threshold,
            top=t.top,
        )
        con.execute(f"DROP TABLE IF EXISTS temp.{q(tmp)}")
        extra = "".join(f", _s{i} REAL" for i in range(ncols))
        con.execute(
            f"CREATE TEMP TABLE {q(tmp)} (_u INTEGER, _r INTEGER, _score REAL, _rank INTEGER, "
            f"_conf REAL{extra})"
        )
        marks = ", ".join(["?"] * (5 + ncols))
        con.executemany(
            f"INSERT INTO {q(tmp)} VALUES ({marks})",
            (
                (
                    row[0],
                    refs[m.ref][0],
                    round(m.score, 4),
                    k + 1,
                    round(m.confidence, 4),
                    *(None if c is None else round(c, 4) for c in m.columns),
                )
                for row, hits in zip(ins, found, strict=True)
                for k, m in enumerate(hits)
            ),
        )
        con.execute(f"CREATE INDEX {q(tmp + '_ix')} ON {q(tmp)} (_u)")

    items = (
        ["u.*"] + [f"r.{q(c)} AS {q(o)}" for o, c in copy] + [f"p._score AS {q(t.score_column)}"]
    )
    if rank:
        items.append(f"p._rank AS {q(rank)}")
    if t.confidence_column:
        items.append(f"p._conf AS {q(t.confidence_column)}")
    items += [f"p._s{i} AS {q(name)}" for name, i in sims]
    src, ref, p = _t(t.input), _t(t.reference), q(tmp)
    body = (
        f"SELECT {SEP.join(items)}\nFROM {src} u\n{{j}} {p} p ON p._u = u.rowid"
        f"\n{{j}} {ref} r ON r.rowid = p._r\nORDER BY u.rowid, p._rank"
    )
    out = Compiled(
        [
            (cx.step, body.format(j="LEFT JOIN")),
            (cx.step + OUTPUT_SEP + "matched", body.format(j="JOIN")),
            (
                cx.step + OUTPUT_SEP + "unmatched",
                f"SELECT u.*\nFROM {src} u\nWHERE u.rowid NOT IN (SELECT _u FROM {p})"
                "\nORDER BY u.rowid",
            ),
        ],
        drop=[tmp],
    )
    out.ops.append(
        PyOp(
            f"fuzzy match {', '.join(a for a, _ in match)} against '{t.reference}' "
            f"({t.method}, threshold {t.threshold}, top {t.top}) into {tmp}",
            run,
        )
    )
    return out


def _fuzzy_group(cx: _Ctx, t: FuzzyGroup) -> Compiled:
    cols = cx.cols(t.input)
    match = [cx.col(t.input, cols, c, "match column") for c in t.columns]
    block = [cx.col(t.input, cols, c, "block column") for c in t.block]
    weights = _weights(cx, match, dict(t.weights))
    order = _order(cx, t.input, cols, t.order_by) + ["rowid"]
    clean = [(c, f"{c}{t.clean_suffix}") for c in match] if t.clean_suffix else []
    names = [t.group_column, t.size_column, t.canonical_column, t.score_column, t.row_column]
    sims = [f"{t.similarity_prefix}{c}" for c in match] if t.similarity_prefix else []
    _free(cx, t.input, cols, names + [n for _, n in clean] + sims)
    tmp = _tmp(cx)
    opts = _normalize(t)

    def run(con: sqlite3.Connection, params: Mapping[str, Any]) -> None:
        from d365tool.jobs import fuzzy

        sel = ", ".join(["rowid", *(q(c) for c in match + block)])
        rows = con.execute(
            f"SELECT {sel} FROM {_t(t.input)} ORDER BY {', '.join(order)}"
        ).fetchall()
        n = len(match)
        res = fuzzy.group_columns(
            [(r[1 : 1 + n], r[1 + n :]) for r in rows],
            opts=opts,
            weights=weights,
            method=t.method,
            threshold=t.threshold,
        )
        number = {rid: i + 1 for i, rid in enumerate(sorted(r[0] for r in rows))}
        gid = [number[rows[lead][0]] for lead, _, _ in res]
        size = Counter(gid)
        con.execute(f"DROP TABLE IF EXISTS temp.{q(tmp)}")
        extra = "".join(f", _s{i} REAL" for i in range(n))
        con.execute(
            f"CREATE TEMP TABLE {q(tmp)} (_rid INTEGER PRIMARY KEY, _g INTEGER, _size INTEGER, "
            f"_canon INTEGER, _score REAL, _n INTEGER, _lead INTEGER{extra})"
        )
        marks = ", ".join(["?"] * (7 + n))
        con.executemany(
            f"INSERT INTO {q(tmp)} VALUES ({marks})",
            (
                (
                    r[0],
                    g,
                    size[g],
                    int(lead == i),
                    round(s, 4),
                    number[r[0]],
                    rows[lead][0],
                    *(None if c is None else round(c, 4) for c in cs),
                )
                for i, (r, (lead, s, cs), g) in enumerate(zip(rows, res, gid, strict=True))
            ),
        )

    items = [
        "u.*",
        f"p._g AS {q(t.group_column)}",
        f"p._size AS {q(t.size_column)}",
        f"p._canon AS {q(t.canonical_column)}",
        f"p._score AS {q(t.score_column)}",
    ]
    if t.row_column:
        items.append(f"p._n AS {q(t.row_column)}")
    items += [f"c.{q(c)} AS {q(n)}" for c, n in clean]
    items += [f"p._s{i} AS {q(name)}" for i, name in enumerate(sims)]
    src = _t(t.input)
    sql = f"SELECT {SEP.join(items)}\nFROM {src} u\nJOIN {q(tmp)} p ON p._rid = u.rowid"
    if clean:
        sql += f"\nJOIN {src} c ON c.rowid = p._lead"
    sql += "\nORDER BY u.rowid"
    out = Compiled([(cx.step, sql)], drop=[tmp])
    out.ops.append(
        PyOp(
            f"fuzzy group on {', '.join(match)} ({t.method}, threshold {t.threshold}) into {tmp}",
            run,
        )
    )
    return out


COMPILERS: dict[type, Callable[[_Ctx, BaseModel], Compiled]] = {
    Compare: _compare,  # type: ignore[dict-item]
    Fingerprint: _fingerprint,  # type: ignore[dict-item]
    Mask: _mask,  # type: ignore[dict-item]
    ValidateRows: _validate,  # type: ignore[dict-item]
    Dedupe: _dedupe,  # type: ignore[dict-item]
    RowNumber: _row_number,  # type: ignore[dict-item]
    SplitRows: _split_rows,  # type: ignore[dict-item]
    JoinRows: _join_rows,  # type: ignore[dict-item]
    JsonExtract: _json_extract,  # type: ignore[dict-item]
    JsonBuild: _json_build,  # type: ignore[dict-item]
    XmlExtract: _xml_extract,  # type: ignore[dict-item]
    AuditColumns: _audit,  # type: ignore[dict-item]
    FuzzyLookup: _fuzzy_lookup,  # type: ignore[dict-item]
    FuzzyGroup: _fuzzy_group,  # type: ignore[dict-item]
}
