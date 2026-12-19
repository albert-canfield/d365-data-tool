"""Convert input cell values to Web API JSON values using attribute metadata."""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from d365tool.metadata.models import AttributeMeta

STRING_TYPES = {"String", "Memo", "EntityName"}
INT_TYPES = {"Integer", "BigInt"}
FLOAT_TYPES = {"Decimal", "Double", "Money"}
OPTION_TYPES = {"Picklist", "State", "Status"}
LOOKUP_TYPES = {"Lookup", "Customer", "Owner"}
SUPPORTED_TYPES = (
    STRING_TYPES
    | INT_TYPES
    | FLOAT_TYPES
    | OPTION_TYPES
    | LOOKUP_TYPES
    | {"Boolean", "DateTime", "Uniqueidentifier", "MultiSelectPicklist"}
)

_TRUE = {"true", "yes", "y", "1", "t"}
_FALSE = {"false", "no", "n", "0", "f"}
# Characters XML 1.0 can't carry: C0 controls but tab/LF/CR, unpaired surrogates (a Python
# str only holds surrogates that are unpaired), and the non-characters U+FFFE / U+FFFF.
INVALID_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


class CoercionError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


# Turns a naive local date/time into an aware UTC one (`options.input_time_zone`).
ToUtc = Callable[[datetime], datetime]


def coerce(attr: AttributeMeta, value: Any, *, to_utc: ToUtc | None = None) -> Any:
    """Return the JSON value for a non-empty cell, or raise CoercionError."""
    t = attr.attribute_type
    if t in STRING_TYPES:
        s = value if isinstance(value, str) else _to_text(value)
        if attr.max_length is not None and len(s) > attr.max_length:
            raise CoercionError(
                "TOO_LONG",
                f"{attr.logical_name}: {len(s)} characters exceeds the maximum {attr.max_length}",
            )
        return s
    if t in INT_TYPES:
        return _in_range(attr, _to_int(attr, value))
    if t in FLOAT_TYPES:
        return _in_range(attr, _to_number(attr, value))
    if t == "Boolean":
        return _to_bool(attr, value)
    if t == "DateTime":
        return _to_datetime(attr, value, to_utc)
    if t in ("Uniqueidentifier", *LOOKUP_TYPES):
        return to_guid(attr.logical_name, value)
    if t in OPTION_TYPES:
        return option_value(attr, value)
    if t == "MultiSelectPicklist":
        parts = [p.strip() for p in re.split(r"[;,]", _to_text(value)) if p.strip()]
        return ",".join(str(option_value(attr, p)) for p in parts)
    raise CoercionError("UNSUPPORTED_TYPE", f"{attr.logical_name}: type {t} can't be written yet")


def strip_invalid_chars(text: str) -> str:
    return INVALID_XML_CHARS.sub("", text)


def flag_value(name: str, value: Any) -> bool | None:
    """A change-flag cell: True / False, or None when empty."""
    if is_empty(value):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float) and value in (0, 1):
        return bool(value)
    s = str(value).strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    raise CoercionError(
        "INVALID_CHANGE_FLAG", f"{name}: change flag {value!r} is not true/false/yes/no/1/0"
    )


def to_text(value: Any) -> str:
    return value if isinstance(value, str) else _to_text(value)


def _to_text(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime | date):
        return value.isoformat()
    return str(value)


def _bad(attr: AttributeMeta, value: Any, expected: str) -> CoercionError:
    return CoercionError(
        "INVALID_VALUE", f"{attr.logical_name}: {value!r} is not a valid {expected}"
    )


def _in_range(attr: AttributeMeta, n: int | float) -> int | float:
    """Dataverse refuses a number outside its column's range: the row is invalid."""
    lo, hi = attr.min_value, attr.max_value
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        raise CoercionError(
            "OUT_OF_RANGE",
            f"{attr.logical_name}: {_to_text(n)} is outside the allowed range "
            f"{_to_text(lo) if lo is not None else '...'} to "
            f"{_to_text(hi) if hi is not None else '...'}",
        )
    return n


