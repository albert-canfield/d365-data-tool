from __future__ import annotations

from d365tool.metadata.models import MetadataProvider
from d365tool.sql.binder import FETCH_TOP_LIMIT, Binder, parse_select
from d365tool.sql.errors import UnsupportedSqlError
from d365tool.sql.fetchxml import render_fetchxml
from d365tool.sql.local import plan_local
from d365tool.sql.odata import NotExpressible, node_path, odata_name, render_odata
from d365tool.sql.plan import FORMATTED, OutputColumn, QueryPlan, TranslatedQuery, pretty_xml

_URL_UNSAFE = {"%": "%25", "&": "%26", "#": "%23", "+": "%2B"}


def translate(
    sql: str,
    metadata: MetadataProvider,
    *,
    page_size: int | None = None,
    allow_local: bool = False,
    server_aggregates: bool = True,
) -> TranslatedQuery:
    """Translate one T-SQL SELECT into FetchXML and, when expressible, an OData URL.

    With `allow_local`, a query the server cannot run whole is split into FetchXML scans
    plus a SQLite remainder (`local_remainder`) instead of raising UnsupportedSqlError.
    `server_aggregates=False` evaluates GROUP BY / aggregates locally, for queries over the
    server's 50,000 record aggregate limit.
    """
    if page_size is not None and not 1 <= page_size <= FETCH_TOP_LIMIT:
        raise ValueError(f"page_size must be between 1 and {FETCH_TOP_LIMIT}")
    if not server_aggregates:
        return plan_local(
            sql,
            metadata,
            page_size=page_size,
            server_aggregates=False,
            reason="aggregates are evaluated locally",
        )
    try:
        return _translate_server(sql, metadata, page_size)
    except UnsupportedSqlError as e:
        if not allow_local:
            raise
        reason = str(e)
    return plan_local(sql, metadata, page_size=page_size, reason=reason)


def _translate_server(
    sql: str, metadata: MetadataProvider, page_size: int | None
) -> TranslatedQuery:
    warnings: list[str] = []
    plan = Binder(metadata, warnings).bind(parse_select(sql), page_size)
    if plan.top is not None and plan.top > FETCH_TOP_LIMIT:
        warnings.append(
            f"TOP {plan.top} is above the FetchXML limit of {FETCH_TOP_LIMIT}; "
            "the limit is applied while paging"
        )
    fetchxml = render_fetchxml(plan)

    odata = params = unavailable = None
    try:
        params, odata_warnings = render_odata(plan)
        warnings.extend(odata_warnings)
        query = "&".join(f"{k}={_encode(v)}" for k, v in params.items())
        odata = plan.root.meta.entity_set_name + (f"?{query}" if query else "")
    except NotExpressible as e:
        unavailable = str(e)

    return TranslatedQuery(
        entity=plan.root.meta.logical_name,
        entity_set=plan.root.meta.entity_set_name,
        fetchxml=fetchxml,
        odata=odata,
        columns=_columns(plan, odata is not None),
        warnings=warnings,
        odata_params=params,
        odata_unavailable=unavailable,
        top=plan.top,
        page_size=page_size,
        aggregate=plan.aggregate,
        distinct=plan.distinct,
    )


def _encode(value: str) -> str:
    return "".join(_URL_UNSAFE.get(ch, ch) for ch in value)


def _columns(plan: QueryPlan, with_odata: bool) -> list[OutputColumn]:
    columns: list[OutputColumn] = []
    seen: set[str] = set()
    for out in plan.outputs:
        node, attr = out.node, out.attribute
        name = out.name
        if name.lower() in seen and node.alias and attr is not None:
            name = f"{node.alias}.{attr.logical_name}"
        seen.add(name.lower())
        odata_path: list[str] | None = None
        if out.fetch_alias or attr is None:
            fetch_key = out.fetch_alias or ""
            if with_odata:
                grouped = out.aggregate is None and attr is not None
                odata_path = [odata_name(attr) if grouped else fetch_key]  # type: ignore[arg-type]
        elif node.is_root:
            fetch_key = odata_name(attr)
            odata_path = [fetch_key] if with_odata else None
        else:
            fetch_key = f"{node.alias}.{attr.logical_name}"
            odata_path = node_path(node) + [odata_name(attr)] if with_odata else None
        attribute = attr.logical_name if attr else None
        attribute_type = attr.attribute_type if attr else None
        if out.label and attr is not None:
            fetch_key += FORMATTED
            if odata_path:
                odata_path[-1] += FORMATTED
            attribute, attribute_type = f"{attr.logical_name}name", "String"
        columns.append(
            OutputColumn(
                name=name,
                entity=node.meta.logical_name,
                entity_alias=node.alias,
                attribute=attribute,
                attribute_type=attribute_type,
                fetch_key=fetch_key,
                odata_path=odata_path,
                aggregate=out.aggregate,
            )
        )
    return columns


def explain(
    sql: str,
    metadata: MetadataProvider,
    *,
    page_size: int | None = None,
    server_aggregates: bool = True,
) -> str:
    """Human-readable plan for `d365 query --explain`."""
    q = translate(
        sql, metadata, page_size=page_size, allow_local=True, server_aggregates=server_aggregates
    )
    return describe(q)


_BACKENDS = {
    "fetchxml": "FetchXML (the server runs the whole query)",
    "fetchxml+sqlite": "FetchXML scans + local SQLite",
    "sqlite": "local SQLite (no table is read)",
}


def describe(q: TranslatedQuery) -> str:
    lines = [f"Back end: {_BACKENDS.get(q.backend, q.backend)}"]
    lr = q.local_remainder
    if lr is not None and lr.reason:
        lines.append(f"Local because: {lr.reason}")
    if q.entity:
        lines.append(f"Entity: {q.entity} ({q.entity_set})")
    lines += ["", "FetchXML:"]
    if lr is None:
        lines += ["  " + line for line in q.pretty_fetchxml().splitlines()]
    elif not lr.scans:
        lines.append("  (none)")
    for scan in lr.scans if lr else []:
        kind = "aggregate scan" if scan.aggregate else "scan"
        lines.append(f"  -- {kind} {scan.table} <- {scan.source}")
        lines += ["  " + line for line in pretty_xml(scan.query.fetchxml).splitlines()]
    lines += ["", "OData:"]
    lines.append(f"  {q.odata}" if q.odata else f"  (not expressible: {q.odata_unavailable})")
    if lr is not None:
        lines += ["", "Local:", "  -- SQLite", f"  {lr.sql}", "  -- as T-SQL", f"  {lr.tsql}"]
    lines += ["", "Columns:"]
    if lr is None:
        lines += [f"  {c.name} <- {c.source}  [{c.fetch_key}]" for c in q.columns]
    else:
        lines += [f"  {c.name}" for c in q.columns]
    if q.warnings:
        lines += ["", "Warnings:"] + [f"  - {w}" for w in q.warnings]
    return "\n".join(lines)
