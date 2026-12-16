"""Reading FetchXML past Dataverse's legacy paging limit.

Dataverse pages with a paging cookie, except when a query sorts on a linked table (an
`<order>` inside a `<link-entity>`, an `<order entityname=...>`, or `useraworderby`). Those
queries fall back to page numbers, which stop at 50,000 records *without* saying there are
more. Two defences:

- `make_cookie_pageable` rewrites such a query to sort on the root table's primary id (cookie
  paging, no limit) and returns the original sort so the caller can re-apply it locally;
- `stopped_at_legacy_limit` recognises a read that ended exactly at the limit, so callers fail
  loudly instead of returning a silently truncated result.

https://learn.microsoft.com/power-apps/developer/data-platform/fetchxml/page-results
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass

LEGACY_LIMIT = 50_000
DEFAULT_PAGE = 5_000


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
    for link in entity.iter("link-entity"):
        if not link.get("alias"):
            link.set("alias", link.get("name", ""))
        take(link, link.get("alias"))
    by_alias = {link.get("alias"): link for link in entity.iter("link-entity")}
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
