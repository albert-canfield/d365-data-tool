"""SQLite helper functions behind the data transforms: null-safe comparison (compare),
row fingerprints, validation rules, splitting text into rows, JSON building and XML
reading. `d365tool.jobs.sqlfuncs` registers them.

Fingerprint canonical form (`fingerprint(algorithm, flags, v1, v2, ...)`), stable across
runs, machines and versions:

- each value becomes text: NULL is `\\N`; a number (or, with `normalize_numbers`, numeric
  text) is written without a type: integral values as digits (`5`, `5.0` and `'5.00'` all
  give `5`), others in Python's shortest round-trip form (`0.1`); binary values as `\\x` +
  hex; other text as is, after the options: `trim` strips leading and trailing spaces,
  `ignore_case` folds case, `empty_as_null` makes empty text `\\N`;
- `\\` is written `\\\\` and `|` as `\\|`, so values can't run into each other;
- the values are joined with `|` in the order the columns are listed, encoded as UTF-8 and
  hashed; the result is the lower-case hex digest.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from datetime import UTC
from functools import cmp_to_key, lru_cache
from typing import Any

from d365tool.jobs.exprfuncs import number_or_none, parse_datetime

# Flags shared by fingerprint and same.
TRIM, IGNORE_CASE, NUMBERS, EMPTY_NULL, WHITESPACE = 1, 2, 4, 8, 16


def _number_text(n: float | int) -> str:
    if isinstance(n, float):
        if n.is_integer() and abs(n) < 2**63:
            return str(int(n))
        return repr(n)
    return str(n)


def canonical(v: Any, flags: int) -> str:
    """One value's text in a fingerprint (see the module docstring)."""
    if v is None:
        return "\\N"
    if isinstance(v, bytes):
        return "\\x" + v.hex()
    if isinstance(v, int | float) and not isinstance(v, bool):
        return _number_text(v)
    s = str(v)
    if flags & TRIM:
        s = s.strip()
    if flags & EMPTY_NULL and s == "":
        return "\\N"
    if flags & NUMBERS:
        n = number_or_none(s)
        if n is not None:
            return _number_text(n)
    if flags & IGNORE_CASE:
        s = s.casefold()
    return s.replace("\\", "\\\\").replace("|", "\\|")


def fingerprint(algorithm: Any, flags: Any, *values: Any) -> str:
    f = int(flags or 0)
    text = "|".join(canonical(v, f) for v in values)
    return hashlib.new(str(algorithm), text.encode("utf-8")).hexdigest()


_SPACES = re.compile(r"\s+")


def _cmp_norm(v: Any, flags: int) -> Any:
    if not isinstance(v, str):
        return v
    if flags & WHITESPACE:
        v = _SPACES.sub(" ", v.strip())
    if flags & EMPTY_NULL and v == "":
        return None
    if flags & IGNORE_CASE:
        v = v.casefold()
    return v


def same(a: Any, b: Any, flags: Any = 0) -> int:
    """1 when two values are equal: NULL equals NULL; numbers and numeric text compare as
    numbers ('5' = 5.0); ISO date/times compare as instants (a time without an offset is
    taken as UTC when the other has one); text by the flags."""
    f = int(flags or 0)
    a, b = _cmp_norm(a, f), _cmp_norm(b, f)
    if a is None or b is None:
        return int(a is None and b is None)
    if type(a) is type(b) and a == b:
        return 1
    na, nb = number_or_none(a), number_or_none(b)
    if na is not None and nb is not None:
        return int(na == nb)
    if isinstance(a, str) and isinstance(b, str):
        da, db = parse_datetime(a), parse_datetime(b)
        if da is not None and db is not None:
            if (da.tzinfo is None) != (db.tzinfo is None):
                da = da if da.tzinfo else da.replace(tzinfo=UTC)
                db = db if db.tzinfo else db.replace(tzinfo=UTC)
            return int(da == db)
        return 0
    return int(str(a) == str(b))


def key_text(v: Any, flags: Any = 0) -> str | None:
    """A join key as text: numbers and numeric text alike ('5' = 5 = 5.0), text by the
    flags; empty keys are NULL, so they never match."""
    if v is None:
        return None
    if isinstance(v, bytes):
        return "\\x" + v.hex()
    if isinstance(v, int | float):
        return _number_text(v)
    f = int(flags or 0)
    s = str(v)
    if f & WHITESPACE:
        s = _SPACES.sub(" ", s.strip())
    if s == "":
        return None
    n = number_or_none(s)
    if n is not None:
        return _number_text(n)
    return s.casefold() if f & IGNORE_CASE else s


# Validation rules

_EMAIL = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$"
)


def is_email(v: Any) -> int:
    s = str(v).strip()
    return int(len(s) <= 254 and len(s.split("@")[0]) <= 64 and bool(_EMAIL.match(s)))


