"""Before and after: the current values of the records a planned write changes.

For every planned update, upsert, delete and state change, `CurrentValues.read` reads the
record's current values of the destination's columns with FetchXML: an `in` condition on
the primary key, or on the alternate key when the record is addressed by one (an `or` of
`and` filters for a key of several columns). Up to `READ_CHUNK` records go in a request (fewer
when the URL would get too long) and a few requests run at a time; the client's pacing and
retries apply. Only reads are sent, so it works where writes are refused.

`compare_values` then sets each value the write would send beside the current one and lists
the columns that differ, compared after the conversion the write does: numbers as numbers
(money and decimals rounded to the precision the current value shows, at least 2 places),
choices by value, lookups by id, dates in UTC, empty text the same as no value.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote
from xml.sax.saxutils import escape, quoteattr

from d365tool.metadata.models import AttributeMeta, EntityMeta
from d365tool.write.changes import is_placeholder, key_values
from d365tool.write.diff import same
from d365tool.write.prepare import STATE_ATTRS

READ_CHUNK = 500
# URL-encoded FetchXML characters per request (Dataverse refuses URLs over 32 KB).
URL_BUDGET = 24_000
READ_CONCURRENCY = 4
COMPARED_OPS = frozenset({"update", "upsert", "delete"})
FORMATTED = "@OData.Community.Display.V1.FormattedValue"
LOOKUP_NAME = "@Microsoft.Dynamics.CRM.lookuplogicalname"
LABELLED = frozenset({"Picklist", "State", "Status", "MultiSelectPicklist"})

# (entity set, FetchXML) -> the records it returns, every page.
Fetch = Callable[[str, str], Awaitable[list[dict[str, Any]]]]


class CompareError(Exception):
    """The current values could not be read."""


def column_attrs(entity: EntityMeta) -> dict[str, AttributeMeta]:
    """Change-file column (lower case) -> attribute: attributes by logical name, lookups also
    by the navigation property a write binds them through."""
    out = {k.lower(): a for k, a in entity.attributes.items()}
    for rel in entity.many_to_one:
        nav = rel.referencing_navigation_property
        a = entity.attribute(rel.referencing_attribute)
        if nav and a is not None:
            out.setdefault(nav.lower(), a)
    return out


def result_column(a: AttributeMeta) -> str:
    """The column a read returns an attribute's value in."""
    return f"_{a.logical_name}_value" if a.is_lookup else a.logical_name


def is_compared(rec: dict[str, Any]) -> bool:
    return str(rec.get("op")) in COMPARED_OPS or bool(rec.get("state"))


ETAG = "@odata.etag"
VERSION = "versionnumber"


def version_of(cur: dict[str, Any] | None) -> str | None:
    """A read record's version as an `If-Match` value: its `@odata.etag`, else one made
    from its `versionnumber` (the row version the etag carries)."""
    if not cur:
        return None
    tag = cur.get(ETAG)
    if tag:
        return str(tag)
    v = cur.get(VERSION)
    return f'W/"{v}"' if v not in (None, "") else None


