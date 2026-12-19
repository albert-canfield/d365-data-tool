"""After a real run writes: is each record stored as it was sent?

`differences` sets the values a written record was sent beside the ones read back from
it. Numbers are compared exactly (2.226 sent and 2.23 stored differ), except a value the
precision check let Dynamics round (`write.precision`, `precision: warn`), which is
compared with the value it is stored as. Choices are compared by value, lookups by id,
dates in UTC, empty text the same as no value; files, images and party lists are left
out.
"""

from __future__ import annotations

from typing import Any

from d365tool.metadata.models import AttributeMeta
from d365tool.write.compare import result_column, shown, values_same
from d365tool.write.precision import same_number
from d365tool.write.prepare import STATE_ATTRS

NUMBER_TYPES = frozenset({"Money", "Decimal", "Double", "Integer", "BigInt"})
TEXT_TYPES = frozenset({"String", "Memo"})
HEAD = ["row", "record", "column", "sent", "stored"]


def compared(attr: AttributeMeta | None) -> bool:
    """Whether a written column's value can be read back and compared."""
    return (
        attr is not None
        and attr.is_valid_for_read
        and not attr.is_file
        and not attr.is_image
        and attr.attribute_type != "PartyList"
    )


def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _same(attr: AttributeMeta, want: Any, got: Any) -> bool:
    if _blank(want) or _blank(got):
        return _blank(want) and _blank(got)
    if attr.attribute_type in NUMBER_TYPES:
        return same_number(want, got)
    if attr.logical_name in STATE_ATTRS:
        try:
            return int(want) == int(got)
        except (TypeError, ValueError):
            return False
    if attr.attribute_type in TEXT_TYPES:
        return str(want).replace("\r\n", "\n") == str(got).replace("\r\n", "\n")
    return values_same(attr, want, got)


def differences(
    columns: dict[str, AttributeMeta],
    sent: dict[str, Any],
    stored: dict[str, Any],
    *,
    expected: dict[str, Any] | None = None,
    sets: dict[str, str] | None = None,
) -> list[tuple[str, Any, Any]]:
    """(column, value sent, value stored) for each column of a written record whose value
    read back differs. `expected`: column -> the value Dynamics was allowed to store
    instead of the one sent (rounded)."""
    out: list[tuple[str, Any, Any]] = []
    expected = {k.lower(): v for k, v in (expected or {}).items()}
    for col, value in sent.items():
        attr = columns.get(col.lower())
        if attr is None or not compared(attr):
            continue
        got = stored.get(result_column(attr))
        want = expected.get(col.lower(), value)
        if not _same(attr, want, got):
            out.append((attr.logical_name, value, shown(attr, stored, sets or {})))
    return out
