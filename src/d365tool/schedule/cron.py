"""A small 5-field cron parser: lists, ranges, steps, names and `*`."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
DAYS = {d: i for i, d in enumerate("sun mon tue wed thu fri sat".split())}
MACROS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}


class CronError(ValueError):
    pass


def _parse_field(text: str, lo: int, hi: int, names: dict[str, int], label: str) -> frozenset[int]:
    values: set[int] = set()

    def num(tok: str) -> int:
        tok = tok.lower()
        if tok in names:
            return names[tok]
        if not tok.isdigit():
            raise CronError(f"{label}: '{tok}' is not a number")
        return int(tok)

    for part in text.split(","):
        if not part:
            raise CronError(f"{label}: empty list item")
        rng, sep, step_s = part.partition("/")
        step = 1
        if sep:
            if not step_s.isdigit() or int(step_s) < 1:
                raise CronError(f"{label}: bad step '{step_s}'")
            step = int(step_s)
        if rng == "*":
            start, end = lo, hi
        elif "-" in rng:
            a, _, b = rng.partition("-")
            start, end = num(a), num(b)
            if start > end:
                raise CronError(f"{label}: range {rng} runs backwards")
        else:
            start = num(rng)
            end = hi if sep else start
        if start < lo or end > hi or start > end:
            raise CronError(f"{label}: {rng} is outside {lo}-{hi}")
        values.update(v % 7 if label == "day of week" else v for v in range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class CronExpr:
    text: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    dom_star: bool
    dow_star: bool

    @classmethod
    def parse(cls, text: str) -> CronExpr:
        raw = text.strip()
        expanded = MACROS.get(raw.lower(), raw)
        fields = expanded.split()
        if len(fields) != 5:
            raise CronError(f"expected 5 fields (minute hour day month weekday), got {len(fields)}")
        mi, ho, dom, mon, dow = fields
        return cls(
            text=raw,
            minutes=_parse_field(mi, 0, 59, {}, "minute"),
            hours=_parse_field(ho, 0, 23, {}, "hour"),
            days=_parse_field(dom, 1, 31, {}, "day of month"),
            months=_parse_field(mon, 1, 12, MONTHS, "month"),
            weekdays=_parse_field(dow, 0, 7, DAYS, "day of week"),
            dom_star=dom.startswith("*"),
            dow_star=dow.startswith("*"),
        )

    def day_matches(self, dt: datetime) -> bool:
        dom_ok = dt.day in self.days
        dow_ok = (dt.isoweekday() % 7) in self.weekdays
        if self.dom_star or self.dow_star:
            return dom_ok and dow_ok
        return dom_ok or dow_ok  # classic cron: both restricted means either

    def matches(self, dt: datetime) -> bool:
        return (
            dt.minute in self.minutes
            and dt.hour in self.hours
            and dt.month in self.months
            and self.day_matches(dt)
        )

    def next_runs(self, after: datetime, count: int = 5) -> list[datetime]:
        out: list[datetime] = []
        t = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = after + timedelta(days=366 * 5)
        while len(out) < count and t <= limit:
            if t.month not in self.months or not self.day_matches(t):
                t = (t + timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if t.hour not in self.hours:
                t = (t + timedelta(hours=1)).replace(minute=0)
                continue
            if t.minute not in self.minutes:
                t += timedelta(minutes=1)
                continue
            out.append(t)
            t += timedelta(minutes=1)
        return out

    @property
    def both_day_fields_restricted(self) -> bool:
        return not self.dom_star and not self.dow_star


DAY_PLURALS = "Sundays Mondays Tuesdays Wednesdays Thursdays Fridays Saturdays".split()
MONTH_NAMES = (
    "January February March April May June July August September October November December"
).split()


def _full(values: frozenset[int], lo: int, hi: int) -> bool:
    return values == frozenset(range(lo, hi + 1))


def _even_step(values: frozenset[int], lo: int, span: int) -> int | None:
    """N when the values are exactly lo, lo+N, ... and N divides the span (e.g. */15 minutes)."""
    vals = sorted(values)
    if len(vals) < 2 or vals[0] != lo:
        return None
    step = vals[1] - vals[0]
    if span % step or vals != list(range(lo, lo + span, step)):
        return None
    return step


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def describe(text: str) -> str:
    """A plain-English reading of a cron expression; the expression itself when it's unusual."""
    raw = text.strip()
    try:
        e = CronExpr.parse(raw)
    except CronError:
        return raw
    all_dom = _full(e.days, 1, 31)
    all_dow = _full(e.weekdays, 0, 6)
    all_months = _full(e.months, 1, 12)
    mins, hours = sorted(e.minutes), sorted(e.hours)
    if all_dom and all_dow and all_months:
        if _full(e.hours, 0, 23):
            if _full(e.minutes, 0, 59):
                return "Every minute"
            step = _even_step(e.minutes, 0, 60)
            if step:
                return f"Every {step} minutes"
            if len(mins) == 1:
                return "Every hour" if mins[0] == 0 else f"Every hour at :{mins[0]:02d}"
            return raw
        step = _even_step(e.hours, 0, 24)
        if step and len(mins) == 1:
            return f"Every {step} hours" + (f" at :{mins[0]:02d}" if mins[0] else "")

    if all_dom and all_dow:
        days = "Every day"
    elif all_dom:
        wd = set(e.weekdays)
        if wd == {1, 2, 3, 4, 5}:
            days = "Weekdays"
        elif wd == {0, 6}:
            days = "Weekends"
        else:
            days = _and([DAY_PLURALS[d] for d in sorted(wd, key=lambda d: (d == 0, d))])
    elif all_dow:
        dom = sorted(e.days)
        if len(dom) > 4:
            return raw
        days = f"On day{'s' if len(dom) > 1 else ''} {_and([str(d) for d in dom])} of the month"
    else:
        return raw

    if len(mins) == 1 and len(hours) > 2 and hours == list(range(hours[0], hours[-1] + 1)):
        when = f", every hour from {hours[0]:02d}:{mins[0]:02d} to {hours[-1]:02d}:{mins[0]:02d}"
    elif len(mins) * len(hours) <= 4:
        when = " at " + _and([f"{h:02d}:{m:02d}" for h in hours for m in mins])
    else:
        return raw
    out = days + when
    if not all_months:
        if len(e.months) > 4:
            return raw
        out += f" ({_and([MONTH_NAMES[m - 1] for m in sorted(e.months)])} only)"
    return out
