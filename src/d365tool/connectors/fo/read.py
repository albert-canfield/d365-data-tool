"""Finance & Operations reads with `$expand` (related records in the same request).

F&O data entities expose navigation properties for their relations, e.g.
`SalesOrderHeadersV2?$expand=SalesOrderLines($select=LineNumber,ItemNumber)`. Nested
`$select` is supported; nested `$top`/`$filter` on an expansion are not relied on.
https://learn.microsoft.com/dynamics365/fin-ops-core/dev-itpro/data-entities/odata#supported-features-from-the-odata-specification

Flattening reuses the Business Central reader's (`connectors.bc.read.flatten`): a
collection becomes the child table `<source>__<nav>` with `_parent_<key>` columns (or, with
`expand_mode: rows`, one row per child), a single-valued navigation becomes `<nav>_<field>`
columns on the parent row.
"""

from __future__ import annotations

from typing import Any

from d365tool.connectors.bc.read import CHILD_SEP, TableFn, _real_navs, expand_param, flatten
from d365tool.connectors.odatawrite import resolve_fields


def child_tables(sources: dict[str, Any]) -> dict[str, str]:
    """Child table name -> source name for fo sources that expand in table mode."""
    out = {}
    for name, src in sources.items():
        if getattr(src, "type", None) != "fo" or getattr(src, "expand_mode", "table") != "table":
            continue
        for nav in getattr(src, "expand", None) or {}:
            out[f"{name}{CHILD_SEP}{nav}"] = name
    return out


def uses_expand(src: Any) -> bool:
    return getattr(src, "type", None) == "fo" and bool(getattr(src, "expand", None))


async def read_source(
    client: Any,
    cache: Any,
    name: str,
    src: Any,
    info: dict[str, Any],
    add_table: TableFn | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    entity = await cache.get(src.entity)
    cols = [p.name for p in entity.properties]
    params: dict[str, Any] = {}
    if src.select:
        cols = list(resolve_fields(entity, src.select).values())
        params["$select"] = ",".join(cols)
    expand = _real_navs(entity, dict(src.expand))
    params["$expand"] = expand_param(expand)
    if src.filter:
        params["$filter"] = src.filter
    if src.orderby:
        params["$orderby"] = src.orderby
    if src.top is not None:
        params["$top"] = str(src.top)
    records: list[dict[str, Any]] = []
    pages = 0
    async for page in client.iter_pages(entity.name, params):
        pages += 1
        for rec in page:
            if src.top is not None and len(records) >= src.top:
                break
            records.append(rec)
        if src.top is not None and len(records) >= src.top:
            break
    out_cols, rows, children = flatten(records, cols, expand, entity.keys, src.expand_mode)
    for nav, (ccols, crows) in children.items():
        if add_table is not None:
            add_table(f"{name}{CHILD_SEP}{nav}", ccols, crows)
        info.setdefault("children", {})[nav] = len(crows)
    info.update(entity=entity.name, pages=pages)
    return out_cols, rows