class CurrentValues:
    """Reads the current values of the records planned chunks change."""

    def __init__(
        self,
        entity: EntityMeta,
        attrs: list[AttributeMeta],
        fetch: Fetch,
        *,
        key_attrs: list[str] | None = None,
        chunk: int = READ_CHUNK,
        concurrency: int = READ_CONCURRENCY,
        url_budget: int = URL_BUDGET,
        on_progress: Callable[[int, int], None] | None = None,
        versions: bool = False,
    ) -> None:
        self.entity = entity
        self.pk = entity.primary_id_attribute.lower()
        names = {self.pk, *(a.logical_name.lower() for a in attrs)}
        if entity.primary_name_attribute:
            names.add(entity.primary_name_attribute.lower())
        if versions:
            # Each record's version for the change check (`version_of`); responses also
            # carry `@odata.etag`.
            names.add(VERSION)
        self.attrs = [a for n in sorted(names) if (a := entity.attribute(n)) is not None]
        self.key_attrs = [k.lower() for k in key_attrs or []]
        self.fetch = fetch
        self.chunk = max(1, chunk)
        self.concurrency = max(1, concurrency)
        self.url_budget = url_budget
        self.on_progress = on_progress
        self.requests = 0
        # Most records one request asked for (the batching tests read it).
        self.largest = 0

    def _key_of(self, rec: dict[str, Any]) -> tuple[str, ...] | None:
        if not self.key_attrs:
            return None
        vals = key_values(rec.get("key_path"))
        if not all(k in vals for k in self.key_attrs):
            return None
        return tuple(str(vals[k]) for k in self.key_attrs)

    async def read(self, records: list[dict[str, Any]]) -> dict[int, dict[str, Any] | None]:
        """Input row -> its record's current values, or None when the record wasn't found.
        Rows of records that aren't compared (creates, actions) are left out."""
        by_id: dict[str, list[int]] = {}
        by_key: dict[tuple[str, ...], list[int]] = {}
        # The values a key is asked for with, as the input has them.
        sent: dict[tuple[str, ...], tuple[str, ...]] = {}
        for rec in records:
            if not is_compared(rec):
                continue
            rid = rec.get("record_id")
            if rid and not is_placeholder(rid):
                by_id.setdefault(str(rid).lower(), []).append(int(rec["row"]))
            elif (key := self._key_of(rec)) is not None:
                low = tuple(v.lower() for v in key)
                sent.setdefault(low, key)
                by_key.setdefault(low, []).append(int(rec["row"]))
        out: dict[int, dict[str, Any] | None] = {
            r: None for rows in (*by_id.values(), *by_key.values()) for r in rows
        }
        jobs: list[tuple[str, list[Any]]] = [
            ("id", c) for c in self._chunks(list(by_id), lambda v: _value_xml(v))
        ]
        jobs += [("key", c) for c in self._chunks(list(sent.values()), self._key_xml)]
        if not jobs:
            return out
        total = len(by_id) + len(by_key)
        done = 0
        sem = asyncio.Semaphore(self.concurrency)

        async def one(kind: str, items: list[Any]) -> None:
            nonlocal done
            async with sem:
                xml = self._fetchxml(kind, items)
                self.requests += 1
                self.largest = max(self.largest, len(items))
                try:
                    got = await self.fetch(self.entity.entity_set_name, xml)
                except Exception as e:  # noqa: BLE001 - reported, the run carries on
                    raise CompareError(f"{type(e).__name__}: {e}") from e
            for cur in got:
                if kind == "id":
                    rows = by_id.get(str(cur.get(self.pk) or "").lower(), [])
                else:
                    rows = by_key.get(self._result_key(cur), [])
                for r in rows:
                    out[r] = cur
            done += len(items)
            if self.on_progress is not None:
                self.on_progress(done, total)

        await asyncio.gather(*(one(k, items) for k, items in jobs))
        return out

    def _result_key(self, cur: dict[str, Any]) -> tuple[str, ...]:
        cols = []
        for k in self.key_attrs:
            a = self.entity.attribute(k)
            v = cur.get(result_column(a) if a is not None else k)
            cols.append("" if v is None else str(v).lower())
        return tuple(cols)

    def _chunks(self, items: list[Any], cost_of: Callable[[Any], str]) -> list[list[Any]]:
        base = len(quote(self._fetchxml("id", [])))
        out: list[list[Any]] = []
        cur: list[Any] = []
        used = base
        for item in items:
            cost = len(quote(cost_of(item)))
            if cur and (len(cur) >= self.chunk or used + cost > self.url_budget):
                out.append(cur)
                cur, used = [], base
            cur.append(item)
            used += cost
        if cur:
            out.append(cur)
        return out

    def _key_xml(self, key: tuple[str, ...]) -> str:
        if len(self.key_attrs) == 1:
            return _value_xml(key[0])
        conds = "".join(
            f"<condition attribute={quoteattr(a)} operator='eq' value={quoteattr(v)}/>"
            for a, v in zip(self.key_attrs, key, strict=True)
        )
        return f"<filter type='and'>{conds}</filter>"

    def _fetchxml(self, kind: str, items: list[Any]) -> str:
        cols = "".join(f"<attribute name={quoteattr(a.logical_name)}/>" for a in self.attrs)
        if kind == "id":
            vals = "".join(_value_xml(v) for v in items)
            filt = (
                f"<filter><condition attribute={quoteattr(self.pk)} operator='in'>{vals}"
                "</condition></filter>"
            )
        elif len(self.key_attrs) == 1:
            vals = "".join(_value_xml(v[0]) for v in items)
            filt = (
                f"<filter><condition attribute={quoteattr(self.key_attrs[0])} operator='in'>"
                f"{vals}</condition></filter>"
            )
        else:
            filt = "<filter type='or'>" + "".join(self._key_xml(k) for k in items) + "</filter>"
        name = quoteattr(self.entity.logical_name)
        return f"<fetch mapping='logical'><entity name={name}>{cols}{filt}</entity></fetch>"


