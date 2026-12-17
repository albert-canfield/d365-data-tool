"""Numeric guards on destinations: safety rules for prices and other numbers.

A destination's `guards:` are checked after its rows are planned and before anything is
written. Three kinds:

- a **field guard** (`field:`) checks one destination field of every row: its new value
  (`min`, `max`, `decimals`, `multiple_of`) and its change from the current value
  (`max_change_pct`, `min_change_pct`, `max_change_abs`, `min_change_abs`, `no_decrease`,
  `no_increase`, `unchanged`). The change rules need the current ("was") value: Dataverse
  dry runs read it anyway, real runs read it while planning, an applied dry run uses the
  values the dry run read. A row without one (a create, a record not found, a file or
  database destination) isn't checked by them and says so;
- an **expression guard** (`expression:`) is a job expression that must be true on every
  row, over `new_<field>`, `was_<field>`, `change_<field>`, `change_pct_<field>` and the
  input columns (`new_total <= new_subtotal`);
- a **total guard** (`total:`) checks the destination's planned rows together: the sum,
  average or largest change of a field (optionally times another column), how many rows
  change, which share of them, and outliers (rows whose change is more than N times the
  median change).

`when:` limits a field or expression guard to the rows where a job expression is true; in
it (and in a field guard's expression names) `was`, `new` / `will_be`, `change` and
`change_pct` are the guard's own field.

What a failing row does (`on_fail`): `stop` fails the destination before anything is
written (a dry run says a real run would stop); `review` holds the row back (not written,
listed in the change file and the review workbook); `skip` holds it back silently (only
counted); `clamp` writes the violated bound instead (min / max, the change caps, `decimals`
rounded half up, the nearest `multiple_of`), noting the original; `warn` writes it and
reports it. Rows held back are their own outcome, `held_by_guard`, in the reconciliation.

This module is pure: `Evaluator` takes rows (`GuardRow`) and returns what to do with each
(`Effect`); the runner reads current values and applies the effects to its plans.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

OnFail = Literal["stop", "review", "skip", "clamp", "warn"]
ON_FAIL: tuple[str, ...] = ("stop", "review", "skip", "clamp", "warn")
GUARD_REVIEW = "GUARD_REVIEW"
GUARD_SKIP = "GUARD_SKIP"
GUARD_CODES = frozenset({GUARD_REVIEW, GUARD_SKIP})
HELD = "held_by_guard"
EXAMPLES = 5

VALUE_RULES = ("min", "max")
CHANGE_RULES = (
    "max_change_pct",
    "min_change_pct",
    "max_change_abs",
    "min_change_abs",
    "no_decrease",
    "no_increase",
    "unchanged",
)
ROUND_RULES = ("decimals", "multiple_of")
# Checked (and clamped) in this order: the change caps, the bounds, then rounding.
ROW_RULES = (*CHANGE_RULES, *VALUE_RULES, *ROUND_RULES)
FLAG_RULES = ("no_decrease", "no_increase", "unchanged")
TOTAL_RULES = (
    "sum_change",
    "avg_change",
    "max_change",
    "changed_rows",
    "share_changed_pct",
    "outliers",
)
# Names a field guard's `when` (and an expression) may use for its own field.
LOCAL_NAMES = ("was", "new", "will_be", "change", "change_pct")
PREFIXES = ("new_", "was_", "change_pct_", "change_")
_WAS_WORDS = re.compile(r"\b(was|change|change_pct|was_\w+|change_\w+)\b", re.IGNORECASE)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ChangeTotal(_Model):
    """The planned rows' change of a field from its current value, added up (sum_change),
    averaged (avg_change) or the largest of one row, up or down (max_change)."""

    field_: str = Field(alias="field", description="Destination field whose change counts.")
    times: str | None = Field(
        None,
        description="Multiply each row's change by this field or input column (e.g. a "
        "quantity, for the change in revenue).",
    )
    min: float | None = None
    max: float | None = None


class CountTotal(_Model):
    """How many planned rows change something."""

    min: int | None = Field(None, ge=0)
    max: int | None = Field(None, ge=0)


class ShareTotal(_Model):
    """Which share of the destination's rows (0-100) change something."""

    min: float | None = Field(None, ge=0, le=100)
    max: float | None = Field(None, ge=0, le=100)


class Outliers(_Model):
    """Rows whose change is more than `change_vs_median` times the median change of the
    rows that change."""

    field_: str = Field(alias="field", description="Destination field whose change counts.")
    change_vs_median: float = Field(gt=0)


class GuardTotal(_Model):
    sum_change: ChangeTotal | None = None
    avg_change: ChangeTotal | None = None
    max_change: ChangeTotal | None = None
    changed_rows: CountTotal | None = None
    share_changed_pct: ShareTotal | None = None
    outliers: Outliers | None = None

    def parts(self) -> list[tuple[str, Any]]:
        return [(k, getattr(self, k)) for k in TOTAL_RULES if getattr(self, k) is not None]


