"""Reading FetchXML past Dataverse's legacy paging limit.

Dataverse pages with a paging cookie, except when a query sorts on a linked table (an
`<order>` inside a `<link-entity>`, an `<order entityname=...>`, or `useraworderby`). Those
queries fall back to page numbers, which stop at 50,000 records *without* saying there are
more. Two defences:

- `make_cookie_pageable` rewrites such a query to sort on the root table's primary id (cookie
  paging, no limit) and returns the original sort so the caller can re-apply it locally;
- a DISTINCT query is read without `distinct` (the server can't de-duplicate rows it pages
  by id) and de-duplicated locally before that sort;
- `stopped_at_legacy_limit` recognises a read that ended exactly at the limit, so callers fail
  loudly instead of returning a silently truncated result.

https://learn.microsoft.com/power-apps/developer/data-platform/fetchxml/page-results
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from d365tool.metadata.models import EntityMeta

LEGACY_LIMIT = 50_000
DEFAULT_PAGE = 5_000
FORMATTED = "@OData.Community.Display.V1.FormattedValue"
# Dataverse sorts these on their label (lookups on the related record's name); with
# useraworderby, choices sort on their values.
_LOOKUPS = {"Lookup", "Customer", "Owner"}
_CHOICES = {"Picklist", "State", "Status", "Boolean"}


class PagingLimitError(RuntimeError):
    """A FetchXML read ended at the legacy paging limit; the result may be incomplete."""


@dataclass(frozen=True)
class SortKey:
    alias: str | None  # link-entity alias; None for the root entity
    attribute: str
    descending: bool

    @property
    def column(self) -> str:
        """The staged column name (`alias.attr` for linked attributes)."""
        return f"{self.alias}.{self.attribute}" if self.alias else self.attribute


def needs_rewrite(root: ET.Element) -> bool:
    """True when Dataverse would page this query by page number (limited to 50,000 rows)."""
    if root.get("aggregate") == "true":
        return False
    if root.get("useraworderby") == "true":
        return True
    entity = root.find("entity")
    if entity is None:
        return False
    if any(o.get("entityname") for o in entity.findall("order")):
        return True
    return any(link.find("order") is not None for link in entity.iter("link-entity"))


_FILTER_LINKS = {"any", "not any", "all", "not all", "exists", "in"}


def _joined_links(el: ET.Element) -> list[ET.Element]:
    """Link-entities whose columns join the result (not the filtering link types, nor
    link-entities inside a filter)."""
    out: list[ET.Element] = []
    for link in el.findall("link-entity"):
        if " ".join((link.get("link-type") or "inner").lower().split()) not in _FILTER_LINKS:
            out.append(link)
            out.extend(_joined_links(link))
    return out


def make_cookie_pageable(root: ET.Element, primary_id: str) -> list[SortKey]:
    """Rewrite `root` in place to sort on `primary_id` only; return the original sort.

    Attributes a sort refers to are added to the query when missing, so the caller can sort
    the staged rows the same way afterwards.
    """
    entity = root.find("entity")
    assert entity is not None
    root.attrib.pop("useraworderby", None)
    keys: list[SortKey] = []

    def take(parent: ET.Element, alias: str | None) -> None:
        for order in list(parent.findall("order")):
            attr = order.get("attribute")
            desc = order.get("descending", "false").lower() == "true"
            target = order.get("entityname") or alias
            if attr:
                keys.append(SortKey(target, attr.lower(), desc))
            parent.remove(order)

    take(entity, None)
    joined = _joined_links(entity)
    for link in joined:
        if not link.get("alias"):
            link.set("alias", link.get("name", ""))
        take(link, link.get("alias"))
    by_alias = {link.get("alias"): link for link in joined}
    for key in keys:
        holder = by_alias.get(key.alias) if key.alias else entity
        if holder is None:
            continue
        if holder.find("all-attributes") is not None:
            continue
        names = {a.get("name", "").lower() for a in holder.findall("attribute")}
        if key.attribute not in names:
            holder.insert(0, ET.Element("attribute", {"name": key.attribute}))
    entity.append(ET.Element("order", {"attribute": primary_id}))
    return keys


def stopped_at_legacy_limit(
    total_rows: int, last_page_rows: int, page_size: int, more: bool, cookie: str | None
) -> bool:
    """A read that ended on a full page exactly at a multiple of the page size, at or past the
    legacy limit, with no paging cookie: Dataverse stopped, not the data."""
    return (
        not more
        and not cookie
        and page_size > 0
        and last_page_rows == page_size
        and total_rows >= LEGACY_LIMIT
        and total_rows % page_size == 0
    )


def page_size_of(root: ET.Element) -> int:
    count = root.get("count", "")
    return int(count) if count.isdigit() else DEFAULT_PAGE


@dataclass
class PagingPlan:
    """How to read a query Dataverse would page by page number: the rewritten FetchXML, the
    sort to re-apply after reading and the TOP to apply after that sort."""

    fetchxml: str
    sort: list[SortKey]
    top: int | None = None
    label_sorted: set[str] = field(default_factory=set)  # SortKey.column values
    distinct: bool = False  # de-duplicate the rows locally before sorting

    @property
    def warning(self) -> str:
        text = (
            "the sort on a linked table is applied after reading, so Dataverse can page past "
            f"{LEGACY_LIMIT:,} rows"
        )
        if self.distinct:
            text += "; DISTINCT is applied after reading too, so duplicate rows are read first"
        if self.top is not None:
            text += (
                f"; TOP {self.top:,} is applied after that sort, so every matching row is read "
                "first (add filters to read fewer)"
            )
        return text

    def values(self, rec: dict[str, Any]) -> list[Any]:
        return [sort_value(rec, k, k.column in self.label_sorted) for k in self.sort]


def plan_paging(
    fetchxml: str, lookup: Callable[[str], EntityMeta | None], top: int | None = None
) -> PagingPlan | None:
    """A cookie-pageable rewrite of `fetchxml`, or None when Dataverse pages it fine as is.

    A query whose TOP legacy paging can reach is left alone: the server sorts it correctly.
    `lookup` resolves an entity's metadata by logical name (None when unknown); `top` is the
    query's TOP when it is applied while paging rather than written in the FetchXML."""
    root = ET.fromstring(fetchxml)
    if not needs_rewrite(root):
        return None
    label_sorted = _LOOKUPS if root.get("useraworderby") == "true" else _LOOKUPS | _CHOICES
    top_text = root.get("top", "")
    if top is None and top_text.isdigit():
        top = int(top_text)
    if top is not None and top <= LEGACY_LIMIT:
        return None
    entity = root.find("entity")
    root_meta = lookup(entity.get("name", "")) if entity is not None else None
    if root_meta is None:
        return None
    root.attrib.pop("top", None)
    distinct = root.attrib.pop("distinct", "false").lower() == "true"
    keys = make_cookie_pageable(root, root_meta.primary_id_attribute)
    assert entity is not None
    entities: dict[str | None, str] = {None: root_meta.logical_name}
    for link in entity.iter("link-entity"):
        entities[link.get("alias")] = link.get("name", "")
    labels: set[str] = set()
    for key in keys:
        name = entities.get(key.alias)
        meta = lookup(name) if name else None
        attr = meta.attribute(key.attribute) if meta is not None else None
        if attr is not None and attr.attribute_type in label_sorted:
            labels.add(key.column)
    return PagingPlan(ET.tostring(root, encoding="unicode"), keys, top, labels, distinct)