def _to_int(attr: AttributeMeta, value: Any) -> int:
    if isinstance(value, bool):
        raise _bad(attr, value, "whole number")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise _bad(attr, value, "whole number")
    s = str(value).strip().replace(",", "")
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise _bad(attr, value, "whole number") from None
    if d != d.to_integral_value():
        raise _bad(attr, value, "whole number")
    return int(d)


def _to_number(attr: AttributeMeta, value: Any) -> float | int:
    if isinstance(value, bool):
        raise _bad(attr, value, "number")
    if isinstance(value, int | float):
        f = float(value)
    else:
        s = str(value).strip().replace(",", "")
        for sym in ("£", "$", "€"):
            s = s.replace(sym, "")
        try:
            f = float(Decimal(s))
        except InvalidOperation:
            raise _bad(attr, value, "number") from None
    if math.isnan(f) or math.isinf(f):
        raise _bad(attr, value, "number")
    return int(f) if f.is_integer() and abs(f) < 2**53 else f


def _to_bool(attr: AttributeMeta, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float) and value in (0, 1):
        return bool(value)
    s = str(value).strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    for o in attr.options:
        if o.label.lower() == s:
            return bool(o.value)
    labels = ", ".join(o.label for o in attr.options)
    extra = f" or one of: {labels}" if labels else ""
    raise CoercionError(
        "INVALID_VALUE", f"{attr.logical_name}: {value!r} is not true/false/yes/no/1/0{extra}"
    )


def _to_datetime(attr: AttributeMeta, value: Any, to_utc: ToUtc | None = None) -> str:
    date_only = attr.datetime_behavior == "DateOnly"
    try:
        dt = parse_datetime(value)
    except ValueError:
        raise CoercionError(
            "INVALID_VALUE",
            f"{attr.logical_name}: {value!r} is not an ISO 8601 date/time "
            "(e.g. 2024-05-31 or 2024-05-31T14:30:00Z)",
        ) from None
    if date_only:
        return dt.date().isoformat()
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC)
    elif attr.datetime_behavior == "TimeZoneIndependent" or to_utc is None:
        # Time-zone independent values are stored as given; naive values default to UTC.
        dt = dt.replace(tzinfo=UTC)
    else:
        try:
            dt = to_utc(dt)
        except ValueError as e:
            raise CoercionError("INVALID_TIME_ZONE", f"{attr.logical_name}: {e}") from None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_datetime(value: Any) -> datetime:
    """A date/time from a cell (naive when it has no offset); ValueError when it isn't one."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    s = str(value).strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def converts_local(attr: AttributeMeta) -> bool:
    """Whether naive values of this column are shifted by `options.input_time_zone`."""
    return attr.attribute_type == "DateTime" and attr.datetime_behavior not in (
        "DateOnly",
        "TimeZoneIndependent",
    )


def to_guid(name: str, value: Any) -> str:
    s = str(value).strip().strip("{}")
    try:
        return str(uuid.UUID(s))
    except ValueError:
        raise CoercionError("INVALID_GUID", f"{name}: {value!r} is not a GUID") from None


def option_value(attr: AttributeMeta, value: Any) -> int:
    """Map an option label (case-insensitive) or numeric value to the option value."""
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int):
        if not attr.options or any(o.value == value for o in attr.options):
            return value
    else:
        s = str(value).strip()
        low = s.lower()
        for o in attr.options:
            if o.label.lower() == low:
                return o.value
        if re.fullmatch(r"-?\d+", s):
            n = int(s)
            if not attr.options or any(o.value == n for o in attr.options):
                return n
    valid = ", ".join(f"{o.label} ({o.value})" for o in attr.options)
    raise CoercionError(
        "UNKNOWN_OPTION", f"{attr.logical_name}: unknown option {value!r}; valid: {valid}"
    )


def odata_literal(attr: AttributeMeta, value: Any) -> str:
    """Format a coerced value as an OData URL literal (key segments and $filter)."""
    t = attr.attribute_type
    if isinstance(value, bool):
        return "true" if value else "false"
    if t in STRING_TYPES:
        return "'" + str(value).replace("'", "''") + "'"
    return str(value)


def now_utc() -> datetime:
    return datetime.now(UTC)