class Guard(_Model):
    """A numeric safety rule on a destination's rows; see `d365tool.jobs.guards`."""

    name: str | None = Field(None, description="Label in the report and the review workbook.")
    description: str | None = None
    field_: str | None = Field(
        None, alias="field", description="Destination field (attribute) this guard checks."
    )
    expression: str | None = Field(
        None,
        description="Job expression that must be true on every row, over new_<field>, "
        "was_<field>, change_<field>, change_pct_<field> and the input columns.",
    )
    total: GuardTotal | None = Field(
        None, description="Checks of the destination's planned rows together."
    )
    min: float | None = Field(None, description="The new value is at least this.")
    max: float | None = Field(None, description="The new value is at most this.")
    max_change_pct: float | None = Field(
        None, description="Rises at most this % of the current value (negative: must fall)."
    )
    min_change_pct: float | None = Field(
        None, description="Changes by at least this % (e.g. -5: falls at most 5%)."
    )
    max_change_abs: float | None = Field(None, description="Rises at most this much.")
    min_change_abs: float | None = Field(
        None, description="Changes by at least this much (e.g. -2: falls at most 2)."
    )
    no_decrease: bool = Field(False, description="The new value is not below the current one.")
    no_increase: bool = Field(False, description="The new value is not above the current one.")
    unchanged: bool = Field(False, description="The value must not change.")
    decimals: int | None = Field(None, ge=0, le=12, description="At most this many decimals.")
    multiple_of: float | None = Field(None, gt=0, description="A multiple of this, e.g. 0.05.")
    when: str | None = Field(
        None,
        description="Check only rows where this job expression is true (was, new, change, "
        "change_pct are this guard's field; also was_<field>, new_<field>, input columns).",
    )
    on_fail: OnFail | None = Field(
        None,
        description="stop: fail before writing; review: hold the row back and list it; "
        "skip: hold it back, only counted; clamp: write the violated bound; warn: write and "
        "report. Default: review (stop for a total guard).",
    )

    @model_validator(mode="after")
    def _kind(self) -> Guard:
        kinds = [k for k in ("field", "expression", "total") if self._has(k)]
        if len(kinds) != 1:
            raise ValueError("a guard has exactly one of `field`, `expression` or `total`")
        return self

    def _has(self, kind: str) -> bool:
        if kind == "field":
            return bool(self.field_ and self.field_.strip())
        if kind == "expression":
            return bool(self.expression and self.expression.strip())
        return self.total is not None

    @property
    def kind(self) -> str:
        return (
            "field" if self._has("field") else "expression" if self._has("expression") else "total"
        )

    @property
    def action(self) -> str:
        return self.on_fail or ("stop" if self.kind == "total" else "review")

    def rules(self) -> list[tuple[str, Any]]:
        """The row rules set on a field guard, in the order they are checked."""
        out = []
        for k in ROW_RULES:
            v = getattr(self, k)
            if v is True or (v is not None and v is not False):
                out.append((k, v))
        return out

    def label(self, i: int | None = None) -> str:
        if self.name:
            return self.name
        if self.kind == "field":
            return str(self.field_)
        if self.kind == "expression":
            return str(self.expression)
        return "total" if i is None else f"total {i + 1}"

    def needs_was(self) -> bool:
        if self.kind == "field" and any(k in CHANGE_RULES for k, _ in self.rules()):
            return True
        if self.total is not None and self.total.parts():
            # Every total measures changes (changed rows too).
            return True
        return any(bool(_WAS_WORDS.search(t or "")) for t in (self.expression, self.when))


def guards_field() -> Any:
    return Field(
        default_factory=list,
        description="Numeric safety rules checked after planning, before writing: min / "
        "max, change caps against the current value, rounding, row expressions and totals; "
        "see Guard.",
    )


def rule_text(rule: str, value: Any) -> str:
    if value is True:
        return rule
    return f"{rule} {_fmt(value)}"


def _fmt(v: Any) -> str:
    if isinstance(v, Decimal):
        return format(v.normalize() if v == v.to_integral_value() else v, "f")
    if isinstance(v, float):
        if math.isinf(v):
            return "∞" if v > 0 else "-∞"
        return repr(v).removesuffix(".0") if v.is_integer() else repr(v)
    return str(v)


# Configuration problems


def destination_fields(d: Any) -> tuple[list[str] | None, bool, str]:
    """(fields a guard may name, or None when any input column is a field; whether the
    destination has current values; its kind: dataverse / odata / file)."""
    typ = getattr(d, "type", "dataverse")
    cols = getattr(d, "columns", {}) or {}
    if typ == "dataverse":
        return [str(a).split(":", 1)[0] for a in cols], True, "dataverse"
    if typ in ("fo", "bc"):
        return (list(cols) or None), True, "odata"
    return (list(cols) or None), False, "file"


