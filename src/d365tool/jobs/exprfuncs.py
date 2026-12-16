"""Python implementations of the job expression functions SQLite lacks (REGEX_MATCH,
PROPER, FORMAT_DATE, TZ_CONVERT, ...). `d365tool.jobs.sqlfuncs` registers them on every
job connection; `d365tool.jobs.expressions` emits calls to them.

Bad input gives NULL (or 0 for the IS... tests) instead of an error, so one odd value
doesn't stop a step; settings that are always wrong (an invalid regex or time zone written
as a literal) are rejected when the expression is compiled.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import re
import unicodedata
import uuid
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_NUMBER = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


def number_or_none(v: Any) -> float | int | None:
    """A number for numbers and numeric text; None otherwise."""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int | float):
        return v
    if isinstance(v, str):
        t = v.strip()
        if _NUMBER.match(t):
            f = float(t)
            return int(f) if f.is_integer() and "." not in t and "e" not in t.lower() else f
    return None


# Regular expressions


@lru_cache(maxsize=256)
def compile_regex(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern)


def _rx(pattern: Any) -> re.Pattern[str] | None:
    try:
        return compile_regex(str(pattern))
    except re.error:
        return None


def regex_match(s: Any, pattern: Any) -> int | None:
    rx = _rx(pattern)
    return None if rx is None else int(rx.search(str(s)) is not None)


_DOTNET_GROUP = re.compile(r"\$(\d+|\{\w+\})")


def _replacement(repl: str) -> str:
    """`$1` / `${name}` (.NET style) as Python's `\\g<1>`; `\\1` keeps working."""
    return _DOTNET_GROUP.sub(lambda m: "\\g<" + m.group(1).strip("{}") + ">", repl)


def regex_replace(s: Any, pattern: Any, repl: Any) -> str | None:
    rx = _rx(pattern)
    if rx is None:
        return None
    try:
        return rx.sub(_replacement(str(repl)), str(s))
    except (re.error, IndexError):
        return None


def regex_extract(s: Any, pattern: Any, group: Any = None) -> str | None:
    """The first match: the given group, else group 1 when the pattern has one, else all."""
    rx = _rx(pattern)
    if rx is None:
        return None
    m = rx.search(str(s))
    if m is None:
        return None
    try:
        g = int(group) if group is not None else (1 if rx.groups else 0)
        return m.group(g)
    except (IndexError, ValueError):
        return None


# Text


def proper(s: Any) -> str:
    """Capitalise each word: 'ANNE-MARIE o'neil' -> 'Anne-Marie O'Neil'; an apostrophe after
    two or more letters keeps the next letter small ("don't")."""
    out = re.sub(r"(?<!\w)([^\W\d_])", lambda m: m.group(1).upper(), str(s).lower())
    return re.sub(r"([^\W\d_]{2,})'([^\W\d_])", lambda m: f"{m.group(1)}'{m.group(2).lower()}", out)


def pad_left(s: Any, length: Any, char: Any = " ") -> str:
    c = (str(char) or " ")[0]
    return str(s).rjust(int(length), c)


def pad_right(s: Any, length: Any, char: Any = " ") -> str:
    c = (str(char) or " ")[0]
    return str(s).ljust(int(length), c)


def format_number(v: Any, decimals: Any, separator: Any = ",") -> str | None:
    n = number_or_none(v)
    if n is None:
        return None
    d = max(int(decimals), 0)
    text = f"{n:,.{d}f}"
    sep = "," if separator is None else str(separator)
    if sep == ".":
        return text.replace(",", "\0").replace(".", ",").replace("\0", ".")
    return text.replace(",", sep)


_ACCENT_MAP = str.maketrans(
    {
        "ß": "ss",
        "æ": "ae",
        "Æ": "AE",
        "ø": "o",
        "Ø": "O",
        "œ": "oe",
        "Œ": "OE",
        "ł": "l",
        "Ł": "L",
        "đ": "d",
        "Đ": "D",
        "þ": "th",
        "Þ": "Th",
        "ı": "i",
    }
)


def remove_accents(s: Any) -> str:
    text = unicodedata.normalize("NFKD", str(s).translate(_ACCENT_MAP))
    return unicodedata.normalize("NFC", "".join(c for c in text if not unicodedata.combining(c)))


def to_half_width(s: Any) -> str:
    out = []
    for ch in str(s):
        o = ord(ch)
        if 0xFF01 <= o <= 0xFF5E:
            out.append(chr(o - 0xFEE0))
        elif o == 0x3000:
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


def to_full_width(s: Any) -> str:
    out = []
    for ch in str(s):
        o = ord(ch)
        if 0x21 <= o <= 0x7E:
            out.append(chr(o + 0xFEE0))
        elif ch == " ":
            out.append("　")
        else:
            out.append(ch)
    return "".join(out)