def _value_xml(v: Any) -> str:
    return f"<value>{escape(str(v))}</value>"


def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _places(v: Any) -> int:
    try:
        exp = Decimal(str(v)).normalize().as_tuple().exponent
    except InvalidOperation:
        return 0
    return -exp if isinstance(exp, int) and exp < 0 else 0


def values_same(attr: AttributeMeta, new: Any, current: Any) -> bool:
    """Whether the value a write sends equals the current one, as Dataverse would store it."""
    if _blank(new) or _blank(current):
        return _blank(new) and _blank(current)
    t = attr.attribute_type
    if t in ("Money", "Decimal"):
        try:
            step = Decimal(1).scaleb(-max(2, _places(current)))
            a = Decimal(str(new)).quantize(step, ROUND_HALF_UP)
            b = Decimal(str(current)).quantize(step, ROUND_HALF_UP)
        except InvalidOperation:
            return False
        return a == b
    if t == "Boolean":
        return _bool(new) == _bool(current)
    if t in ("String", "Memo"):
        return str(new) == str(current)
    return same(attr, new, current)


def _bool(v: Any) -> Any:
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes")
    return bool(v)


def shown(attr: AttributeMeta, cur: dict[str, Any], sets: dict[str, str]) -> Any:
    """A current value as the review shows it: lookups as `entityset(id)` with the record's
    name, choices with their label."""
    col = result_column(attr)
    raw = cur.get(col)
    if raw is None:
        return None
    label = cur.get(col + FORMATTED)
    if attr.is_lookup:
        logical = cur.get(col + LOOKUP_NAME)
        if not logical and len(attr.targets) == 1:
            logical = attr.targets[0]
        prefix = sets.get(str(logical).lower()) or logical
        text = f"{prefix}({raw})" if prefix else str(raw)
        return f"{text} ({label})" if label else text
    if attr.attribute_type in LABELLED and label and str(label) != str(raw):
        return f"{raw} ({label})"
    return raw


def compare_values(
    columns: dict[str, AttributeMeta],
    values: dict[str, Any],
    cur: dict[str, Any] | None,
    sets: dict[str, str],
    *,
    delete: bool = False,
    extra: list[str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """(column -> current value shown, columns that differ) for one record. A delete lists
    every column that holds a value (it goes); `extra` columns are read and shown only."""
    was: dict[str, Any] = {}
    changed: list[str] = []
    for col in [*values, *(c for c in extra or [] if c not in values)]:
        attr = columns.get(col.lower())
        if attr is None:
            if col in values and not _blank(values[col]):
                changed.append(col)
            continue
        if cur is None:
            was[col] = None
            if col in values and not _blank(values[col]):
                changed.append(col)
            continue
        was[col] = shown(attr, cur, sets)
        if delete:
            if not _blank(cur.get(result_column(attr))):
                changed.append(col)
            continue
        if col not in values:
            continue
        if attr.is_file or attr.is_image:
            changed.append(col)
            continue
        current = cur.get(result_column(attr))
        if attr.logical_name in STATE_ATTRS and current is not None:
            if int(values[col]) != int(current):
                changed.append(col)
            continue
        if not values_same(attr, values[col], current):
            changed.append(col)
    return was, changed
