"""Small helpers that Python code converted from C# or VB.NET imports where Python has no
direct equivalent (.NET number formats, TryParse, AddMonths, LINQ GroupBy, half-up rounding,
VB IsNumeric / Val)."""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable, Iterable
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

__all__ = [
    "add_months",
    "cs_format",
    "group_by",
    "is_numeric",
    "parse_datetime",
    "round_half_up",
    "try_datetime",
    "try_decimal",
    "try_float",
    "try_int",
    "vb_val",
]


def cs_format(value: Any, fmt: str) -> str:
    """A number formatted with a .NET custom format such as '0.####' or '#,##0.00'."""
    if value is None:
        return ""
    m = re.fullmatch(r"([#,0]*)(?:\.([0#]+))?", fmt)
    if not m:
        return str(value)
    whole, frac = m.group(1) or "0", m.group(2) or ""
    need, most = frac.count("0"), len(frac)
    d = Decimal(str(value)).quantize(Decimal(1).scaleb(-most), rounding=ROUND_HALF_UP)
    text = f"{d:{',' if ',' in whole else ''}.{most}f}"
    if most > need:
        head, _, tail = text.partition(".")
        tail = tail.rstrip("0")
        tail = tail + "0" * max(0, need - len(tail))
        text = head + ("." + tail if tail else "")
    pad = whole.replace(",", "").count("0")
    if pad > 1:
        sign = "-" if text.startswith("-") else ""
        body = text.lstrip("-")
        head, dot, tail = body.partition(".")
        text = sign + head.zfill(pad) + dot + tail
    return text


def _try(fn: Callable[[str], Any], s: Any, default: Any) -> tuple[bool, Any]:
    try:
        return True, fn(str(s).strip())
    except (ValueError, TypeError, ArithmeticError, InvalidOperation):
        return False, default


def try_int(s: Any) -> tuple[bool, int]:
    return _try(int, s, 0)


def try_float(s: Any) -> tuple[bool, float]:
    return _try(float, s, 0.0)


def try_decimal(s: Any) -> tuple[bool, Decimal]:
    return _try(Decimal, s, Decimal(0))


def parse_datetime(s: Any) -> datetime:
    if isinstance(s, datetime):
        return s
    text = str(s).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        raise


def try_datetime(s: Any) -> tuple[bool, datetime]:
    return _try(parse_datetime, s, datetime.min)


def add_months(d: datetime, months: int) -> datetime:
    m = d.month - 1 + months
    year, month = d.year + m // 12, m % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return d.replace(year=year, month=month, day=day)


def round_half_up(value: Any, digits: int = 0) -> Any:
    d = Decimal(str(value)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return type(value)(d) if isinstance(value, float | int) and digits else d


class Grouping(list):
    """One group of `group_by`: a list of items with a `key`."""

    def __init__(self, key: Any, items: Iterable[Any] = ()):
        super().__init__(items)
        self.key = key


def group_by(items: Iterable[Any], key: Callable[[Any], Any]) -> list[Grouping]:
    """LINQ GroupBy: groups in first-seen order."""
    groups: dict[Any, Grouping] = {}
    for item in items:
        k = key(item)
        if k not in groups:
            groups[k] = Grouping(k)
        groups[k].append(item)
    return list(groups.values())


def is_numeric(v: Any) -> bool:
    """VB IsNumeric: a number, or text that reads as one."""
    if isinstance(v, bool):
        return True
    if isinstance(v, int | float | Decimal):
        return True
    if v is None:
        return False
    try:
        return Decimal(str(v).strip().replace(",", "")).is_finite()
    except (InvalidOperation, ValueError):
        return False


def vb_val(v: Any) -> float:
    """VB Val: the number at the start of the text (0 when there is none)."""
    m = re.match(r"\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)", str(v or ""))
    return float(m.group(1)) if m else 0.0