def to_katakana(s: Any) -> str:
    return "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in str(s))


def to_hiragana(s: Any) -> str:
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in str(s))


def byte_reverse(s: Any) -> str:
    """Swap the two bytes of every UTF-16 code unit (SSIS Character Map byte reversal)."""
    data = str(s).encode("utf-16-le", "surrogatepass")
    swapped = bytes(b for i in range(0, len(data), 2) for b in (data[i + 1], data[i]))
    return swapped.decode("utf-16-le", "surrogatepass")


# Hashes and identifiers

HASH_ALGORITHMS = ("md5", "sha1", "sha256", "sha512")


def _bytes(v: Any) -> bytes:
    if isinstance(v, bytes):
        return v
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).encode("utf-8")


def hash_text(v: Any, algorithm: Any = "sha256") -> str | None:
    algo = str(algorithm).lower().replace("-", "")
    if algo not in HASH_ALGORITHMS:
        return None
    return hashlib.new(algo, _bytes(v)).hexdigest()


def new_guid() -> str:
    return str(uuid.uuid4())


UUID_NAMESPACES = {
    "dns": uuid.NAMESPACE_DNS,
    "url": uuid.NAMESPACE_URL,
    "oid": uuid.NAMESPACE_OID,
    "x500": uuid.NAMESPACE_X500,
}


def uuid_namespace(ns: Any) -> uuid.UUID | None:
    key = str(ns).strip().lower()
    if key in UUID_NAMESPACES:
        return UUID_NAMESPACES[key]
    try:
        return uuid.UUID(key)
    except ValueError:
        return None


def uuid5(ns: Any, text: Any) -> str | None:
    space = uuid_namespace(ns)
    return None if space is None else str(uuid.uuid5(space, str(text)))


# JSON

_PATH_PART = re.compile(r'\.(?:"((?:[^"\\]|\\.)*)"|([^.\[\]]+))|\[(\d+|-?\d+)\]|\[\'([^\']*)\'\]')


@lru_cache(maxsize=512)
def json_path(path: str) -> tuple[str | int, ...] | None:
    """Steps of a JSON path: `$.a.b[0]`, `a.b[0]`, `$."a key"`, `$['a key']`; None if bad."""
    p = path.strip()
    if p.startswith("$"):
        p = p[1:]
    elif p and not p.startswith(("[", ".")):
        p = "." + p
    steps: list[str | int] = []
    i = 0
    while i < len(p):
        m = _PATH_PART.match(p, i)
        if not m:
            return None
        if m.group(3) is not None:
            steps.append(int(m.group(3)))
        elif m.group(4) is not None:
            steps.append(m.group(4))
        else:
            steps.append(m.group(1) if m.group(1) is not None else m.group(2))
        i = m.end()
    return tuple(steps)


@lru_cache(maxsize=256)
def _parse_json(text: str) -> Any:
    return json.loads(text)


_MISSING = object()


def json_lookup(doc: Any, steps: tuple[str | int, ...]) -> Any:
    cur = doc
    for st in steps:
        if isinstance(st, int):
            if not isinstance(cur, list) or not -len(cur) <= st < len(cur):
                return _MISSING
            cur = cur[st]
        else:
            if not isinstance(cur, dict) or st not in cur:
                return _MISSING
            cur = cur[st]
    return cur


def sql_value(v: Any) -> Any:
    """A JSON value as a SQLite value: objects and arrays as JSON text, booleans as 1 / 0."""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, dict | list):
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    return v


def json_value(text: Any, path: Any) -> Any:
    steps = json_path(str(path))
    if steps is None:
        return None
    try:
        doc = _parse_json(text.decode() if isinstance(text, bytes) else str(text))
    except (ValueError, UnicodeDecodeError):
        return None
    got = json_lookup(doc, steps)
    return None if got is _MISSING else sql_value(got)


# Tests


def isnumeric(v: Any) -> int:
    return int(v is not None and number_or_none(v) is not None)


def isdate(v: Any) -> int:
    return int(v is not None and parse_datetime(v) is not None)


def _ordered(args: tuple[Any, ...]) -> list[Any]:
    vals = [a for a in args if a is not None]
    nums = [number_or_none(a) for a in vals]
    if vals and all(n is not None for n in nums):
        return list(zip(nums, vals, strict=True))
    return [(str(a), a) for a in vals]


def greatest(*args: Any) -> Any:
    """The largest value, ignoring NULLs; numbers (and numeric text) compare as numbers."""
    pairs = _ordered(args)
    return max(pairs, key=lambda p: p[0])[1] if pairs else None


def least(*args: Any) -> Any:
    pairs = _ordered(args)
    return min(pairs, key=lambda p: p[0])[1] if pairs else None


# Dates

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")


