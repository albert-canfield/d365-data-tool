"""Rules for the adjust transform: reading and checking the rules table, and finding the
rule of each input row. `d365tool.jobs.compile_adjust` runs this before its SELECT."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from d365tool.jobs import rounding as rd
from d365tool.jobs.transforms import ADJUST_KIND_ALIASES, ADJUST_KINDS, Adjust

MAX_ERRORS = 10
_LEADING_ZERO = re.compile(r"^[+-]?0\d")
_ENDING_MODE = {"up": "up", "away_from_zero": "up", "down": "down", "toward_zero": "down"}


def canonical(d: Decimal) -> str:
    if d == d.to_integral_value():
        return str(int(d))
    return format(d.normalize(), "f")


def match_key(v: Any, ignore_case: bool) -> str | None:
    """A value as compared with rule cells: numbers in one form (104, 104.0 and '104' are
    alike; '0104' stays text), text trimmed (and case-folded); None for empty."""
    if v is None:
        return None
    if isinstance(v, bool):
        v = int(v)
    if isinstance(v, int | float | Decimal):
        d = rd.to_decimal(v)
        return None if d is None else canonical(d)
    if isinstance(v, bytes):
        v = v.decode("utf-8", "replace")
    t = str(v).strip()
    if not t:
        return None
    if not _LEADING_ZERO.match(t):
        d = rd.to_decimal(t)
        if d is not None:
            return canonical(d)
    return t.casefold() if ignore_case else t


def _cell(v: Any) -> str:
    if isinstance(v, int | float) and not isinstance(v, bool):
        d = rd.to_decimal(v)
        return str(v) if d is None else canonical(d)
    return str(v).strip()


def _empty(v: Any) -> bool:
    return v is None or (isinstance(v, str | bytes) and not str(v).strip())


@dataclass
class Rule:
    index: int  # 1-based position in the rules table
    keys: tuple[str | None, ...]  # per match column; None: any value
    desc: str
    kind: str = "none"
    amount: str | None = None  # unit applied
    mode: str = "half_up"
    step: str = "0.01"
    ending: str | None = None
    ending_mode: str | None = None
    low: int | float | None = None
    high: int | float | None = None

    @property
    def pattern(self) -> tuple[int, ...]:
        return tuple(i for i, k in enumerate(self.keys) if k is not None)

    def label(self) -> str:
        return f"rule {self.index} ({self.desc})"


def _number(v: Any, what: str, positive: bool = False) -> Decimal:
    t = v.strip().rstrip("%").strip() if isinstance(v, str) else v
    d = rd.to_decimal(t)
    if d is None or (positive and d <= 0):
        need = "a positive number" if positive else "a number"
        raise ValueError(f"{what} '{_cell(v)}' is not {need}")
    return d


def _kind(v: Any) -> tuple[str, str | None]:
    if _empty(v):
        raise ValueError("kind is empty")
    k = str(v).strip().lower()
    if k in ADJUST_KINDS:
        return k, None
    if k in ADJUST_KIND_ALIASES:
        return ADJUST_KIND_ALIASES[k]
    allowed = ", ".join(ADJUST_KINDS)
    aliases = ", ".join(ADJUST_KIND_ALIASES)
    raise ValueError(f"kind '{_cell(v)}' is not one of {allowed} (or {aliases})")


def read_rules(t: Adjust, names: list[str], rows: list[tuple[Any, ...]]) -> list[Rule]:
    """Rules from the rules table rows (cells in the order of `names`: the match columns,
    then the other rule columns used); ValueError lists every problem found."""
    n = len(t.match_pairs())
    at = {name: i for i, name in enumerate(names)}
    rule_cols = [r for r, _ in t.match_pairs()]
    errors: list[str] = []
    rules: list[Rule] = []
    default_step = rd.step_value("adjust", t.step)
    default_ending = None if t.ending is None else rd.to_decimal(t.ending)

    def get(row: tuple[Any, ...], option: str) -> Any:
        return row[at[option]] if option in at else None

    for i, row in enumerate(rows, start=1):
        cells = row[:n]
        if all(_empty(c) for c in row):
            continue
        keys = tuple(
            None if _empty(c) or str(c).strip() == "*" else match_key(c, t.ignore_case)
            for c in cells
        )
        desc = (
            ", ".join(
                f"{col}={_cell(c)}"
                for col, c, k in zip(rule_cols, cells, keys, strict=True)
                if k is not None
            )
            or "all rows"
        )
        rule = Rule(index=i, keys=keys, desc=desc)
        try:
            rule.kind, implied_unit = _kind(get(row, "kind_column"))
            raw_mode = get(row, "rounding_column")
            rule.mode = rd.mode_name("rounding", t.rounding if _empty(raw_mode) else raw_mode)
            raw_step = get(row, "step_column")
            step = default_step if _empty(raw_step) else _number(raw_step, "step", True)
            rule.step = str(step)
            if rule.kind != "none":
                amount = _number(get(row, "amount_column"), "amount")
                if rule.kind != "percent":
                    raw_unit = get(row, "unit_column")
                    if not _empty(raw_unit):
                        unit = _number(raw_unit, "unit", True)
                    elif implied_unit is not None:
                        unit = Decimal(implied_unit)
                    else:
                        unit = rd.to_decimal(t.amount_unit) or Decimal(1)
                    amount *= unit
                rule.amount = str(amount)
            raw_ending = get(row, "ending_column")
            ending = default_ending if _empty(raw_ending) else _number(raw_ending, "ending")
            if ending is not None and rule.kind != "none":
                rd.round_to_ending(0, ending)
                rule.ending = str(ending)
                rule.ending_mode = _ENDING_MODE.get(rule.mode, "nearest")
            low, high = get(row, "min_column"), get(row, "max_column")
            lo = None if _empty(low) else _number(low, "min")
            hi = None if _empty(high) else _number(high, "max")
            if lo is not None and hi is not None and lo > hi:
                raise ValueError(f"min {_cell(low)} is above max {_cell(high)}")
            rule.low, rule.high = rd.as_number(lo), rd.as_number(hi)
        except (ValueError, ArithmeticError) as e:
            msg = str(e).removeprefix("rounding: ").removeprefix("ROUND_TO_ENDING: ")
            errors.append(f"{rule.label()}: {msg}")
            continue
        rules.append(rule)
    seen: dict[tuple[str | None, ...], Rule] = {}
    for r in rules:
        other = seen.get(r.keys)
        if other is not None:
            errors.append(
                f"rules {other.index} and {r.index} are the same rule ({r.desc}); "
                "remove one or make it more specific"
            )
        else:
            seen[r.keys] = r
    if errors:
        more = len(errors) - MAX_ERRORS
        shown = errors[:MAX_ERRORS] + ([f"... and {more} more"] if more > 0 else [])
        raise ValueError(f"rules table '{t.rules}': " + "; ".join(shown))
    return rules


class Matcher:
    """Finds each row's rule: per pattern of non-empty match cells, a dict from values to
    rule; patterns are tried from the most specific down."""

    def __init__(self, t: Adjust, rules: list[Rule]):
        self.t = t
        self.by_pattern: dict[tuple[int, ...], dict[tuple[str, ...], Rule]] = {}
        for r in rules:
            key = tuple(r.keys[i] for i in r.pattern)
            self.by_pattern.setdefault(r.pattern, {})[key] = r  # type: ignore[index]
        levels: dict[int, list[tuple[int, ...]]] = {}
        for p in self.by_pattern:
            levels.setdefault(len(p), []).append(p)
        self.levels = [levels[k] for k in sorted(levels, reverse=True)]
        self.patterns = list(self.by_pattern)

    def find(self, keys: tuple[str | None, ...], row: tuple[Any, ...] = ()) -> Rule | None:
        """The rule for a row's match keys (`row`: its values, for an error message)."""
        if self.t.specific_first:
            for level in self.levels:
                hits = self._hits(level, keys)
                if len(hits) == 1:
                    return hits[0]
                if hits:
                    return self._tie(hits, row or keys)
            return None
        hits = self._hits(self.patterns, keys)
        return min(hits, key=lambda r: r.index) if hits else None

    def _hits(self, patterns: list[tuple[int, ...]], keys: tuple[str | None, ...]) -> list[Rule]:
        out = []
        for p in patterns:
            k = tuple(keys[i] for i in p)
            if None in k:
                continue
            r = self.by_pattern[p].get(k)  # type: ignore[arg-type]
            if r is not None:
                out.append(r)
        return out

    def _tie(self, hits: list[Rule], values: tuple[Any, ...]) -> Rule:
        hits.sort(key=lambda r: r.index)
        if self.t.on_tie == "first":
            return hits[0]
        row = ", ".join(
            f"{col}={'' if v is None else _cell(v)}"
            for (_, col), v in zip(self.t.match_pairs(), values, strict=True)
        )
        names = " and ".join(r.label() for r in hits[:3])
        raise ValueError(
            f"a row with {row} matches {names}, which are equally specific; add a rule "
            "naming more columns, or set on_tie: first"
        )