def sort_value(rec: dict[str, Any], key: SortKey, label: bool = False) -> Any:
    """The value a Web API record holds for a sort key (its label for label-sorted columns)."""
    names = [key.column] if key.alias else [key.attribute, f"_{key.attribute}_value"]
    for name in names:
        if name in rec:
            if label and rec.get(name + FORMATTED) is not None:
                return rec[name + FORMATTED]
            return rec[name]
    return None


def order_key(value: Any) -> tuple[Any, ...]:
    """Dataverse order for one value: nulls first, text regardless of case."""
    if value is None:
        return (0,)
    if isinstance(value, bool | int | float):
        return (1, value)
    if isinstance(value, str):
        return (2, value.casefold())
    return (3, str(value))


def distinct_key(values: list[Any]) -> tuple[Any, ...]:
    """What DISTINCT compares: text regardless of case (Dataverse's collation)."""
    out: list[Any] = []
    for v in values:
        if isinstance(v, str):
            v = v.casefold()
        elif isinstance(v, list | dict):
            v = repr(v)
        out.append(v)
    return tuple(out)


class SeenRows:
    """DISTINCT applied while reading: `first(values)` is True the first time it sees them."""

    def __init__(self) -> None:
        self._seen: set[tuple[Any, ...]] = set()

    def first(self, values: list[Any]) -> bool:
        key = distinct_key(values)
        if key in self._seen:
            return False
        self._seen.add(key)
        return True


def sort_rows(rows: list[tuple[list[Any], Any]], keys: list[SortKey]) -> None:
    """Sort (sort values, row) pairs in place by `keys`, the way Dataverse orders them."""
    for i in range(len(keys) - 1, -1, -1):
        rows.sort(key=lambda r, i=i: order_key(r[0][i]), reverse=keys[i].descending)
