"""Compile the adjust transform: rules-driven numeric adjustment.

A Python step reads the rules table, checks every rule (kinds, amounts, rounding, steps,
caps, duplicates) and picks each input row's rule into a helper table, reading the input
in batches so memory stays flat. The SELECT then joins input, match and rules and
computes the new value with the decimal-safe SQL functions of `d365tool.jobs.rounding`
(ADD_AMOUNT, ADD_PCT, ROUND_TO_STEP, ROUND_TO_ENDING), the same ones SQL steps and
expressions call.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel

from d365tool.jobs import rounding as rd
from d365tool.jobs.adjust import Matcher, match_key, read_rules
from d365tool.jobs.compile import SEP, Compiled, CompileError, PyOp, _Ctx, _t, q
from d365tool.jobs.compile_data import _free, _tmp
from d365tool.jobs.transforms import Adjust

BATCH = 20_000
CACHE_LIMIT = 100_000  # match keys remembered per column (values repeat: groups, cohorts)

# Rules columns read besides the match columns: option -> what it is called in errors.
_RULE_COLUMNS = {
    "kind_column": "kind column",
    "amount_column": "amount column",
    "unit_column": "unit column",
    "rounding_column": "rounding column",
    "step_column": "step column",
    "ending_column": "ending column",
    "min_column": "min column",
    "max_column": "max column",
}


def _adjust(cx: _Ctx, t: Adjust) -> Compiled:
    icols = cx.cols(t.input)
    rcols = cx.cols(t.rules)
    pairs = [
        (cx.col(t.rules, rcols, r, "rule column"), cx.col(t.input, icols, i, "match column"))
        for r, i in t.match_pairs()
    ]
    value = cx.col(t.input, icols, t.value, "value column")
    used: list[tuple[str, str]] = []
    for option, what in _RULE_COLUMNS.items():
        name = getattr(t, option)
        if name:
            col = cx.col(t.rules, rcols, name, what)
            if col.lower() in {r.lower() for r, _ in pairs}:
                raise CompileError(f"{what} '{col}' is also a match column")
            used.append((option, col))
    names = [t.output_name, t.rule_column, t.change_column, t.note_column]
    _free(cx, t.input, icols, names)  # type: ignore[arg-type]
    try:
        rd.step_value("adjust", t.step)
        if t.ending is not None:
            rd.round_to_ending(0, t.ending)
    except rd.RoundingError as e:
        raise CompileError(str(e).replace("ROUND_TO_ENDING", "ending")) from None
    tm, tr = _tmp(cx, "match"), _tmp(cx, "rules")

    def run(con: sqlite3.Connection, params: Mapping[str, Any]) -> None:
        sel = ", ".join([q(r) for r, _ in pairs] + [q(c) for _, c in used])
        rows = con.execute(f"SELECT {sel} FROM {_t(t.rules)} ORDER BY rowid").fetchall()
        rules = read_rules(t, [r for r, _ in pairs] + [o for o, _ in used], rows)
        for tb in (tm, tr):
            con.execute(f"DROP TABLE IF EXISTS temp.{q(tb)}")
        con.execute(
            f"CREATE TEMP TABLE {q(tr)} (_id INTEGER PRIMARY KEY, _desc TEXT, _kind TEXT, "
            "_amount TEXT, _mode TEXT, _step TEXT, _ending TEXT, _emode TEXT, _min, _max)"
        )
        con.executemany(
            f"INSERT INTO {q(tr)} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    r.index,
                    r.desc,
                    r.kind,
                    r.amount,
                    "none" if r.ending else r.mode,
                    r.step,
                    r.ending,
                    r.ending_mode,
                    r.low,
                    r.high,
                )
                for r in rules
            ],
        )
        con.execute(f"CREATE TEMP TABLE {q(tm)} (_u INTEGER PRIMARY KEY, _r INTEGER)")
        matcher = Matcher(t, rules)
        caches: list[dict[Any, str | None]] = [{} for _ in pairs]
        ic = ", ".join(["rowid", *(q(i) for _, i in pairs)])
        cur = con.execute(f"SELECT {ic} FROM {_t(t.input)}")
        while batch := cur.fetchmany(BATCH):
            for cache in caches:
                if len(cache) > CACHE_LIMIT:
                    cache.clear()
            out = []
            for row in batch:
                keys = []
                for cache, v in zip(caches, row[1:], strict=True):
                    try:
                        k = cache[v]
                    except KeyError:
                        k = cache[v] = match_key(v, t.ignore_case)
                    except TypeError:
                        k = match_key(v, t.ignore_case)
                    keys.append(k)
                rule = matcher.find(tuple(keys), row[1:])
                if rule is not None:
                    out.append((row[0], rule.index))
            con.executemany(f"INSERT INTO {q(tm)} VALUES (?, ?)", out)

    v = f"u.{q(value)}"
    calc = (
        "CASE r._kind"
        f" WHEN 'add' THEN add_amount({v}, r._amount, r._mode, r._step)"
        f" WHEN 'percent' THEN add_pct({v}, r._amount, r._mode, r._step)"
        " WHEN 'set' THEN round_to_step(r._amount, r._step, r._mode) END"
    )
    raw = (
        f"CASE WHEN r._ending IS NULL THEN {calc}\n"
        f"         ELSE round_to_ending({calc}, r._ending, r._emode) END"
    )
    inner = SEP.join(
        [
            "u.*",
            "u.rowid AS _d365adj_row",
            "r._id AS _d365adj_id",
            "r._desc AS _d365adj_desc",
            "r._kind AS _d365adj_kind",
            "r._min AS _d365adj_min",
            "r._max AS _d365adj_max",
            f"{raw} AS _d365adj_raw",
        ]
    )
    vv = q(value)
    kept = vv if t.keep_unmatched else "NULL"
    final = (
        f"CASE WHEN _d365adj_id IS NULL THEN {kept}"
        f" WHEN _d365adj_kind = 'none' THEN {vv}"
        " WHEN _d365adj_raw IS NULL THEN NULL"
        " WHEN _d365adj_min IS NOT NULL AND _d365adj_raw < _d365adj_min THEN _d365adj_min"
        " WHEN _d365adj_max IS NOT NULL AND _d365adj_raw > _d365adj_max THEN _d365adj_max"
        " ELSE _d365adj_raw END"
    )
    note = (
        "CASE WHEN _d365adj_id IS NULL THEN 'no rule'"
        " WHEN _d365adj_kind = 'none' THEN 'no change'"
        f" WHEN _d365adj_kind <> 'set' AND NULLIF(TRIM({vv}), '') IS NULL THEN 'no value'"
        " WHEN _d365adj_raw IS NULL THEN 'not a number'"
        " WHEN _d365adj_min IS NOT NULL AND _d365adj_raw < _d365adj_min THEN 'raised to min'"
        " WHEN _d365adj_max IS NOT NULL AND _d365adj_raw > _d365adj_max THEN 'capped at max'"
        " END"
    )
    middle = f"*, {final} AS _d365adj_out, {note} AS _d365adj_note"
    outer = SEP.join(
        [q(c) for c in icols]
        + [
            f"_d365adj_out AS {q(t.output_name)}",
            f"_d365adj_desc AS {q(t.rule_column)}",
            f"dec_sub(_d365adj_out, {vv}) AS {q(t.change_column)}",
            f"_d365adj_note AS {q(t.note_column)}",
        ]
    )
    sql = (
        f"SELECT {outer}\nFROM (\n  SELECT {middle}\n  FROM (\n    SELECT {inner}\n"
        f"    FROM {_t(t.input)} u\n    LEFT JOIN {q(tm)} m ON m._u = u.rowid\n"
        f"    LEFT JOIN {q(tr)} r ON r._id = m._r\n  )\n)\nORDER BY _d365adj_row"
    )
    match_text = ", ".join(r if r == i else f"{r} = {i}" for r, i in pairs)
    out = Compiled([(cx.step, sql)], drop=[tm, tr])
    out.ops.append(
        PyOp(
            f"read the rules in '{t.rules}' into {tr} and pick each row's rule "
            f"(matching {match_text}) into {tm}",
            run,
        )
    )
    return out


COMPILERS: dict[type, Callable[[_Ctx, BaseModel], Compiled]] = {
    Adjust: _adjust,  # type: ignore[dict-item]
}