_PHONE_STRIP = re.compile(r"[\s\-./]")


def is_phone(v: Any) -> int:
    """E.164 (`+447700900123`, spaces / dashes / brackets allowed), `00` international
    numbers, and UK national numbers (`07700 900123`, `020 7946 0000`)."""
    s = _PHONE_STRIP.sub("", str(v).strip())
    s = s.replace("(0)", "")
    s = re.sub(r"[()]", "", s)
    if s.startswith("00"):
        s = "+" + s[2:]
    if s.startswith("+"):
        return int(bool(re.fullmatch(r"\+[1-9]\d{6,14}", s)))
    return int(bool(re.fullmatch(r"0[1-9]\d{8,9}", s)))


_UK_POSTCODE = re.compile(
    r"^(GIR ?0AA|[A-PR-UWYZ]([0-9]{1,2}|[A-HK-Y][0-9]([0-9]|[ABEHMNPRV-Y])?|[0-9][A-HJKPS-UW])"
    r" ?[0-9][ABD-HJLNP-UW-Z]{2})$"
)


def is_uk_postcode(v: Any) -> int:
    s = _SPACES.sub(" ", str(v).strip().upper())
    return int(bool(_UK_POSTCODE.match(s)))


VAT_FORMATS = {
    "GB": r"\d{9}|\d{12}|GD\d{3}|HA\d{3}",
    "XI": r"\d{9}|\d{12}|GD\d{3}|HA\d{3}",
    "AT": r"U\d{8}",
    "BE": r"[01]\d{9}",
    "BG": r"\d{9,10}",
    "CY": r"\d{8}[A-Z]",
    "CZ": r"\d{8,10}",
    "DE": r"\d{9}",
    "DK": r"\d{8}",
    "EE": r"\d{9}",
    "EL": r"\d{9}",
    "ES": r"[A-Z]\d{7}[A-Z0-9]|\d{8}[A-Z]",
    "FI": r"\d{8}",
    "FR": r"[A-HJ-NP-Z0-9]{2}\d{9}",
    "HR": r"\d{11}",
    "HU": r"\d{8}",
    "IE": r"\d{7}[A-W][A-I]?|\d[A-Z+*]\d{5}[A-W]",
    "IT": r"\d{11}",
    "LT": r"\d{9}|\d{12}",
    "LU": r"\d{8}",
    "LV": r"\d{11}",
    "MT": r"\d{8}",
    "NL": r"\d{9}B\d{2}",
    "PL": r"\d{10}",
    "PT": r"\d{9}",
    "RO": r"\d{2,10}",
    "SE": r"\d{10}01",
    "SI": r"\d{8}",
    "SK": r"\d{10}",
}


def is_vat(v: Any) -> int:
    """UK (GB / XI, or 9 / 12 digits without a prefix) and EU VAT number formats (the
    country prefix and the shape of the number; no checksum)."""
    s = re.sub(r"[\s.\-]", "", str(v).upper())
    if re.fullmatch(r"\d{9}|\d{12}", s):
        return 1
    pattern = VAT_FORMATS.get(s[:2])
    return int(pattern is not None and re.fullmatch(pattern, s[2:]) is not None)


def in_range(v: Any, low: Any, high: Any) -> int:
    """1 when low <= v <= high (either bound may be NULL); numbers compare as numbers,
    other values (ISO dates) as text."""
    if v is None:
        return 1
    n = number_or_none(v)
    bounds = [b for b in (low, high) if b is not None]
    if all(number_or_none(b) is not None for b in bounds) and bounds:
        if n is None:
            return 0
        lo, hi = number_or_none(low), number_or_none(high)
        return int((lo is None or n >= lo) and (hi is None or n <= hi))
    s = str(v)
    return int((low is None or s >= str(low)) and (high is None or s <= str(high)))


def regex_full(v: Any, pattern: Any) -> int:
    from d365tool.jobs.exprfuncs import compile_regex

    try:
        return int(compile_regex(str(pattern)).fullmatch(str(v)) is not None)
    except re.error:
        return 0


# Rows and documents


def split_json(text: Any, sep: Any, trim: Any = 1, skip_empty: Any = 1) -> str | None:
    """The parts of `text` split on `sep`, as a JSON array (read with json_each)."""
    if text is None:
        return None
    s, d = str(text), str(sep)
    parts = s.split(d) if d else [s]
    if trim:
        parts = [p.strip() for p in parts]
    if skip_empty:
        parts = [p for p in parts if p != ""]
    return json.dumps(parts, ensure_ascii=False)


