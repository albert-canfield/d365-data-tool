"""Render a QueryPlan as a Dataverse Web API (OData) URL, when it is expressible."""

from __future__ import annotations

from d365tool.metadata.models import AttributeMeta
from d365tool.sql.plan import (
    Condition,
    EntityNode,
    Predicate,
    QueryPlan,
    iter_conditions,
    iter_links,
)


class NotExpressible(Exception):
    """The plan has no OData equivalent; the message says why."""


def odata_name(attr: AttributeMeta) -> str:
    return f"_{attr.logical_name}_value" if attr.is_lookup else attr.logical_name


def node_path(node: EntityNode) -> list[str]:
    return [n.relationship.referencing_navigation_property for n in node.chain()]  # type: ignore[union-attr,misc]


def render_odata(plan: QueryPlan) -> tuple[dict[str, str], list[str]]:
    """Return the query options (unencoded) and any warnings."""
    root = plan.root
    for node in root.walk():
        if node.is_root:
            continue
        if node.relationship is None or not node.many_to_one:
            raise NotExpressible(
                f"join to '{node.sql_name}' is not a many-to-one relationship in metadata"
            )
        if not node.relationship.referencing_navigation_property:
            raise NotExpressible(f"no navigation property known for join to '{node.sql_name}'")
        if node.link_type == "outer" and node.on_filter:
            raise NotExpressible("LEFT JOIN with extra ON conditions has no OData equivalent")

    predicates: list[Predicate] = list(plan.filter_items)
    for node in root.walk():
        predicates.extend(node.filter_items)
    if any(next(iter_links(p), None) is not None for p in predicates):
        raise NotExpressible(
            "EXISTS / IN subqueries (FetchXML link-type any) have no OData form here"
        )
    warnings: list[str] = []
    if any(v.naive_time for p in predicates for c in iter_conditions(p) for v in c.values):
        warnings.append(
            "OData compares date/time values without an offset as UTC; FetchXML uses the "
            "caller's time zone"
        )

    parts = [_predicate(p) for p in predicates]
    for node in root.walk():
        if node.link_type == "inner":
            parts.append(_inner_join_check(node))
    filter_text = " and ".join(_wrap(p, "and") for p in parts) if parts else ""

    if plan.aggregate or plan.distinct:
        return {"$apply": _apply(plan, filter_text)}, warnings

    params: dict[str, str] = {}
    if not root.all_attributes:
        names = [odata_name(_attr(root, a.name)) for a in root.attributes]
        params["$select"] = ",".join(names or [root.meta.primary_id_attribute])
    expands = [e for child in root.children if (e := _expand(child))]
    if expands:
        params["$expand"] = ",".join(expands)
    if filter_text:
        params["$filter"] = filter_text
    if plan.sql_orders:
        if plan.label_order:
            raise NotExpressible("OData sorts choice and lookup columns on their values")
        orders = []
        for node, name, desc in plan.sql_orders:
            if node is None or not node.is_root:
                raise NotExpressible("OData cannot order by columns of a joined table")
            orders.append(odata_name(_attr(node, name)) + (" desc" if desc else ""))
        params["$orderby"] = ",".join(orders)
    if plan.top is not None:
        params["$top"] = str(plan.top)
    return params, warnings


def _attr(node: EntityNode, name: str) -> AttributeMeta:
    attr = node.meta.attribute(name)
    assert attr is not None
    return attr


def _expand(node: EntityNode) -> str | None:
    nav = node.relationship.referencing_navigation_property  # type: ignore[union-attr]
    inner = []
    if not node.all_attributes:
        names = [odata_name(_attr(node, a.name)) for a in node.attributes]
        if names:
            inner.append("$select=" + ",".join(names))
    nested = [e for child in node.children if (e := _expand(child))]
    if nested:
        inner.append("$expand=" + ",".join(nested))
    if node.all_attributes:
        return nav + (f"({';'.join(inner)})" if inner else "")
    if not node.attributes and not nested:
        return None
    if not node.attributes:
        inner.insert(0, "$select=" + node.meta.primary_id_attribute)
    return f"{nav}({';'.join(inner)})"


def _inner_join_check(node: EntityNode) -> str:
    """INNER JOIN semantics on top of $expand (which is an outer join)."""
    lookup = node.parent.meta.attribute(node.to_attr or "") if node.parent else None
    if node.parent is not None and node.parent.is_root and lookup and len(lookup.targets) <= 1:
        return f"{odata_name(lookup)} ne null"
    return "/".join(node_path(node) + [node.meta.primary_id_attribute]) + " ne null"


