"""Decimal-safe rounding and price arithmetic for job SQL and expressions.

Binary floating point can't hold most decimals exactly: 1.10 * 1.1 is
1.2100000000000002, so rounding it up to the cent gives 1.22. These functions read every
number as a `decimal.Decimal` instead: text exactly as written, and a float from its
shortest repr with noise past 15 significant digits dropped (as spreadsheets do), so that
value is 1.21 and 1.175 is 1.175. The arithmetic then happens in decimal.

`d365tool.jobs.sqlfuncs` registers them for SQL steps; `d365tool.jobs.expressions` emits
calls to them, so a SQL step and an expression give the same result.

Rounding modes (to a multiple of `step`):

- half_up: nearest; halves away from zero (1.175 -> 1.18, -1.175 -> -1.18)
- half_even: nearest; halves to the even multiple (1.165 -> 1.16, 1.175 -> 1.18)
- half_down: nearest; halves toward zero (1.175 -> 1.17)
- up: toward +infinity, a ceiling (1.171 -> 1.18, -1.179 -> -1.17)
- down: toward -infinity, a floor (1.179 -> 1.17, -1.171 -> -1.18)
- toward_zero: drop the rest (1.179 -> 1.17, -1.179 -> -1.17)
- away_from_zero: (1.171 -> 1.18, -1.171 -> -1.18)
- none: no rounding

An empty (NULL) argument gives an empty result; CLAMP's bounds are the exception (an
empty bound is no bound). A value that isn't a number gives an empty result too. A setting
that is always wrong (a step that isn't a positive number, an unknown mode) raises
`RoundingError` naming the function.
"""

from __future__ import annotations

import math
import re
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    ROUND_UP,
    Decimal,
    localcontext,
)
from typing import Any

MODES: dict[str, str] = {
    "half_up": ROUND_HALF_UP,
    "half_even": ROUND_HALF_EVEN,
    "half_down": ROUND_HALF_DOWN,
    "up": ROUND_CEILING,
    "down": ROUND_FLOOR,
    "toward_zero": ROUND_DOWN,
    "away_from_zero": ROUND_UP,
}
MODE_NAMES: tuple[str, ...] = (*MODES, "none")
MODE_ALIASES = {
    "ceiling": "up",
    "floor": "down",
    "bankers": "half_even",
    "truncate": "toward_zero",
}
ENDING_MODES: tuple[str, ...] = ("nearest", "up", "down")
DEFAULT_STEP = Decimal("0.01")
SIGNIFICANT = 15

_NUMBER = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


class RoundingError(ValueError):
    pass


def to_decimal(v: Any) -> Decimal | None:
    """A number as a Decimal: text and integers exactly, a float from its shortest repr
    rounded to 15 significant digits; None for anything else (NULL, text that isn't a
    number, infinity)."""
    if v is None:
        return None
    if isinstance(v, Decimal):
        return v if v.is_finite() else None
    if isinstance(v, bool):
        return Decimal(int(v))
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            return None
        d = Decimal(repr(v))
        if len(d.as_tuple().digits) > SIGNIFICANT and d:
            with localcontext() as ctx:
                ctx.prec = SIGNIFICANT
                ctx.rounding = ROUND_HALF_EVEN
                d = _trim(+d)
        return d
    if isinstance(v, str):
        t = v.strip()
        if _NUMBER.match(t):
            return Decimal(t)
    return None


def _trim(d: Decimal) -> Decimal:
    """Drop trailing zeros after the point (210.000000000000 -> 210, 2.10 -> 2.1)."""
    if d == d.to_integral_value():
        return d.to_integral_value()
    return d.normalize()


def as_number(d: Decimal | None) -> int | float | None:
    """A Decimal as the SQLite value: a whole number for a result with no decimal places
    (a step of 1, 5, 10, ...), else a float."""
    if d is None:
        return None
    if d.as_tuple().exponent >= 0 and abs(d) < 2**63:  # type: ignore[operator]
        return int(d)
    return float(d)


def mode_name(fn: str, mode: Any, allowed: tuple[str, ...] = MODE_NAMES) -> str:
    """A rounding mode as its canonical name; RoundingError lists the allowed ones."""
    key = re.sub(r"[\s-]+", "_", str(mode).strip().lower())
    if key not in allowed and MODE_ALIASES.get(key) in allowed:
        key = MODE_ALIASES[key]
    if key not in allowed:
        raise RoundingError(f"{fn}: rounding must be one of {', '.join(allowed)}; got '{mode}'")
    return key


def step_value(fn: str, step: Any, what: str = "step") -> Decimal:
    d = to_decimal(step)
    if d is None or d <= 0:
        raise RoundingError(
            f"{fn}: {what} must be a positive number such as 0.01, 0.05 or 1; got '{step}'"
        )
    return d


def round_decimal(d: Decimal, step: Decimal, mode: str) -> Decimal:
    """`d` rounded to a multiple of `step` in a canonical mode."""
    if mode == "none":
        return d
    with localcontext() as ctx:
        ctx.prec = 60
        n = (d / step).to_integral_value(rounding=MODES[mode])
        return n * step


def _round(fn: str, x: Any, step: Any, mode: str) -> int | float | None:
    s = step_value(fn, step)
    d = to_decimal(x)
    return None if d is None else as_number(round_decimal(d, s, mode))


def round_half_up(x: Any, step: Any = DEFAULT_STEP) -> int | float | None:
    return _round("ROUND_HALF_UP", x, step, "half_up")


def round_half_even(x: Any, step: Any = DEFAULT_STEP) -> int | float | None:
    return _round("ROUND_HALF_EVEN", x, step, "half_even")


def round_half_down(x: Any, step: Any = DEFAULT_STEP) -> int | float | None:
    return _round("ROUND_HALF_DOWN", x, step, "half_down")


