"""Business Central reads beyond a plain entity set: published web services (`service`),
`$expand` with flattening, and the read-only replica (`Data-Access-Intent: ReadOnly`).

`$expand` fetches related records in the same request, e.g.
`salesOrders?$expand=salesOrderLines($select=sequence,quantity)`; nested `$select` keeps the
payload small.
https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/dynamics-rate-limits
https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/odata-client-performance

Flattening: a collection navigation becomes a child table `<source>__<nav>` (its rows plus
`_parent_<key>` columns), or with `expand_mode: rows` one output row per child (parent
columns repeated, child fields as `<nav>_<field>`). A single-valued navigation (e.g.
`customer`) always becomes `<nav>_<field>` columns on the parent row.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from d365tool.connectors.odatawrite import resolve_fields
from d365tool.metadata.odata import ODataEntity

TableFn = Callable[[str, list[str], list[dict[str, Any]]], None]
CHILD_SEP = "__"


def expand_param(expand: dict[str, list[str]]) -> str:
    """`$expand` value: `a,b($select=x,y)`."""
    parts = []
    for nav, fields in expand.items():
        parts.append(f"{nav}($select={','.join(fields)})" if fields else nav)
    return ",".join(parts)


def _fields(rec: dict[str, Any]) -> list[str]:
    return [k for k in rec if "@" not in k]


def _union(records: list[dict[str, Any]], wanted: list[str]) -> list[str]:
    if wanted:
        return list(wanted)
    seen: dict[str, None] = {}
    for r in records:
        for k in _fields(r):
            seen.setdefault(k, None)
    return list(seen)


def flatten(
    records: list[dict[str, Any]],
    cols: list[str],
    expand: dict[str, list[str]],
    keys: list[str],
    mode: str = "table",
) -> tuple[list[str], list[dict[str, Any]], dict[str, tuple[list[str], list[dict[str, Any]]]]]:
    """(parent columns, parent rows, {nav: (child columns, child rows)})."""
    many = {n for n in expand if any(isinstance(r.get(n), list) for r in records)}
    single = [n for n in expand if n not in many]
    single_cols = {
        n: _union([r[n] for r in records if isinstance(r.get(n), dict)], expand[n]) for n in single
    }
    child_cols = {
        n: _union([c for r in records for c in (r.get(n) or []) if isinstance(c, dict)], expand[n])
        for n in many
    }
    base_cols = list(cols) + [f"{n}_{f}" for n in single for f in single_cols[n]]

    def base(rec: dict[str, Any]) -> dict[str, Any]:
        row = {c: rec.get(c) for c in cols}
        for n in single:
            sub = rec.get(n) if isinstance(rec.get(n), dict) else {}
            for f in single_cols[n]:
                row[f"{n}_{f}"] = sub.get(f)
        return row

    if mode == "rows" and many:
        if len(many) > 1:
            raise ValueError("expand_mode rows takes one collection navigation")
        (nav,) = many
        out_cols = base_cols + [f"{nav}_{f}" for f in child_cols[nav]]
        rows = []
        for rec in records:
            b = base(rec)
            children = [c for c in rec.get(nav) or [] if isinstance(c, dict)]
            for c in children or [{}]:
                rows.append({**b, **{f"{nav}_{f}": c.get(f) for f in child_cols[nav]}})
        return out_cols, rows, {}
    parents = [base(r) for r in records]
    tables: dict[str, tuple[list[str], list[dict[str, Any]]]] = {}
    pk = [f"_parent_{k}" for k in keys]
    for n in sorted(many):
        rows = []
        for rec in records:
            link = {f"_parent_{k}": rec.get(k) for k in keys}
            for c in rec.get(n) or []:
                if isinstance(c, dict):
                    rows.append({**link, **{f: c.get(f) for f in child_cols[n]}})
        tables[n] = (pk + child_cols[n], rows)
    return base_cols, parents, tables


def child_tables(sources: dict[str, Any]) -> dict[str, str]:
    """Child table name -> source name for every bc source that expands collections in
    table mode (`<source>__<nav>`). Navigations named in `expand` may be single-valued;
    those simply never get a table."""
    out = {}
    for name, src in sources.items():
        if getattr(src, "type", None) != "bc" or getattr(src, "expand_mode", "table") != "table":
            continue
        for nav in getattr(src, "expand", None) or {}:
            out[f"{name}{CHILD_SEP}{nav}"] = name
    return out


def uses_bc_features(src: Any) -> bool:
    return getattr(src, "type", None) == "bc" and bool(
        getattr(src, "service", None)
        or getattr(src, "expand", None)
        or getattr(src, "read_scale_out", True) is False
    )


async def read_source(
    client: Any,
    cache: Any,
    name: str,
    src: Any,
    info: dict[str, Any],
    add_table: TableFn | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Read a bc source with `service` / `expand` / `read_scale_out`; child tables of
    `expand` go to `add_table` as `<name>__<nav>`."""
    from d365tool.connectors.bc.write import target

    reader, entity = await target(client, cache, src)
    scale_out = reader.read_scale_out
    reader.read_scale_out = getattr(src, "read_scale_out", True) is not False
    cols = [p.name for p in entity.properties]
    params: dict[str, Any] = {}
    if src.select:
        cols = list(resolve_fields(entity, src.select).values())
        params["$select"] = ",".join(cols)
    expand: dict[str, list[str]] = dict(getattr(src, "expand", None) or {})
    if expand:
        expand = _real_navs(entity, expand)
        params["$expand"] = expand_param(expand)
    if src.filter:
        params["$filter"] = src.filter
    if src.orderby:
        params["$orderby"] = src.orderby
    if src.top is not None:
        params["$top"] = str(src.top)
    records: list[dict[str, Any]] = []
    pages = 0
    try:
        async for page in reader.iter_pages(entity.name, params):
            pages += 1
            for rec in page:
                if src.top is not None and len(records) >= src.top:
                    break
                records.append(rec)
            if src.top is not None and len(records) >= src.top:
                break
    finally:
        reader.read_scale_out = scale_out
    out_cols, rows, children = flatten(
        records, cols, expand, entity.keys, getattr(src, "expand_mode", "table")
    )
    etags = [r.get("@odata.etag") for r in records]
    if len(rows) == len(records):
        for row, tag in zip(rows, etags, strict=True):
            row["_etag"] = tag
        out_cols = out_cols + ["_etag"]
    for nav, (ccols, crows) in children.items():
        if add_table is not None:
            add_table(f"{name}{CHILD_SEP}{nav}", ccols, crows)
        info.setdefault("children", {})[nav] = len(crows)
    info.update(entity=entity.name, pages=pages)
    if getattr(src, "service", None):
        info["service"] = entity.name
    return out_cols, rows