def _apply(plan: QueryPlan, filter_text: str) -> str:
    root = plan.root
    if any(a.dategrouping for a in root.attributes):
        raise NotExpressible("grouping on part of a date has no OData $apply equivalent here")
    if root.children:
        raise NotExpressible("OData $apply cannot group or aggregate across joined tables")
    if plan.sql_orders:
        raise NotExpressible("ORDER BY with GROUP BY / DISTINCT is not supported by OData $apply")
    if plan.top is not None:
        raise NotExpressible("TOP with GROUP BY / DISTINCT is not supported by OData $apply")
    steps = [f"filter({filter_text})"] if filter_text else []
    if plan.distinct:
        if root.all_attributes:
            raise NotExpressible("SELECT DISTINCT * has no OData equivalent")
        groups = [odata_name(_attr(root, a.name)) for a in root.attributes]
        steps.append(f"groupby(({','.join(groups)}))")
        return "/".join(steps)
    groups, aggregates = [], []
    for a in root.attributes:
        attr = _attr(root, a.name)
        if a.groupby:
            groups.append(odata_name(attr))
        elif a.aggregate == "count":
            aggregates.append(f"$count as {a.alias}")
        elif a.aggregate == "countcolumn" and a.distinct:
            aggregates.append(f"{odata_name(attr)} with countdistinct as {a.alias}")
        elif a.aggregate == "countcolumn":
            raise NotExpressible("COUNT(column) has no OData $apply equivalent")
        else:
            func = "average" if a.aggregate == "avg" else a.aggregate
            aggregates.append(f"{odata_name(attr)} with {func} as {a.alias}")
    agg = f"aggregate({','.join(aggregates)})"
    steps.append(f"groupby(({','.join(groups)}),{agg})" if groups else agg)
    return "/".join(steps)


def _wrap(text: str, context: str) -> str:
    """Parenthesise an `or` expression used inside an `and`."""
    return f"({text})" if context == "and" and _top_level_or(text) else text


def _top_level_or(text: str) -> bool:
    depth, quoted = 0, False
    for i, ch in enumerate(text):
        if ch == "'":
            quoted = not quoted
        elif quoted:
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and text.startswith(" or ", i):
            return True
    return False


def _predicate(pred: Predicate) -> str:
    if isinstance(pred, Condition):
        return _condition(pred)
    parts = [_predicate(p) for p in pred.items]
    if pred.type == "and":
        return " and ".join(_wrap(p, "and") for p in parts)
    return " or ".join(parts)


def _condition(cond: Condition) -> str:
    path = "/".join(node_path(cond.node) + [odata_name(cond.attribute)])
    op = cond.operator
    if cond.value_of:
        other = cond.node.meta.attribute(cond.value_of)
        assert other is not None
        return f"{path} {op} " + "/".join(node_path(cond.node) + [odata_name(other)])
    vals = [v.odata for v in cond.values]
    match op:
        case "eq" | "ne" | "lt" | "le" | "gt" | "ge":
            return f"{path} {op} {vals[0]}"
        case "null":
            return f"{path} eq null"
        case "not-null":
            return f"{path} ne null"
        case "in":
            if len(vals) == 1:
                return f"{path} eq {vals[0]}"
            return "(" + " or ".join(f"{path} eq {v}" for v in vals) + ")"
        case "not-in":
            return " and ".join(f"{path} ne {v}" for v in vals)
        case "between":
            return f"{path} ge {vals[0]} and {path} le {vals[1]}"
        case "not-between":
            return f"({path} lt {vals[0]} or {path} gt {vals[1]})"
        case "like" | "not-like":
            return _like(path, cond.values[0].value, negate=op == "not-like")
    raise NotExpressible(f"operator {op} has no OData equivalent")


def _like(path: str, pattern: str, *, negate: bool) -> str:
    if "_" in pattern or "[" in pattern:
        raise NotExpressible(f"LIKE pattern {pattern!r} uses wildcards OData cannot express")
    core = pattern.strip("%")
    if "%" in core:
        raise NotExpressible(f"LIKE pattern {pattern!r} has an inner % wildcard")
    lit = "'" + core.replace("'", "''") + "'"
    starts, ends = pattern.startswith("%"), pattern.endswith("%")
    eq, ne = ("ne", "eq") if negate else ("eq", "ne")
    if not core:
        return f"{path} {ne} null" if starts or ends else f"{path} {eq} ''"
    if not starts and not ends:
        return f"{path} {eq} {lit}"
    func = "contains" if starts and ends else "startswith" if ends else "endswith"
    return ("not " if negate else "") + f"{func}({path},{lit})"