def round_up(x: Any, step: Any = DEFAULT_STEP) -> int | float | None:
    return _round("ROUND_UP", x, step, "up")


def round_down(x: Any, step: Any = DEFAULT_STEP) -> int | float | None:
    return _round("ROUND_DOWN", x, step, "down")


def round_toward_zero(x: Any, step: Any = DEFAULT_STEP) -> int | float | None:
    return _round("ROUND_TOWARD_ZERO", x, step, "toward_zero")


def round_away_from_zero(x: Any, step: Any = DEFAULT_STEP) -> int | float | None:
    return _round("ROUND_AWAY_FROM_ZERO", x, step, "away_from_zero")


def round_to_step(x: Any, step: Any = DEFAULT_STEP, mode: Any = "half_up") -> int | float | None:
    """Round in any mode, named by text (half_up, up, none, ...)."""
    m = mode_name("ROUND_TO_STEP", mode)
    if m == "none":
        step_value("ROUND_TO_STEP", step)
        d = to_decimal(x)
        return None if d is None else as_number(d)
    return _round("ROUND_TO_STEP", x, step, m)


def ending_period(ending: Decimal) -> Decimal:
    """The spacing of prices with an ending: one place above its first digit (0.09 -> 0.1,
    0.99 -> 1, 9 -> 10, 0.5 -> 1)."""
    return Decimal(1).scaleb(ending.adjusted() + 1)


def round_to_ending(
    x: Any, ending: Any, mode: Any = "nearest", period: Any = None
) -> int | float | None:
    """Move a price to the nearest value ending in `ending` (`up`: the next at or above,
    `down`: the last at or below, `nearest`: the closer, halves up). With ending 0.09,
    2.31 becomes 2.39 (up) or 2.29 (down); with 0.99, 2.31 becomes 2.99 or 1.99. `period`
    is the spacing of such prices (default: one place above the ending's first digit)."""
    fn = "ROUND_TO_ENDING"
    m = mode_name(fn, mode, ENDING_MODES)
    e = to_decimal(ending)
    if e is None or e < 0:
        raise RoundingError(f"{fn}: ending must be zero or a positive number; got '{ending}'")
    if period is None:
        if e == 0:
            raise RoundingError(f"{fn}: an ending of 0 needs a period, e.g. 1 or 10")
        p = ending_period(e)
    else:
        p = step_value(fn, period, "period")
    if e >= p:
        raise RoundingError(f"{fn}: ending {ending} must be below the period {as_number(p)}")
    d = to_decimal(x)
    if d is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 60
        k = (d - e) / p
        lo = k.to_integral_value(rounding=ROUND_FLOOR) * p + e
        hi = k.to_integral_value(rounding=ROUND_CEILING) * p + e
    if m == "up":
        out = hi
    elif m == "down":
        out = lo
    else:
        out = hi if hi - d <= d - lo else lo
    return as_number(out)


def clamp(x: Any, lo: Any, hi: Any) -> int | float | None:
    """`x` kept between `lo` and `hi`; an empty bound is no bound."""
    d = to_decimal(x)
    if d is None:
        return None
    low, high = to_decimal(lo), to_decimal(hi)
    if low is not None and high is not None and low > high:
        raise RoundingError(f"CLAMP: the lower bound {lo} is above the upper bound {hi}")
    if low is not None and d < low:
        d = low
    if high is not None and d > high:
        d = high
    return as_number(d)


def pct_change(old: Any, new: Any) -> float | None:
    """(new - old) / old * 100; empty when old is 0."""
    a, b = to_decimal(old), to_decimal(new)
    if a is None or b is None or a == 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 34
        return float((b - a) / a * 100)


def _adjust(fn: str, x: Any, by: Any, mode: Any, step: Any, pct: bool) -> int | float | None:
    m = mode_name(fn, mode)
    s = step_value(fn, step)
    d, a = to_decimal(x), to_decimal(by)
    if d is None or a is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 60
        raw = d * (1 + a / 100) if pct else d + a
    if m == "none":
        return as_number(_trim(raw))
    return as_number(round_decimal(raw, s, m))


def add_pct(
    x: Any, pct: Any, mode: Any = "half_up", step: Any = DEFAULT_STEP
) -> int | float | None:
    """x * (1 + pct / 100), rounded to `step` in `mode`."""
    return _adjust("ADD_PCT", x, pct, mode, step, pct=True)


def add_amount(
    x: Any, amount: Any, mode: Any = "half_up", step: Any = DEFAULT_STEP
) -> int | float | None:
    """x + amount, rounded to `step` in `mode`."""
    return _adjust("ADD_AMOUNT", x, amount, mode, step, pct=False)


def dec_sub(a: Any, b: Any) -> int | float | None:
    """a - b in decimal (2.1 - 2 is 0.1, not 0.10000000000000009)."""
    x, y = to_decimal(a), to_decimal(b)
    return None if x is None or y is None else as_number(x - y)


# SQL name -> (function, fewest arguments, most arguments).
SQL_FUNCTIONS: dict[str, tuple[Any, int, int]] = {
    "round_half_up": (round_half_up, 1, 2),
    "round_half_even": (round_half_even, 1, 2),
    "round_half_down": (round_half_down, 1, 2),
    "round_up": (round_up, 1, 2),
    "round_down": (round_down, 1, 2),
    "round_toward_zero": (round_toward_zero, 1, 2),
    "round_away_from_zero": (round_away_from_zero, 1, 2),
    "round_to_step": (round_to_step, 2, 3),
    "round_to_ending": (round_to_ending, 2, 4),
    "add_pct": (add_pct, 2, 4),
    "add_amount": (add_amount, 2, 4),
    "pct_change": (pct_change, 2, 2),
}
