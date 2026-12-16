"""T-SQL semantics on SQLite: AST conversion to SQLite SQL plus the helper functions it calls.

sqlglot's own tsql → sqlite transpilation loses time parts in date arithmetic and has no
equivalent for several T-SQL functions, so those calls are rewritten to `t_*` functions that
`register_functions` installs on a connection.
"""

from __future__ import annotations

import calendar
import json
import math
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlglot import exp
from sqlglot.errors import ErrorLevel

_UNITS = {
    "year": "year",
    "yy": "year",
    "yyyy": "year",
    "quarter": "quarter",
    "qq": "quarter",
    "q": "quarter",
    "month": "month",
    "mm": "month",
    "m": "month",
    "dayofyear": "dayofyear",
    "dy": "dayofyear",
    "y": "dayofyear",
    "day": "day",
    "dd": "day",
    "d": "day",
    "week": "week",
    "wk": "week",
    "ww": "week",
    "weekday": "weekday",
    "dw": "weekday",
    "dayofweek": "weekday",
    "hour": "hour",
    "hh": "hour",
    "minute": "minute",
    "mi": "minute",
    "n": "minute",
    "second": "second",
    "ss": "second",
    "s": "second",
    "millisecond": "millisecond",
    "ms": "millisecond",
}
_DATE_TYPES = {exp.DataType.Type.DATE}
_DATETIME_TYPES = {
    exp.DataType.Type.DATETIME,
    exp.DataType.Type.DATETIME2,
    exp.DataType.Type.SMALLDATETIME,
    exp.DataType.Type.TIMESTAMP,
}
_NOW_NAMES = {"GETDATE", "GETUTCDATE", "SYSDATETIME", "SYSUTCDATETIME", "CURRENT_TIMESTAMP"}


def _call(name: str, *args: exp.Expression | None) -> exp.Anonymous:
    return exp.Anonymous(this=name, expressions=[a for a in args if a is not None])


def _unit(node: exp.Expression | None) -> exp.Literal:
    text = (node.name if node is not None else "day").lower()
    return exp.Literal.string(_UNITS.get(text, text))


def _strip(node: exp.Expression | None) -> exp.Expression | None:
    """Drop the implicit casts sqlglot wraps around date arguments."""
    while isinstance(node, exp.TimeStrToTime | exp.TsOrDsToDate):
        node = node.this
    return node


def _convert(node: exp.Expression) -> exp.Expression:
    match node:
        case exp.DateAdd():
            return _call("t_dateadd", _unit(node.args.get("unit")), node.expression, node.this)
        case exp.DateDiff():
            return _call(
                "t_datediff",
                _unit(node.args.get("unit")),
                _strip(node.expression),
                _strip(node.this),
            )
        case exp.Extract():
            return _call("t_datepart", _unit(node.this), _strip(node.expression))
        case exp.Year() | exp.Month() | exp.Day():
            return _call("t_datepart", exp.Literal.string(node.key), _strip(node.this))
        case exp.CurrentTimestamp() | exp.CurrentDatetime():
            return _call("t_now")
        case exp.Anonymous() if str(node.this).upper() in _NOW_NAMES:
            return _call("t_now")
        case exp.StrPosition():
            return _call("t_charindex", node.args["substr"], node.this, node.args.get("position"))
        case exp.Left():
            return _call("t_left", node.this, node.expression)
        case exp.Right():
            return _call("t_right", node.this, node.expression)
        case exp.Length():
            return _call("t_len", node.this)
        case exp.Floor():
            return _call("t_floor", node.this)
        case exp.Ceil():
            return _call("t_ceiling", node.this)
        case exp.Add():
            return _call("t_add", node.this, node.expression)
        case exp.Concat():
            return _call("t_concat", *node.expressions)
        case exp.Substring():
            return _call("substr", node.this, node.args.get("start"), node.args.get("length"))
        case exp.Cast() if node.to.this in _DATE_TYPES:
            return _call("t_date", _strip(node.this))
        case exp.Cast() if node.to.this in _DATETIME_TYPES:
            return _call("t_datetime", _strip(node.this))
    return node


