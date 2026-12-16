"""SQL literals → typed values, and their FetchXML / OData renderings."""

from __future__ import annotations

import difflib
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlglot import exp

from d365tool.metadata.models import AttributeMeta
from d365tool.sql.errors import BindError, UnsupportedSqlError

INT_TYPES = frozenset({"Integer", "BigInt"})
NUMBER_TYPES = frozenset({"Decimal", "Double", "Money"})
OPTION_TYPES = frozenset({"Picklist", "State", "Status"})
TEXT_TYPES = frozenset({"String", "Memo", "EntityName"})
GUID_TYPES = frozenset({"Uniqueidentifier", "Lookup", "Customer", "Owner"})

_INT_RE = re.compile(r"^[+-]?\d+$")


@dataclass(frozen=True)
class Value:
    kind: str  # str, int, number, bool, guid, date, datetime
    value: Any
    date_only: bool = False
    utc: bool = False  # TimeZoneIndependent / DateOnly: no time-zone conversion

    @property
    def fetch_text(self) -> str:
        match self.kind:
            case "bool":
                return "1" if self.value else "0"
            case "date":
                return self.value.isoformat()
            case "datetime":
                return self.value.isoformat().replace("+00:00", "Z")
            case _:
                return str(self.value)

    @property
    def odata(self) -> str:
        match self.kind:
            case "str":
                return "'" + self.value.replace("'", "''") + "'"
            case "bool":
                return "true" if self.value else "false"
            case "date":
                return self.value.isoformat() if self.date_only else f"{self.value}T00:00:00Z"
            case "datetime":
                if self.date_only:
                    return self.value.date().isoformat()
                text = self.value.isoformat()
                if self.value.tzinfo is None:
                    return text + "Z"
                return text.replace("+00:00", "Z")
            case _:
                return str(self.value)

    @property
    def naive_time(self) -> bool:
        """A date/time that FetchXML reads in the caller's zone but OData reads as UTC."""
        if self.kind not in ("date", "datetime") or self.date_only or self.utc:
            return False
        return self.kind == "date" or self.value.tzinfo is None


def literal(node: exp.Expression) -> Any:
    """Python value of a SQL literal (None for NULL)."""
    if isinstance(node, exp.Paren):
        return literal(node.this)
    if isinstance(node, exp.Neg):
        inner = literal(node.this)
        if isinstance(inner, int | Decimal) and not isinstance(inner, bool):
            return -inner
    elif isinstance(node, exp.National):
        return node.this
    elif isinstance(node, exp.Literal):
        if node.is_string:
            return node.this
        try:
            return int(node.this)
        except ValueError:
            return Decimal(node.this)
    elif isinstance(node, exp.Boolean):
        return bool(node.this)
    elif isinstance(node, exp.Null):
        return None
    raise UnsupportedSqlError(
        f"Only literal values are supported here, not {node.sql('tsql')!r} "
        "(expressions need local evaluation)"
    )


def coerce(attr: AttributeMeta, raw: Any) -> Value:
    """Convert a literal to the attribute's type, resolving option-set labels."""
    kind = attr.attribute_type
    if kind in OPTION_TYPES:
        return Value("int", _option_value(attr, raw))
    if kind == "Boolean":
        return Value("bool", _bool_value(attr, raw))
    if kind in INT_TYPES:
        return Value("int", _int_value(attr, raw))
    if kind in NUMBER_TYPES:
        return Value("number", _number_value(attr, raw))
    if kind == "DateTime":
        return _datetime_value(attr, raw)
    if kind in GUID_TYPES:
        return Value("guid", _guid_value(attr, raw))
    if kind in TEXT_TYPES:
        return Value("str", raw if isinstance(raw, str) else str(raw))
    raise UnsupportedSqlError(
        f"Comparing {kind} column '{attr.logical_name}' with a value is not supported yet"
    )


def _mismatch(attr: AttributeMeta, raw: Any, expected: str) -> BindError:
    return BindError(
        f"Column '{attr.logical_name}' ({attr.attribute_type}) expects {expected}, got {raw!r}"
    )


def _int_value(attr: AttributeMeta, raw: Any) -> int:
    if isinstance(raw, bool):
        raise _mismatch(attr, raw, "an integer")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, Decimal) and raw == raw.to_integral_value():
        return int(raw)
    if isinstance(raw, str) and _INT_RE.match(raw.strip()):
        return int(raw.strip())
    raise _mismatch(attr, raw, "an integer")


def _number_value(attr: AttributeMeta, raw: Any) -> int | Decimal:
    if isinstance(raw, int | Decimal) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        try:
            return Decimal(raw.strip())
        except InvalidOperation:
            pass
    raise _mismatch(attr, raw, "a number")


def _labels(attr: AttributeMeta) -> str:
    return ", ".join(f"{o.label} ({o.value})" for o in attr.options)


def _option_value(attr: AttributeMeta, raw: Any) -> int:
    if not isinstance(raw, str) or _INT_RE.match(raw.strip()):
        return _int_value(attr, raw)
    wanted = raw.strip().casefold()
    values = sorted({o.value for o in attr.options if o.label.casefold() == wanted})
    if len(values) == 1:
        return values[0]
    if len(values) > 1:
        raise BindError(
            f"Label {raw!r} is ambiguous for '{attr.logical_name}' (values {values}); "
            "use the numeric value"
        )
    hint = difflib.get_close_matches(raw, [o.label for o in attr.options], n=1, cutoff=0.6)
    did_you_mean = f" Did you mean {hint[0]!r}?" if hint else ""
    raise BindError(
        f"Unknown label {raw!r} for option set '{attr.logical_name}'.{did_you_mean} "
        f"Valid labels: {_labels(attr) or '(none in metadata)'}"
    )


def _bool_value(attr: AttributeMeta, raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        text = raw.strip().casefold()
        if text in ("true", "1"):
            return True
        if text in ("false", "0"):
            return False
        for option in attr.options:
            if option.label.casefold() == text:
                return bool(option.value)
    raise _mismatch(attr, raw, f"a boolean (0/1, true/false or {_labels(attr) or 'a label'})")


def _datetime_value(attr: AttributeMeta, raw: Any) -> Value:
    date_only = attr.datetime_behavior == "DateOnly"
    utc = attr.datetime_behavior in ("DateOnly", "TimeZoneIndependent")
    if isinstance(raw, str):
        text = raw.strip()
        try:
            if len(text) == 10:
                return Value("date", date.fromisoformat(text), date_only, utc)
            return Value("datetime", datetime.fromisoformat(text), date_only, utc)
        except ValueError:
            pass
    raise _mismatch(attr, raw, "an ISO date such as '2024-01-31' or '2024-01-31T09:30:00'")


def _guid_value(attr: AttributeMeta, raw: Any) -> str:
    if isinstance(raw, str):
        try:
            return str(uuid.UUID(raw.strip()))
        except ValueError:
            pass
    raise _mismatch(attr, raw, "a GUID")
