"""Deterministic data masking for the `mask` transform (copying production data to a test
environment).

Every strategy that invents a value derives it from HMAC-SHA256(key, strategy + value),
where the key comes from a secret seed (`keychain:...`, `env:NAME` or a job var): the same
input gives the same output in every run and every table, so masked keys still join, and
without the seed the output can't be traced back. Fake names, e-mail addresses and phone
numbers come from the small built-in lists below (no external data).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from d365tool.jobs.exprfuncs import is_date_only, parse_datetime, sqlite_datetime

FIRST_NAMES = (
    "Alex", "Amara", "Anna", "Arjun", "Ben", "Carla", "Chen", "Chloe", "Daniel", "Daria",
    "David", "Elena", "Emma", "Eric", "Fatima", "Felix", "Grace", "Hana", "Hugo", "Ines",
    "Isaac", "Jack", "Jana", "Jonas", "Julia", "Karim", "Kate", "Lars", "Laura", "Leo",
    "Lina", "Lucas", "Maya", "Marco", "Maria", "Mark", "Mia", "Nadia", "Nina", "Noah",
    "Olivia", "Omar", "Paul", "Priya", "Rafael", "Rosa", "Ruth", "Sam", "Sara", "Simon",
    "Sofia", "Tariq", "Tom", "Uma", "Victor", "Wei", "Yara", "Yusuf", "Zoe", "Zara",
)  # fmt: skip
LAST_NAMES = (
    "Adams", "Ahmed", "Baker", "Berg", "Brown", "Campbell", "Carter", "Chen", "Clarke",
    "Costa", "Davies", "Dubois", "Evans", "Fischer", "Garcia", "Green", "Hall", "Hansen",
    "Hughes", "Jansen", "Jones", "Kaur", "Khan", "Kim", "Kowalski", "Lee", "Lopez",
    "Martin", "Meyer", "Moore", "Murphy", "Nguyen", "Novak", "Okafor", "Patel", "Perez",
    "Peters", "Price", "Reed", "Rossi", "Santos", "Schmidt", "Scott", "Silva", "Singh",
    "Smith", "Taylor", "Thomas", "Turner", "Visser", "Walker", "Wang", "Ward", "White",
    "Wilson", "Wood", "Wright", "Young", "Zhang", "Ziegler",
)  # fmt: skip
EMAIL_DOMAINS = ("example.com", "example.org", "example.net")

# Country calling codes with one or two digits; every other code has three.
_CC1 = {"1", "7"}
_CC2 = {
    "20", "27", "30", "31", "32", "33", "34", "36", "39", "40", "41", "43", "44", "45",
    "46", "47", "48", "49", "51", "52", "53", "54", "55", "56", "57", "58", "60", "61",
    "62", "63", "64", "65", "66", "81", "82", "84", "86", "90", "91", "92", "93", "94",
    "95", "98",
}  # fmt: skip


class MaskError(ValueError):
    pass


def resolve_seed(ref: str, params: Mapping[str, Any]) -> bytes:
    """The masking key for a seed reference: `keychain:<service>/<name>`, `env:NAME`, or
    `@var` (a job var, e.g. passed with --var)."""
    ref = ref.strip()
    if ref.startswith("@"):
        name = ref[1:]
        key = next((k for k in params if k.lower() == name.lower()), None)
        value = params.get(key) if key is not None else None
        if value is None or str(value) == "":
            raise MaskError(f"mask seed: job var '{name}' is not set")
        secret = str(value)
    elif ref.startswith("env:"):
        secret = os.environ.get(ref[4:], "")
        if not secret:
            raise MaskError(f"mask seed: environment variable '{ref[4:]}' is not set")
    else:
        from d365tool.config import ConfigError, resolve_secret

        try:
            secret = resolve_secret(ref)
        except ConfigError as e:
            raise MaskError(f"mask seed: {e}") from None
    return hashlib.sha256(secret.encode("utf-8")).digest()


def _text(v: Any) -> str:
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return v.hex() if isinstance(v, bytes) else str(v)


def digest(key: bytes, strategy: str, value: Any) -> bytes:
    return hmac.new(key, f"{strategy}\0{_text(value)}".encode(), hashlib.sha256).digest()


def _pick(d: bytes, i: int, n: int) -> int:
    return int.from_bytes(d[i : i + 4], "big") % n


def fake_name(key: bytes, value: Any, part: Any = "full") -> str:
    d = digest(key, "name", value)
    first = FIRST_NAMES[_pick(d, 0, len(FIRST_NAMES))]
    last = LAST_NAMES[_pick(d, 4, len(LAST_NAMES))]
    return {"first": first, "last": last}.get(str(part), f"{first} {last}")


def fake_email(key: bytes, value: Any, keep_domain: Any = 0) -> str:
    text = _text(value)
    d = digest(key, "email", text.lower())
    first = FIRST_NAMES[_pick(d, 0, len(FIRST_NAMES))].lower()
    last = LAST_NAMES[_pick(d, 4, len(LAST_NAMES))].lower()
    domain = EMAIL_DOMAINS[_pick(d, 8, len(EMAIL_DOMAINS))]
    if keep_domain and "@" in text:
        domain = text.rsplit("@", 1)[1].strip() or domain
    return f"{first}.{last}{_pick(d, 12, 10000):04d}@{domain}"


def _country_code(digits: str) -> int:
    if digits[:1] in _CC1:
        return 1
    return 2 if digits[:2] in _CC2 else 3


def fake_phone(key: bytes, value: Any, keep_country_code: Any = 0) -> str:
    """Every digit replaced, the layout (spaces, brackets, '+') kept; a leading trunk '0'
    stays, and with keep_country_code so does the international prefix (+44, 0044)."""
    text = _text(value)
    d = digest(key, "phone", re.sub(r"\D", "", text))
    keep = 0
    stripped = text.lstrip()
    if stripped.startswith("+") or stripped.startswith("00"):
        rest = re.sub(r"\D", "", stripped[1:] if stripped.startswith("+") else stripped[2:])
        if keep_country_code and rest:
            keep = _country_code(rest) + (0 if stripped.startswith("+") else 2)
    elif stripped.startswith("0"):
        keep = 1
    out, seen, i = [], 0, 0
    for ch in text:
        if ch.isdigit():
            if seen < keep:
                out.append(ch)
            else:
                digit = d[i % len(d)] % 10
                if seen == keep and digit == 0:
                    digit = 1 + d[(i + 7) % len(d)] % 9
                out.append(str(digit))
                i += 1
            seen += 1
        else:
            out.append(ch)
    return "".join(out)


def hash_value(key: bytes, value: Any) -> str:
    return hmac.new(key, _text(value).encode(), hashlib.sha256).hexdigest()


def partial(value: Any, first: Any, last: Any, char: Any = "*") -> str:
    """Keep the first and last characters, mask the rest (all of it when it's too short)."""
    s = _text(value)
    a, b = max(int(first or 0), 0), max(int(last or 0), 0)
    c = (str(char) or "*")[0]
    if a + b >= len(s):
        return c * len(s)
    return s[:a] + c * (len(s) - a - b) + (s[len(s) - b :] if b else "")


def shift_date(key: bytes, value: Any, days: Any, by: Any = None) -> str | None:
    """The date moved by a repeatable number of days in [-days, +days] (never 0), chosen by
    `by` (e.g. the record's id, so all its dates move together) or else the value."""
    dt = parse_datetime(value)
    n = abs(int(days or 0))
    if dt is None:
        return None
    if n == 0:
        return _text(value)
    d = digest(key, "shift", by if by is not None else value)
    offset = _pick(d, 0, 2 * n) - n
    offset = offset if offset < 0 else offset + 1
    moved = dt + timedelta(days=offset)
    if is_date_only(value):
        return moved.date().isoformat()
    text = _text(value)
    if "T" in text:
        return moved.isoformat().replace("+00:00", "Z") if text.endswith("Z") else moved.isoformat()
    return sqlite_datetime(moved)


def random_number(key: bytes, value: Any, low: Any, high: Any, decimals: Any = 0) -> Any:
    lo, hi = float(low), float(high)
    if hi < lo:
        lo, hi = hi, lo
    d = digest(key, "number", value)
    frac = int.from_bytes(d[:8], "big") / 2**64
    places = max(int(decimals or 0), 0)
    if places == 0:
        a, b = int(lo), int(hi)
        return a + int(frac * (b - a + 1))
    return round(lo + frac * (hi - lo), places)