def to_sqlite(tree: exp.Expression) -> str:
    """SQLite SQL for a (qualified) T-SQL AST, with T-SQL functions mapped to `t_*`."""
    tree = tree.copy()
    for node in reversed(list(tree.walk())):
        new = _convert(node)
        if new is not node:
            if node is tree:
                tree = new
            else:
                node.replace(new)
    return tree.sql("sqlite", identify=True, unsupported_level=ErrorLevel.IGNORE)


def _parse_dt(value: Any) -> tuple[datetime, bool, bool] | None:
    """(naive UTC datetime, had a zone, date only) for a date/time value."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        return datetime(value.year, value.month, value.day), False, True
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace(" ", "T", 1) if len(text) > 10 else text)
        except ValueError:
            return None
        if len(text) == 10:
            return dt, False, True
    zoned = dt.tzinfo is not None
    if zoned:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt, zoned, False


def _format_dt(dt: datetime, zoned: bool) -> str:
    text = dt.strftime("%Y-%m-%dT%H:%M:%S")
    if dt.microsecond:
        text += f".{dt.microsecond // 1000:03d}"
    return text + ("Z" if zoned else "")


def _add_months(dt: datetime, months: int) -> datetime:
    total = dt.year * 12 + dt.month - 1 + months
    year, month = divmod(total, 12)
    day = min(dt.day, calendar.monthrange(year, month + 1)[1])
    return dt.replace(year=year, month=month + 1, day=day)


def t_dateadd(unit: str, number: Any, value: Any) -> str | None:
    parsed = _parse_dt(value)
    if parsed is None or number is None:
        return None
    dt, zoned, date_only = parsed
    n = int(float(number))
    unit = _UNITS.get(str(unit).lower(), str(unit).lower())
    match unit:
        case "year":
            dt = _add_months(dt, 12 * n)
        case "quarter":
            dt = _add_months(dt, 3 * n)
        case "month":
            dt = _add_months(dt, n)
        case "week":
            dt += timedelta(weeks=n)
        case "day" | "dayofyear" | "weekday":
            dt += timedelta(days=n)
        case "hour":
            dt += timedelta(hours=n)
            date_only = False
        case "minute":
            dt += timedelta(minutes=n)
            date_only = False
        case "second":
            dt += timedelta(seconds=n)
            date_only = False
        case "millisecond":
            dt += timedelta(milliseconds=n)
            date_only = False
        case _:
            raise ValueError(f"DATEADD: unknown date part '{unit}'")
    return dt.date().isoformat() if date_only else _format_dt(dt, zoned)


def _week_start(d: date) -> date:
    return d - timedelta(days=(d.weekday() + 1) % 7)  # weeks start on Sunday


def _crossed(s: datetime, e: datetime, seconds: int, **truncate: int) -> int:
    """Number of unit boundaries between two times (T-SQL DATEDIFF semantics)."""
    return int((e.replace(**truncate) - s.replace(**truncate)).total_seconds() // seconds)


def t_datediff(unit: str, start: Any, end: Any) -> int | None:
    a, b = _parse_dt(start), _parse_dt(end)
    if a is None or b is None:
        return None
    s, e = a[0], b[0]
    unit = _UNITS.get(str(unit).lower(), str(unit).lower())
    match unit:
        case "year":
            return e.year - s.year
        case "quarter":
            return (e.year - s.year) * 4 + (e.month - 1) // 3 - (s.month - 1) // 3
        case "month":
            return (e.year - s.year) * 12 + e.month - s.month
        case "week":
            return (_week_start(e.date()) - _week_start(s.date())).days // 7
        case "day" | "dayofyear" | "weekday":
            return (e.date() - s.date()).days
        case "hour":
            return _crossed(s, e, 3600, minute=0, second=0, microsecond=0)
        case "minute":
            return _crossed(s, e, 60, second=0, microsecond=0)
        case "second":
            return _crossed(s, e, 1, microsecond=0)
        case "millisecond":
            return int((e - s).total_seconds() * 1000)
    raise ValueError(f"DATEDIFF: unknown date part '{unit}'")


def t_datepart(unit: str, value: Any) -> int | None:
    parsed = _parse_dt(value)
    if parsed is None:
        return None
    dt = parsed[0]
    unit = _UNITS.get(str(unit).lower(), str(unit).lower())
    match unit:
        case "year":
            return dt.year
        case "quarter":
            return (dt.month - 1) // 3 + 1
        case "month":
            return dt.month
        case "dayofyear":
            return dt.timetuple().tm_yday
        case "day":
            return dt.day
        case "week":
            jan1 = date(dt.year, 1, 1)
            return (_week_start(dt.date()) - _week_start(jan1)).days // 7 + 1
        case "weekday":
            return (dt.weekday() + 1) % 7 + 1  # Sunday = 1
        case "hour":
            return dt.hour
        case "minute":
            return dt.minute
        case "second":
            return dt.second
        case "millisecond":
            return dt.microsecond // 1000
    raise ValueError(f"DATEPART: unknown date part '{unit}'")


def t_now() -> str:
    return _format_dt(datetime.now(UTC).replace(tzinfo=None, microsecond=0), True)


def t_date(value: Any) -> str | None:
    parsed = _parse_dt(value)
    return parsed[0].date().isoformat() if parsed else None


def t_datetime(value: Any) -> str | None:
    parsed = _parse_dt(value)
    return _format_dt(parsed[0], parsed[1]) if parsed else None


def t_charindex(sub: Any, text: Any, start: Any = None) -> int | None:
    if sub is None or text is None:
        return None
    begin = max(int(start) - 1, 0) if start is not None else 0
    return str(text).lower().find(str(sub).lower(), begin) + 1


def t_left(text: Any, n: Any) -> str | None:
    if text is None or n is None:
        return None
    return str(text)[: max(int(n), 0)]


def t_right(text: Any, n: Any) -> str | None:
    if text is None or n is None:
        return None
    n = max(int(n), 0)
    return str(text)[-n:] if n else ""


def t_len(text: Any) -> int | None:
    return None if text is None else len(str(text).rstrip(" "))


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int | float):
        return value
    try:
        text = str(value).strip()
        return int(text) if re.fullmatch(r"[+-]?\d+", text) else float(text)
    except ValueError:
        return None


def t_floor(value: Any) -> int | float | None:
    n = None if value is None else _number(value)
    return None if n is None else math.floor(n)


def t_ceiling(value: Any) -> int | float | None:
    n = None if value is None else _number(value)
    return None if n is None else math.ceil(n)


def t_add(a: Any, b: Any) -> Any:
    """T-SQL `+`: string concatenation when either side is text, otherwise addition."""
    if a is None or b is None:
        return None
    if isinstance(a, str) and isinstance(b, str):
        return a + b
    if isinstance(a, str) or isinstance(b, str):
        na, nb = _number(a), _number(b)
        if na is not None and nb is not None:
            return na + nb
        return f"{a}{b}"
    return a + b


def t_concat(*args: Any) -> str:
    return "".join("" if a is None else str(a) for a in args)


FUNCTIONS: dict[str, tuple[Callable[..., Any], int, bool]] = {
    "t_dateadd": (t_dateadd, 3, True),
    "t_datediff": (t_datediff, 3, True),
    "t_datepart": (t_datepart, 2, True),
    "t_now": (t_now, 0, False),
    "t_date": (t_date, 1, True),
    "t_datetime": (t_datetime, 1, True),
    "t_charindex": (t_charindex, -1, True),
    "t_left": (t_left, 2, True),
    "t_right": (t_right, 2, True),
    "t_len": (t_len, 1, True),
    "t_floor": (t_floor, 1, True),
    "t_ceiling": (t_ceiling, 1, True),
    "t_add": (t_add, 2, True),
    "t_concat": (t_concat, -1, True),
}


def register_functions(con: sqlite3.Connection) -> None:
    for name, (fn, nargs, deterministic) in FUNCTIONS.items():
        con.create_function(name, nargs, fn, deterministic=deterministic)


def sqlite_value(value: Any) -> Any:
    """A Web API JSON value as something SQLite stores."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict | list):
        return json.dumps(value)
    return value


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def create_table(con: sqlite3.Connection, table: str, columns: list[str]) -> None:
    """A table with no column affinity (values keep their type) and case-insensitive text."""
    cols = ", ".join(f"{quote_ident(c)} COLLATE NOCASE" for c in columns)
    con.execute(f"CREATE TABLE {quote_ident(table)} ({cols})")


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    register_functions(con)
    return con