def parse_datetime(v: Any) -> datetime | None:
    """ISO dates and date/times (`2024-05-01`, `2024-05-01 10:00:00`, `...T10:00:00Z`)."""
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    if not isinstance(v, str):
        return None
    t = v.strip()
    if not (_DATE_ONLY.match(t) or _DATETIME.match(t)):
        return None
    try:
        return datetime.fromisoformat(t.replace("z", "Z"))
    except ValueError:
        return None


def is_date_only(v: Any) -> bool:
    return isinstance(v, str) and bool(_DATE_ONLY.match(v.strip()))


def sqlite_datetime(dt: datetime) -> str:
    """`YYYY-MM-DD HH:MM:SS` (SQLite's own format), fractions kept when present."""
    text = dt.replace(tzinfo=None).isoformat(sep=" ")
    return text


_FORMAT_TOKENS = re.compile(
    r"yyyy|yy|MMMM|MMM|MM|M|dddd|ddd|dd|d|HH|H|hh|h|mm|m|ss|s|fff|ff|f|tt|zzz|'[^']*'|\\."
)


def format_date(v: Any, fmt: Any) -> str | None:
    """A date formatted with .NET-style tokens: yyyy, yy, MMMM, MMM, MM, M, dddd, ddd, dd,
    d, HH, H, hh, h, mm, m, ss, s, fff, tt, zzz; text in single quotes is copied."""
    dt = parse_datetime(v)
    if dt is None:
        return None

    def tok(m: re.Match[str]) -> str:
        t = m.group(0)
        if t.startswith("'"):
            return t[1:-1]
        if t.startswith("\\"):
            return t[1:]
        h12 = dt.hour % 12 or 12
        table: dict[str, str] = {
            "yyyy": f"{dt.year:04d}",
            "yy": f"{dt.year % 100:02d}",
            "MMMM": calendar.month_name[dt.month],
            "MMM": calendar.month_abbr[dt.month],
            "MM": f"{dt.month:02d}",
            "M": str(dt.month),
            "dddd": calendar.day_name[dt.weekday()],
            "ddd": calendar.day_abbr[dt.weekday()],
            "dd": f"{dt.day:02d}",
            "d": str(dt.day),
            "HH": f"{dt.hour:02d}",
            "H": str(dt.hour),
            "hh": f"{h12:02d}",
            "h": str(h12),
            "mm": f"{dt.minute:02d}",
            "m": str(dt.minute),
            "ss": f"{dt.second:02d}",
            "s": str(dt.second),
            "fff": f"{dt.microsecond // 1000:03d}",
            "ff": f"{dt.microsecond // 10000:02d}",
            "f": str(dt.microsecond // 100000),
            "tt": "AM" if dt.hour < 12 else "PM",
            "zzz": _offset_text(dt),
        }
        return table[t]

    return _FORMAT_TOKENS.sub(tok, str(fmt))


def _offset_text(dt: datetime) -> str:
    off = dt.utcoffset()
    if off is None:
        return ""
    mins = int(off.total_seconds() // 60)
    sign = "+" if mins >= 0 else "-"
    return f"{sign}{abs(mins) // 60:02d}:{abs(mins) % 60:02d}"


_OFFSET = re.compile(r"^(?:utc|gmt)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)


@lru_cache(maxsize=64)
def time_zone(name: str) -> tzinfo | None:
    """`UTC`, a fixed offset (`+01:00`), `local`, or an IANA name (`Europe/London`)."""
    key = name.strip()
    if key.lower() in ("utc", "gmt", "z"):
        return UTC
    if key.lower() == "local":
        return datetime.now().astimezone().tzinfo
    m = _OFFSET.match(key)
    if m:
        mins = int(m.group(2)) * 60 + int(m.group(3) or 0)
        return timezone(timedelta(minutes=-mins if m.group(1) == "-" else mins))
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def tz_convert(v: Any, from_tz: Any, to_tz: Any) -> str | None:
    """A date/time moved from one time zone to another; a value with its own offset
    ignores `from_tz`. Gives `YYYY-MM-DD HH:MM:SS`."""
    dt = parse_datetime(v)
    src, dst = time_zone(str(from_tz)), time_zone(str(to_tz))
    if dt is None or src is None or dst is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=src)
    return sqlite_datetime(dt.astimezone(dst))


def iso_week(v: Any) -> int | None:
    dt = parse_datetime(v)
    return None if dt is None else dt.isocalendar().week


def quarter(v: Any) -> int | None:
    dt = parse_datetime(v)
    return None if dt is None else (dt.month - 1) // 3 + 1


def eomonth(v: Any, months: Any = 0) -> str | None:
    dt = parse_datetime(v)
    if dt is None:
        return None
    idx = dt.year * 12 + dt.month - 1 + int(months or 0)
    y, m = divmod(idx, 12)
    m += 1
    if not 1 <= y <= 9999:
        return None
    return date(y, m, calendar.monthrange(y, m)[1]).isoformat()