def guard_problems(
    d: Any,
    inputs: list[str] | None = None,
    vars: Mapping[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """(level, message) for each problem with a destination's guards: unknown fields,
    impossible bounds, rules a guard kind can't have, actions it can't take, expressions
    that don't compile. `inputs`: the destination's input columns, when known."""
    guards: list[Guard] = list(getattr(d, "guards", None) or [])
    if not guards:
        return []
    out: list[tuple[str, str]] = []
    fields, has_was, kind = destination_fields(d)
    action = getattr(d, "action", None) or getattr(d, "mode", None)
    if kind == "dataverse" and action not in ("create", "update", "upsert"):
        return [("error", f"guards apply to create, update and upsert, not {action}")]
    if kind == "odata" and action not in ("create", "update", "upsert"):
        return [("error", f"guards apply to create, update and upsert, not {action}")]
    creates_only = kind != "file" and action == "create"
    low_fields = {f.lower(): f for f in fields} if fields is not None else None
    low_inputs = {c.lower(): c for c in inputs} if inputs is not None else None

    def known_field(name: str) -> bool:
        if low_fields is not None:
            return name.lower() in low_fields
        return low_inputs is None or name.lower() in low_inputs

    def known_name(name: str) -> bool:
        return known_field(name) or (low_inputs is not None and name.lower() in low_inputs)

    # Names expressions may use (None: the input's columns are unknown, any name goes).
    names = None if inputs is None else expression_names(fields or inputs, inputs)
    for i, g in enumerate(guards):
        w = f"guards[{i}] ({g.label(i)})"

        def err(msg: str, w: str = w) -> None:
            out.append(("error", f"{w}: {msg}"))

        def warn(msg: str, w: str = w) -> None:
            out.append(("warning", f"{w}: {msg}"))

        rules = dict(g.rules())
        if g.kind != "field" and rules:
            err(f"{', '.join(rules)} go with `field`")
        if g.kind == "field":
            assert g.field_ is not None
            if not known_field(g.field_):
                where = "the destination's columns" if low_fields is not None else "its input"
                err(f"unknown field '{g.field_}' (not in {where})")
            if not rules:
                err("no rule: give min, max, a change rule, decimals or multiple_of")
            for lo, hi in (
                ("min", "max"),
                ("min_change_pct", "max_change_pct"),
                ("min_change_abs", "max_change_abs"),
            ):
                if (
                    rules.get(lo) is not None
                    and rules.get(hi) is not None
                    and rules[lo] > rules[hi]
                ):
                    err(f"impossible bounds: {lo} {_fmt(rules[lo])} > {hi} {_fmt(rules[hi])}")
            if g.no_decrease and g.no_increase and not g.unchanged:
                warn("no_decrease and no_increase together mean unchanged")
            if g.no_decrease and any(
                (rules.get(k) is not None and rules[k] < 0)
                for k in ("max_change_pct", "max_change_abs")
            ):
                err("impossible bounds: no_decrease with a negative max change")
            if g.no_increase and any(
                (rules.get(k) is not None and rules[k] > 0)
                for k in ("min_change_pct", "min_change_abs")
            ):
                err("impossible bounds: no_increase with a positive min change")
            if g.unchanged and any(
                (rules.get(k) is not None and rules[k] > 0)
                for k in ("min_change_pct", "min_change_abs")
            ):
                err("impossible bounds: unchanged with a positive min change")
            if g.unchanged and any(
                (rules.get(k) is not None and rules[k] < 0)
                for k in ("max_change_pct", "max_change_abs")
            ):
                err("impossible bounds: unchanged with a negative max change")
            if (
                g.min is not None
                and g.max is not None
                and g.multiple_of is not None
                and _no_multiple_between(g.min, g.max, g.multiple_of)
            ):
                err(
                    f"impossible bounds: no multiple of {_fmt(g.multiple_of)} between "
                    f"{_fmt(g.min)} and {_fmt(g.max)}"
                )
            changes = [k for k in rules if k in CHANGE_RULES]
            if changes and not has_was:
                err(
                    f"{', '.join(changes)} need the current value, which a "
                    f"{getattr(d, 'type', 'file')} destination doesn't have; use min, max, "
                    "decimals or multiple_of"
                )
            elif changes and creates_only:
                warn(f"action create: {', '.join(changes)} never apply (no current value)")
        if g.kind == "expression" and g.action == "clamp":
            err("on_fail clamp needs a field guard (an expression has no bound to clamp to)")
        if g.kind == "total":
            assert g.total is not None
            parts = g.total.parts()
            if not parts:
                err(
                    "total: give sum_change, avg_change, max_change, changed_rows, "
                    "share_changed_pct or outliers"
                )
            if g.action == "clamp":
                err("on_fail clamp needs a field guard (a total has no row value to clamp)")
            elif g.action in ("review", "skip") and any(k != "outliers" for k, _ in parts):
                err(
                    f"on_fail {g.action} on a total holds back rows only for outliers; "
                    "use stop or warn"
                )
            if g.when:
                err("`when` goes with field and expression guards")
            for k, part in parts:
                lo, hi = getattr(part, "min", None), getattr(part, "max", None)
                if lo is not None and hi is not None and lo > hi:
                    err(f"impossible bounds: {k} min {_fmt(lo)} > max {_fmt(hi)}")
                if k in ("sum_change", "avg_change", "max_change") and lo is None and hi is None:
                    err(f"{k}: give min and / or max")
                if k in ("changed_rows", "share_changed_pct") and lo is None and hi is None:
                    err(f"{k}: give min and / or max")
                f = getattr(part, "field_", None)
                if f and not known_field(f):
                    err(f"{k}: unknown field '{f}'")
                t = getattr(part, "times", None)
                if t and not known_name(t):
                    err(f"{k}: unknown column '{t}' (times)")
                if k != "changed_rows" and k != "share_changed_pct" and not has_was:
                    err(f"{k} needs current values, which this destination doesn't have")
        for what, text in (("expression", g.expression), ("when", g.when)):
            if not text:
                continue
            local = LOCAL_NAMES if g.kind == "field" else ()
            if not has_was and _WAS_WORDS.search(text):
                err(f"{what}: this destination has no current values (was / change)")
                continue
            problem = compile_problem(text, [*names, *local] if names is not None else None, vars)
            if problem:
                err(f"{what}: {problem}")
    return out


def _no_multiple_between(lo: float, hi: float, step: float) -> bool:
    try:
        a, b, m = Decimal(str(lo)), Decimal(str(hi)), Decimal(str(step))
    except InvalidOperation:
        return False
    first = (a / m).to_integral_value(rounding="ROUND_CEILING") * m
    return first > b


def expression_names(fields: list[str] | None, inputs: list[str] | None) -> list[str] | None:
    """Column names an expression guard can use (None: unknown, any name is accepted)."""
    if fields is None:
        return None
    out = list(inputs or [])
    for f in fields:
        out += [p + f for p in PREFIXES]
    return out


def compile_problem(
    text: str, columns: list[str] | None, vars: Mapping[str, Any] | None
) -> str | None:
    from d365tool.jobs.expressions import Untranslatable, compile_expression

    try:
        compile_expression(text, columns, dict(vars) if vars is not None else None)
    except Untranslatable as e:
        return str(e)
    return None


# Evaluation


class GuardError(Exception):
    """A guard can't be evaluated (an expression that doesn't run)."""


class _NotNumber(Exception):
    pass


def num(v: Any) -> Decimal | None:
    """A value as a Decimal; None for no value; `_NotNumber` for anything else."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, bool):
        raise _NotNumber
    if isinstance(v, Decimal):
        if not v.is_finite():
            raise _NotNumber
        return v
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            raise _NotNumber
        return Decimal(repr(v))
    if isinstance(v, str):
        try:
            d = Decimal(v.strip())
        except InvalidOperation:
            raise _NotNumber from None
        if not d.is_finite():
            raise _NotNumber
        return d
    raise _NotNumber


def as_value(d: Decimal, like: Any) -> Any:
    """A clamped Decimal in the type of the value it replaces."""
    if isinstance(like, int) and not isinstance(like, bool) and d == d.to_integral_value():
        return int(d)
    if isinstance(like, str):
        return format(d.normalize() if d == d.to_integral_value() else d, "f")
    if isinstance(like, Decimal):
        return d
    f = float(d)
    return int(f) if isinstance(like, int) and f.is_integer() else f


def round_half_up(d: Decimal, decimals: int) -> Decimal:
    return d.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)


def nearest_multiple(d: Decimal, step: Decimal) -> Decimal:
    out = (d / step).quantize(Decimal(1), rounding=ROUND_HALF_UP) * step
    exp = step.normalize().as_tuple().exponent
    if isinstance(exp, int) and exp < 0:
        out = out.quantize(Decimal(1).scaleb(exp), rounding=ROUND_HALF_UP)
    return out


@dataclass
class GuardRow:
    """One planned row as the guards see it."""

    key: Any
    # Destination field (lower case) -> the value that would be written.
    new: dict[str, Any]
    # Field (lower case) -> the current value; None: no current record (or not read).
    was: dict[str, Any] | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    # Whether the row changes something (None: worked out from new and was).
    changed: bool | None = None
    # Why there is no current value ("new record", ...), said in the row's guard note.
    no_was: str | None = None
    # How the row is named in examples ("row 12").
    ref: str = ""


@dataclass
class Effect:
    """What the guards make of one row."""

    notes: list[str] = field(default_factory=list)
    hold: str | None = None  # review / skip
    clamp: dict[str, Any] = field(default_factory=dict)
    # Clamped field -> its original value.
    original: dict[str, Any] = field(default_factory=dict)
    stop: bool = False
    warned: bool = False
    failed: bool = False

    def text(self) -> str:
        return "; ".join(dict.fromkeys(self.notes))

    def merge(self, other: Effect) -> None:
        self.notes += other.notes
        if other.hold == "review" or (other.hold and not self.hold):
            self.hold = other.hold
        self.clamp.update(other.clamp)
        for k, v in other.original.items():
            self.original.setdefault(k, v)
        self.stop = self.stop or other.stop
        self.warned = self.warned or other.warned
        self.failed = self.failed or other.failed


@dataclass
class RuleStat:
    guard: str
    field: str
    rule: str
    on_fail: str
    kind: str = "row"  # row / expression / total
    checked: int = 0
    passed: int = 0
    failed: int = 0
    clamped: int = 0
    held: int = 0
    warned: int = 0
    not_checked: int = 0
    value: Any = None
    examples: list[str] = field(default_factory=list)

    def example(self, text: str) -> None:
        if len(self.examples) < EXAMPLES:
            self.examples.append(text)

    def as_dict(self) -> dict[str, Any]:
        return {
            "guard": self.guard,
            "field": self.field,
            "rule": self.rule,
            "on_fail": self.on_fail,
            "kind": self.kind,
            "checked": self.checked,
            "passed": self.passed,
            "failed": self.failed,
            "clamped": self.clamped,
            "held": self.held,
            "warned": self.warned,
            "not_checked": self.not_checked,
            "value": self.value,
            "examples": list(self.examples),
        }


@dataclass
class _Total:
    rows: list[tuple[Any, Decimal, str]] = field(default_factory=list)
    sum: Decimal = Decimal(0)
    count: int = 0
    largest: Decimal | None = None


class Evaluator:
    """Checks a destination's guards on its planned rows, a batch at a time (`rows`), then
    the totals (`finish`). `verify`: a reviewed dry run being applied, whose held rows are
    already gone; any row that would now be held, clamped or stop the run is a mismatch."""

    def __init__(
        self,
        guards: list[Guard],
        fields: Iterable[str],
        *,
        vars: Mapping[str, Any] | None = None,
        verify: bool = False,
        has_was: bool = True,
    ) -> None:
        self.guards = list(guards)
        self.fields = list(dict.fromkeys(f.lower() for f in fields))
        for g in self.guards:
            if g.kind == "field" and g.field_ and g.field_.lower() not in self.fields:
                self.fields.append(g.field_.lower())
        self.vars = dict(vars or {})
        self.verify = verify
        self.has_was = has_was
        self.stats: list[list[RuleStat]] = []
        for i, g in enumerate(self.guards):
            label = g.label(i)
            if g.kind == "field":
                self.stats.append(
                    [
                        RuleStat(label, str(g.field_), rule_text(k, v), g.action)
                        for k, v in g.rules()
                    ]
                )
            elif g.kind == "expression":
                self.stats.append(
                    [RuleStat(label, "", f"expression: {g.expression}", g.action, "expression")]
                )
            else:
                assert g.total is not None
                self.stats.append(
                    [
                        RuleStat(label, _total_field(p), _total_text(k, p), g.action, "total")
                        for k, p in g.total.parts()
                    ]
                )
        self.totals: dict[tuple[int, int], _Total] = {}
        self.rows_seen = 0
        self.unchanged = 0
        self.changed = 0
        self.stops: list[str] = []
        self.warnings: list[str] = []
        self.held = 0
        self.clamped_rows = 0
        self._db: sqlite3.Connection | None = None
        self._sql: dict[tuple[int, str], str] = {}

    @property
    def needs_was(self) -> bool:
        return any(g.needs_was() for g in self.guards)

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    # rows

    def rows(self, rows: list[GuardRow]) -> dict[Any, Effect]:
        """Check the row guards on a batch of rows; returns the effect on each row that a
        guard failed on (or noted). Clamped values are already set in each row's `new`."""
        effects: dict[Any, Effect] = {}
        if not rows:
            return effects
        masks = self._masks(rows)
        for i, g in enumerate(self.guards):
            if g.kind == "total":
                continue
            stats = self.stats[i]
            when = masks.get((i, "when"))
            if g.kind == "expression":
                res = masks[(i, "expression")]
                st = stats[0]
                for k, r in enumerate(rows):
                    if when is not None and when[k] != 1:
                        continue
                    if res[k] is None:
                        st.not_checked += 1
                        continue
                    st.checked += 1
                    if res[k] == 1:
                        st.passed += 1
                        continue
                    self._fail(st, g, r, "not true", effects)
                continue
            for k, r in enumerate(rows):
                if when is not None and when[k] != 1:
                    continue
                self._check_field(i, g, r, effects)
        for r in rows:
            e = effects.get(r.key)
            if e is not None and e.hold:
                # A held row isn't written: its values stay as planned.
                self.held += 1
                for k in list(e.clamp):
                    r.new[k] = e.original.get(k, r.new.get(k))
                continue
            if e is not None and e.clamp:
                self.clamped_rows += 1
            self._count(r)
        return effects

    def add_unchanged(self, n: int) -> None:
        """Rows planned to change nothing (left out before the guards): they count in the
        share of rows that change."""
        self.unchanged += n

    def _check_field(self, i: int, g: Guard, r: GuardRow, effects: dict[Any, Effect]) -> None:
        f = str(g.field_).lower()
        stats = self.stats[i]
        rules = g.rules()
        if f not in {k.lower() for k in r.new}:
            for st in stats:
                st.not_checked += 1
            return
        key = next(k for k in r.new if k.lower() == f)
        raw = r.new[key]
        try:
            new = num(raw)
        except _NotNumber:
            for st in stats:
                st.checked += 1
                self._fail(st, g, r, f"'{raw}' is not a number", effects)
            return
        if new is None:
            for st in stats:
                st.not_checked += 1
            return
        was, why = self._was(r, f)
        noted = False
        original = new
        clamp_to: Decimal | None = None
        failures: list[tuple[RuleStat, str]] = []
        for (rule, limit), st in zip(rules, stats, strict=True):
            if rule in CHANGE_RULES and was is None:
                st.not_checked += 1
                if not noted:
                    e = effects.setdefault(r.key, Effect())
                    e.notes.append(f"{g.label(i)}: change rules not checked ({why})")
                    noted = True
                continue
            st.checked += 1
            ok, bound, detail = _check(rule, limit, new, was)
            if ok:
                st.passed += 1
                continue
            failures.append((st, detail))
            if g.action == "clamp" and bound is not None:
                new = bound
                clamp_to = bound
        if not failures:
            return
        if g.action == "clamp" and clamp_to is not None:
            # The clamped value must pass every rule; otherwise the row is held for review.
            still = [
                rule_text(rule, limit)
                for rule, limit in rules
                if not (rule in CHANGE_RULES and was is None)
                and not _check(rule, limit, new, was)[0]
            ]
            if not still and not self.verify:
                out = as_value(new, raw)
                e = effects.setdefault(r.key, Effect())
                for st, detail in failures:
                    st.failed += 1
                    st.clamped += 1
                    st.example(f"{r.ref}: {detail}")
                e.notes.append(
                    f"{g.label(i)}: {'; '.join(d for _, d in failures)}; clamped "
                    f"{_fmt(original)} → {_fmt(new)}"
                )
                e.original.setdefault(key, raw)
                e.clamp[key] = out
                e.failed = True
                r.new[key] = out
                return
            if not self.verify:
                e = effects.setdefault(r.key, Effect())
                for st, detail in failures:
                    st.failed += 1
                    st.held += 1
                    st.example(f"{r.ref}: {detail}")
                e.notes.append(
                    f"{g.label(i)}: {'; '.join(d for _, d in failures)}; can't clamp "
                    f"({_fmt(new)} breaks {', '.join(still)}), held for review"
                )
                e.hold = "review"
                e.failed = True
                return
        for st, detail in failures:
            self._fail(st, g, r, detail, effects)

    def _was(self, r: GuardRow, f: str) -> tuple[Decimal | None, str]:
        if r.was is None:
            return None, r.no_was or "no current value"
        low = {k.lower(): v for k, v in r.was.items()}
        if f not in low:
            return None, "no current value"
        try:
            got = num(low[f])
        except _NotNumber:
            return None, "the current value is not a number"
        if got is None:
            return None, "the current value is empty"
        return got, ""

    def _fail(
        self,
        st: RuleStat,
        g: Guard,
        r: GuardRow,
        detail: str,
        effects: dict[Any, Effect],
    ) -> None:
        msg = f"{st.guard}: {detail}"
        e = effects.setdefault(r.key, Effect())
        e.notes.append(msg)
        e.failed = True
        st.failed += 1
        st.example(f"{r.ref}: {detail}" if r.ref else detail)
        action = g.action
        if action == "clamp":
            # No bound to clamp to (not a number, ...): held for review instead.
            action = "review"
        if self.verify and action in ("review", "skip", "clamp"):
            self.stops.append(
                f"{msg} ({r.ref}): the reviewed dry run didn't hold this row back; the guards "
                "now give another result"
            )
            e.stop = True
            return
        if action == "stop":
            e.stop = True
            if len(self.stops) < EXAMPLES:
                self.stops.append(f"{msg} ({r.ref})" if r.ref else msg)
        elif action == "warn":
            e.warned = True
            st.warned += 1
        else:
            if action == "review" or e.hold != "review":
                e.hold = action
            st.held += 1

    def _count(self, r: GuardRow) -> None:
        """A row that will be written, for the totals."""
        self.rows_seen += 1
        changed = r.changed if r.changed is not None else _changed(r)
        if changed:
            self.changed += 1
        for i, g in enumerate(self.guards):
            if g.kind != "total" or g.total is None:
                continue
            for j, (k, part) in enumerate(g.total.parts()):
                f = getattr(part, "field_", None)
                if not f:
                    continue
                if k == "outliers" and self.verify and g.action in ("review", "skip"):
                    continue
                t = self.totals.setdefault((i, j), _Total())
                change = self._change(r, f)
                if change is None:
                    self.stats[i][j].not_checked += 1
                    continue
                times = getattr(part, "times", None)
                if times:
                    m = self._times(r, times)
                    if m is None:
                        self.stats[i][j].not_checked += 1
                        continue
                    change *= m
                self.stats[i][j].checked += 1
                t.sum += change
                t.count += 1
                if t.largest is None or abs(change) > t.largest:
                    t.largest = abs(change)
                if k == "outliers":
                    t.rows.append((r.key, abs(change), r.ref))

    def _change(self, r: GuardRow, f: str) -> Decimal | None:
        low = {k.lower(): v for k, v in r.new.items()}
        try:
            new = num(low.get(f.lower()))
        except _NotNumber:
            return None
        was, _ = self._was(r, f.lower())
        if new is None or was is None:
            return None
        return new - was

    def _times(self, r: GuardRow, name: str) -> Decimal | None:
        low = {k.lower(): v for k, v in r.new.items()}
        if name.lower() in low:
            v = low[name.lower()]
        else:
            v = {k.lower(): x for k, x in r.inputs.items()}.get(name.lower())
        try:
            return num(v)
        except _NotNumber:
            return None

    # totals

    def finish(self) -> dict[Any, Effect]:
        """Check the totals over every row seen; returns the effects on outlier rows."""
        effects: dict[Any, Effect] = {}
        for i, g in enumerate(self.guards):
            if g.kind != "total" or g.total is None:
                continue
            for j, (k, part) in enumerate(g.total.parts()):
                st = self.stats[i][j]
                t = self.totals.get((i, j), _Total())
                if k == "outliers":
                    if self.verify and g.action in ("review", "skip"):
                        st.value = "checked in the reviewed dry run"
                        continue
                    self._outliers(i, g, part, t, st, effects)
                    continue
                value: Decimal | float | int | None
                if k == "sum_change":
                    value = t.sum if t.count else None
                elif k == "avg_change":
                    value = (t.sum / t.count) if t.count else None
                elif k == "max_change":
                    value = t.largest
                elif k == "changed_rows":
                    value = self.changed
                    st.checked = self.rows_seen + self.unchanged
                else:
                    seen = self.rows_seen + self.unchanged
                    value = Decimal(self.changed * 100) / Decimal(seen) if seen else None
                    st.checked = seen
                if value is None:
                    st.value = None
                    st.not_checked = st.not_checked or 1
                    continue
                st.value = _round_value(value)
                lo, hi = getattr(part, "min", None), getattr(part, "max", None)
                bad = None
                if lo is not None and Decimal(str(value)) < Decimal(str(lo)):
                    bad = f"{_fmt(st.value)} is below min {_fmt(lo)}"
                elif hi is not None and Decimal(str(value)) > Decimal(str(hi)):
                    bad = f"{_fmt(st.value)} is over max {_fmt(hi)}"
                if bad is None:
                    st.passed = 1
                    continue
                st.failed = 1
                msg = f"{g.label(i)}: {_total_text(k, part)}: {bad}"
                st.example(msg)
                if g.action == "stop":
                    self.stops.append(msg)
                else:
                    st.warned = 1
                    self.warnings.append(msg)
        return effects

    def _outliers(
        self,
        i: int,
        g: Guard,
        part: Outliers,
        t: _Total,
        st: RuleStat,
        effects: dict[Any, Effect],
    ) -> None:
        moved = sorted(c for _, c, _ in t.rows if c)
        if not moved:
            st.value = 0
            return
        mid = len(moved) // 2
        median = moved[mid] if len(moved) % 2 else (moved[mid - 1] + moved[mid]) / 2
        limit = median * Decimal(str(part.change_vs_median))
        bad = [(key, c, ref) for key, c, ref in t.rows if c > limit]
        st.value = len(bad)
        st.failed = len(bad)
        st.passed = st.checked - len(bad)
        if not bad:
            return
        what = (
            f"{part.field_} change more than {_fmt(part.change_vs_median)}× the median "
            f"({_fmt(_round_value(median))})"
        )
        if g.action == "stop":
            self.stops.append(f"{g.label(i)}: {len(bad)} row(s) whose {what}")
        elif g.action == "warn":
            self.warnings.append(f"{g.label(i)}: {len(bad)} row(s) whose {what}")
        for key, c, ref in bad:
            msg = f"{g.label(i)}: outlier, {part.field_} changes by {_fmt(_round_value(c))}"
            st.example(f"{ref}: {msg}" if ref else msg)
            e = effects.setdefault(key, Effect(failed=True))
            e.notes.append(msg)
            if g.action in ("review", "skip"):
                if not e.hold:
                    self.held += 1
                e.hold = "review" if g.action == "review" or e.hold == "review" else "skip"
                st.held += 1
            elif g.action == "warn":
                e.warned = True
                st.warned += 1
            else:
                e.stop = True

    # SQL for expressions and `when`

    def _masks(self, rows: list[GuardRow]) -> dict[tuple[int, str], list[int | None]]:
        """(guard, "when" / "expression") -> 1 / 0 / None per row."""
        jobs = [
            (i, what, text)
            for i, g in enumerate(self.guards)
            for what, text in (("when", g.when), ("expression", g.expression))
            if text and g.kind != "total"
        ]
        if not jobs:
            return {}
        db = self._conn()
        cols = self._table(db, rows)
        out: dict[tuple[int, str], list[int | None]] = {}
        for i, what, text in jobs:
            g = self.guards[i]
            sql = self._sql.get((i, what))
            if sql is None:
                from d365tool.jobs.expressions import Untranslatable, compile_expression

                names = list(cols)
                if g.kind == "field":
                    names += list(LOCAL_NAMES)
                try:
                    expr, _ = compile_expression(text, names, self.vars)
                except Untranslatable as e:
                    raise GuardError(f"guard {g.label(i)}: {what}: {e}") from None
                inner = "_g"
                if g.kind == "field":
                    f = str(g.field_).lower()
                    alias = ", ".join(
                        f"{_q(cols[p + f])} AS {_q(n)}"
                        for p, n in (
                            ("was_", "was"),
                            ("new_", "new"),
                            ("new_", "will_be"),
                            ("change_", "change"),
                            ("change_pct_", "change_pct"),
                        )
                    )
                    inner = f"(SELECT *, {alias} FROM _g)"
                sql = (
                    f"SELECT CASE WHEN ({expr}) THEN 1 WHEN NOT ({expr}) THEN 0 END "
                    f"FROM {inner} ORDER BY _k"
                )
                self._sql[(i, what)] = sql
            try:
                got = [r[0] for r in db.execute(sql, self.vars).fetchall()]
            except sqlite3.Error as e:
                raise GuardError(f"guard {g.label(i)}: {what}: {e}") from None
            out[(i, what)] = got
        return out

    def _conn(self) -> sqlite3.Connection:
        if self._db is None:
            from d365tool.jobs import sqlfuncs

            self._db = sqlfuncs.connect()
        return self._db

    def _table(self, db: sqlite3.Connection, rows: list[GuardRow]) -> dict[str, str]:
        """Fill `_g` with the batch; returns lower-case name -> column name."""
        names: dict[str, str] = {}
        derived = {p + f for f in self.fields for p in PREFIXES}
        reserved = derived | set(LOCAL_NAMES) | {"_k"}
        for r in rows:
            for c in r.inputs:
                if c.lower() not in reserved:
                    names.setdefault(c.lower(), c)
        for f in self.fields:
            for p in PREFIXES:
                names[p + f] = p + f
        cols = list(names.values())
        db.execute("DROP TABLE IF EXISTS _g")
        db.execute(
            "CREATE TEMP TABLE _g (_k INTEGER PRIMARY KEY, " + ", ".join(_q(c) for c in cols) + ")"
        )
        data = []
        for k, r in enumerate(rows):
            low_in = {c.lower(): v for c, v in r.inputs.items()}
            low_new = {c.lower(): v for c, v in r.new.items()}
            low_was = {c.lower(): v for c, v in (r.was or {}).items()}
            vals: list[Any] = [k]
            for low in names:
                if low in derived:
                    prefix = next(
                        p for p in PREFIXES if low.startswith(p) and low[len(p) :] in self.fields
                    )
                    f = low[len(prefix) :]
                    vals.append(_sql_value(_derived(prefix, low_new.get(f), low_was.get(f), r.was)))
                else:
                    vals.append(_sql_value(low_in.get(low)))
            data.append(vals)
        marks = ", ".join("?" for _ in range(len(cols) + 1))
        db.executemany(f"INSERT INTO _g VALUES ({marks})", data)
        return names

    def summary(self) -> list[dict[str, Any]]:
        return [st.as_dict() for stats in self.stats for st in stats]


def _derived(prefix: str, new: Any, was: Any, has: dict[str, Any] | None) -> Any:
    if prefix == "new_":
        return new
    if prefix == "was_":
        return was if has is not None else None
    try:
        n, w = num(new), num(was)
    except _NotNumber:
        return None
    if n is None or w is None or has is None:
        return None
    if prefix == "change_":
        return n - w
    if w == 0:
        return Decimal(0) if n == 0 else None
    return (n - w) / abs(w) * 100


def _check(
    rule: str, limit: Any, new: Decimal, was: Decimal | None
) -> tuple[bool, Decimal | None, str]:
    """(passes, the bound to clamp to, what failed) of one rule on one value."""
    lim = Decimal(str(limit)) if not isinstance(limit, bool) else None
    if rule == "min":
        assert lim is not None
        return new >= lim, lim, f"{_fmt(new)} is below min {_fmt(limit)}"
    if rule == "max":
        assert lim is not None
        return new <= lim, lim, f"{_fmt(new)} is over max {_fmt(limit)}"
    if rule == "decimals":
        r = round_half_up(new, int(limit))
        return new == r, r, f"{_fmt(new)} has more than {limit} decimals"
    if rule == "multiple_of":
        assert lim is not None
        r = nearest_multiple(new, lim)
        return new % lim == 0, r, f"{_fmt(new)} is not a multiple of {_fmt(limit)}"
    assert was is not None
    change = new - was
    move = f"{_fmt(was)} → {_fmt(new)}"
    if rule in ("max_change_pct", "min_change_pct"):
        assert lim is not None
        bound = was + abs(was) * lim / 100
        if was == 0:
            pct_text = "from 0"
            ok = change == 0 or (change < 0 if rule == "max_change_pct" else change > 0)
            if lim == 0:
                ok = change <= 0 if rule == "max_change_pct" else change >= 0
        else:
            pct = change / abs(was) * 100
            pct_text = f"{pct:+.1f}%"
            ok = pct <= lim if rule == "max_change_pct" else pct >= lim
        word = "over" if rule == "max_change_pct" else "below"
        return ok, bound, f"{move} ({pct_text}) is {word} {rule} {_fmt(limit)}"
    if rule == "max_change_abs":
        assert lim is not None
        return change <= lim, was + lim, f"{move} ({_signed(change)}) is over {rule} {_fmt(limit)}"
    if rule == "min_change_abs":
        assert lim is not None
        return change >= lim, was + lim, f"{move} ({_signed(change)}) is below {rule} {_fmt(limit)}"
    if rule == "no_decrease":
        return change >= 0, was, f"{move} decreases (no_decrease)"
    if rule == "no_increase":
        return change <= 0, was, f"{move} increases (no_increase)"
    if rule == "unchanged":
        return change == 0, was, f"{move} changes (unchanged)"
    raise ValueError(f"unknown rule {rule}")


def _signed(d: Decimal) -> str:
    return ("+" if d > 0 else "") + _fmt(d)


def _round_value(v: Any) -> Any:
    if isinstance(v, Decimal):
        q = v.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        q = q.normalize() if q == q.to_integral_value() else q.normalize()
        return int(q) if q == q.to_integral_value() else float(q)
    return v


def _changed(r: GuardRow) -> bool:
    if r.was is None:
        return True
    low = {k.lower(): v for k, v in r.was.items()}
    for k, v in r.new.items():
        if k.lower() not in low:
            continue
        w = low[k.lower()]
        try:
            a, b = num(v), num(w)
        except _NotNumber:
            if str(v) != str(w):
                return True
            continue
        if a != b:
            return True
    return False


def _total_field(p: Any) -> str:
    f = getattr(p, "field_", None)
    return str(f) if f else ""


def _total_text(k: str, p: Any) -> str:
    bounds = [
        f"{w} {_fmt(v)}"
        for w, v in (("min", getattr(p, "min", None)), ("max", getattr(p, "max", None)))
        if v is not None
    ]
    if k == "outliers":
        return f"outliers: {p.field_} change > {_fmt(p.change_vs_median)}× median"
    if k in ("changed_rows", "share_changed_pct"):
        return f"{k} " + ", ".join(bounds)
    times = f" × {p.times}" if getattr(p, "times", None) else ""
    return f"{k} {p.field_}{times} " + ", ".join(bounds)


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sql_value(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, dict | list):
        return json.dumps(v, default=str)
    if v is None or isinstance(v, str | int | float | bytes):
        return v
    return str(v)


def summary_counts(stats: list[dict[str, Any]]) -> dict[str, int]:
    """Rows failed / clamped / held / warned over a destination's guard results."""
    out = {"failed": 0, "clamped": 0, "held": 0, "warned": 0}
    for s in stats:
        for k in out:
            out[k] += int(s.get(k) or 0)
    return out