def json_build(shape: Any, skip_nulls: Any, *args: Any) -> str:
    """A JSON object from key, value, key, value, ... (shape 'object') or an array of the
    values (shape 'array'); numbers stay numbers, text stays text."""
    if str(shape) == "array":
        vals = [a for a in args if not (skip_nulls and a is None)]
        return json.dumps([_json_ready(a) for a in vals], ensure_ascii=False)
    obj: dict[str, Any] = {}
    for k, v in zip(args[0::2], args[1::2], strict=False):
        if skip_nulls and v is None:
            continue
        obj[str(k)] = _json_ready(v)
    return json.dumps(obj, ensure_ascii=False)


def _json_ready(v: Any) -> Any:
    if isinstance(v, bytes):
        return v.hex()
    return v


_UNSAFE_XML = re.compile(r"<!(DOCTYPE|ENTITY)", re.IGNORECASE)


@lru_cache(maxsize=128)
def _xml_root(text: str, strip_ns: bool) -> ET.Element | None:
    if _UNSAFE_XML.search(text):
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    if strip_ns:
        for el in root.iter():
            if isinstance(el.tag, str) and "}" in el.tag:
                el.tag = el.tag.split("}", 1)[1]
            for k in [k for k in el.attrib if "}" in k]:
                el.attrib[k.split("}", 1)[1]] = el.attrib.pop(k)
    return root


def xml_path(path: str) -> tuple[str, str | None] | None:
    """(ElementTree path, attribute or None) for a simple XPath: `a/b`, `.//b`, `//b`,
    `/root/a`, `a/@id`, `a/text()`, `b[@type='work']`; None when not supported."""
    p = path.strip()
    attr: str | None = None
    if p.endswith("/text()"):
        p = p[: -len("/text()")]
    elif p == "text()":
        p = "."
    m = re.search(r"(?:^|/)@([\w.-]+)$", p)
    if m:
        attr = m.group(1)
        p = p[: m.start()] or "."
    if p.startswith("//"):
        p = ".//" + p[2:]
    elif p.startswith("/"):
        p = "/" + p.lstrip("/")
    if not p or "(" in p or "::" in p:
        return None
    return p, attr


def xml_value(text: Any, path: Any, strip_ns: Any = 1) -> str | None:
    """The text (or attribute) of the first element an XPath subset finds. Documents with
    a DOCTYPE or entity declarations are refused (NULL), so nothing external is read."""
    if text is None:
        return None
    root = _xml_root(text.decode() if isinstance(text, bytes) else str(text), bool(strip_ns))
    parsed = xml_path(str(path))
    if root is None or parsed is None:
        return None
    p, attr = parsed
    if p.startswith("/"):
        first, _, rest = p[1:].partition("/")
        if first not in ("*", root.tag):
            return None
        p = rest or "."
    try:
        el = root if p == "." else root.find(p)
    except (SyntaxError, KeyError):
        return None
    if el is None:
        return None
    if attr is not None:
        return el.attrib.get(attr)
    return "".join(el.itertext()) if len(el) else el.text


def sort_key(v: Any) -> tuple[int, Any]:
    """SQLite's order of values (NULL, numbers, text, blobs); numeric text sorts as a
    number."""
    if v is None:
        return (0, 0)
    if isinstance(v, int | float):
        return (1, v)
    if isinstance(v, str):
        n = number_or_none(v)
        return (2, v) if n is None else (1, n)
    return (3, bytes(v))


class JoinText:
    """Aggregate `join_text(value, separator, distinct, directions, key1, key2, ...)`:
    non-NULL values joined with the separator in the order of the keys (`directions` has
    an 'a' or 'd' per key), optionally without repeats."""

    def __init__(self) -> None:
        self.items: list[tuple[list[tuple[int, Any]], int, str]] = []
        self.sep = ", "
        self.distinct = False
        self.dirs = ""

    def step(
        self, value: Any, sep: Any = ", ", distinct: Any = 0, dirs: Any = "", *keys: Any
    ) -> None:
        if sep is not None:
            self.sep = str(sep)
        self.distinct = bool(distinct)
        self.dirs = str(dirs or "")
        if value is None:
            return
        s = _number_text(value) if isinstance(value, float) else str(value)
        self.items.append(([sort_key(k) for k in keys], len(self.items), s))

    def finalize(self) -> str | None:
        dirs = self.dirs

        def cmp(
            x: tuple[list[tuple[int, Any]], int, str], y: tuple[list[tuple[int, Any]], int, str]
        ) -> int:
            for i, (a, b) in enumerate(zip(x[0], y[0], strict=True)):
                if a != b:
                    less = a < b
                    if i < len(dirs) and dirs[i] == "d":
                        less = not less
                    return -1 if less else 1
            return x[1] - y[1]

        parts: list[str] = []
        seen: set[str] = set()
        for _, _, s in sorted(self.items, key=cmp_to_key(cmp)):
            if self.distinct:
                if s in seen:
                    continue
                seen.add(s)
            parts.append(s)
        return self.sep.join(parts) if parts else None