@dataclass
class SourcePage:
    columns: list[str]
    rows: list[dict[str, Any]]
    # Child tables of `$expand` collections in table mode: nav -> (columns, rows).
    children: dict[str, tuple[list[str], list[dict[str, Any]]]]
    next_link: str | None
    pages: int
    read: int  # records read so far (before flattening)


@dataclass
class SourcePlan:
    reader: Any
    entity: ODataEntity
    params: dict[str, Any]
    cols: list[str]
    expand: dict[str, list[str]]
    mode: str
    top: int | None
    etag: bool  # add `_etag` (Business Central)


async def plan_source(client: Any, cache: Any, src: Any) -> SourcePlan:
    """The request a bc / fo source makes (entity, query options, flattening)."""
    if getattr(src, "type", None) == "bc":
        from d365tool.connectors.bc.write import target

        reader, entity = await target(client, cache, src)
    else:
        reader, entity = client, await cache.get(src.entity)
    cols = [p.name for p in entity.properties]
    params: dict[str, Any] = {}
    if src.select:
        cols = list(resolve_fields(entity, src.select).values())
        params["$select"] = ",".join(cols)
    expand: dict[str, list[str]] = dict(getattr(src, "expand", None) or {})
    if expand:
        expand = _real_navs(entity, expand)
        params["$expand"] = expand_param(expand)
    if src.filter:
        params["$filter"] = src.filter
    if src.orderby:
        params["$orderby"] = src.orderby
    if src.top is not None:
        params["$top"] = str(src.top)
    return SourcePlan(
        reader,
        entity,
        params,
        cols,
        expand,
        getattr(src, "expand_mode", "table"),
        src.top,
        getattr(src, "type", None) == "bc",
    )


async def iter_source(
    plan: SourcePlan,
    *,
    next_link: str | None = None,
    read: int = 0,
    read_scale_out: bool | None = None,
) -> AsyncIterator[SourcePage]:
    """A bc / fo source page by page, each page flattened on its own (one page in memory).
    `next_link` and `read` (records already read) continue an earlier read."""
    reader = plan.reader
    scale_out = getattr(reader, "read_scale_out", None)
    if read_scale_out is not None:
        reader.read_scale_out = read_scale_out
    pages = 0
    try:
        if hasattr(reader, "iter_pages_from"):
            it: Any = reader.iter_pages_from(plan.entity.name, plan.params, next_link)
        else:
            it = ((p, None) async for p in reader.iter_pages(plan.entity.name, plan.params))
        async for page, nxt in it:
            pages += 1
            if plan.top is not None:
                page = page[: max(0, plan.top - read)]
            read += len(page)
            done = plan.top is not None and read >= plan.top
            out_cols, rows, children = flatten(
                page, plan.cols, plan.expand, plan.entity.keys, plan.mode
            )
            if plan.etag and len(rows) == len(page):
                for row, rec in zip(rows, page, strict=True):
                    row["_etag"] = rec.get("@odata.etag")
                out_cols = out_cols + ["_etag"]
            yield SourcePage(out_cols, rows, children, None if done else nxt, pages, read)
            if done:
                return
    finally:
        if read_scale_out is not None:
            reader.read_scale_out = scale_out


def _real_navs(entity: ODataEntity, expand: dict[str, list[str]]) -> dict[str, list[str]]:
    """Navigation names as the metadata spells them (when it lists them)."""
    if not entity.navigation:
        return expand
    lower = {n.lower(): n for n in entity.navigation}
    out = {}
    for nav, fields in expand.items():
        real = lower.get(nav.split("(")[0].lower())
        if real is None:
            raise ValueError(
                f"{entity.name} has no navigation '{nav}'; it has: {', '.join(entity.navigation)}"
            )
        out[real] = fields
    return out
