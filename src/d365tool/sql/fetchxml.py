"""Render a QueryPlan as FetchXML."""

from __future__ import annotations

import xml.etree.ElementTree as ET

from d365tool.sql.binder import FETCH_TOP_LIMIT
from d365tool.sql.plan import Condition, EntityNode, Filter, LinkFilter, Predicate, QueryPlan


def render_fetchxml(plan: QueryPlan) -> str:
    fetch = ET.Element("fetch")
    if plan.top is not None and plan.top <= FETCH_TOP_LIMIT:
        fetch.set("top", str(plan.top))
    elif plan.page_size and not plan.aggregate:
        fetch.set("count", str(plan.page_size))
    if plan.distinct:
        fetch.set("distinct", "true")
    if plan.aggregate:
        fetch.set("aggregate", "true")
    if plan.raw_order:
        fetch.set("useraworderby", "true")
    _entity(fetch, plan.root, plan.filter_items)
    return ET.tostring(fetch, encoding="unicode")


def _entity(parent: ET.Element, node: EntityNode, root_filter: list[Predicate]) -> None:
    if node.is_root:
        el = ET.SubElement(parent, "entity", name=node.meta.logical_name)
    else:
        el = ET.SubElement(parent, "link-entity", name=node.meta.logical_name)
        el.set("from", node.from_attr or "")
        el.set("to", node.to_attr or "")
        el.set("link-type", node.link_type or "inner")
        if node.alias:
            el.set("alias", node.alias)
    if node.all_attributes:
        ET.SubElement(el, "all-attributes")
    for attr in node.attributes:
        if node.all_attributes and attr.aggregate is None and not attr.groupby:
            continue
        a = ET.SubElement(el, "attribute", name=attr.name)
        if attr.alias:
            a.set("alias", attr.alias)
        if attr.groupby:
            a.set("groupby", "true")
        if attr.aggregate:
            a.set("aggregate", attr.aggregate)
        if attr.distinct:
            a.set("distinct", "true")
        if attr.dategrouping:
            a.set("dategrouping", attr.dategrouping)
            a.set("usertimezone", "false")
    for order in node.orders:
        o = ET.SubElement(el, "order")
        if order.entityname:
            o.set("entityname", order.entityname)
        if order.alias:
            o.set("alias", order.alias)
        else:
            o.set("attribute", order.attribute or "")
        if order.descending:
            o.set("descending", "true")
    items = root_filter if node.is_root else node.filter_items
    if node.is_root:
        items = node.filter_items + items
    if len(items) == 1 and isinstance(items[0], Filter):
        _filter(el, items[0].type, items[0].items, node)
    elif items:
        _filter(el, "and", items, node)
    for child in node.children:
        _entity(el, child, [])


def _filter(parent: ET.Element, kind: str, items: list[Predicate], owner: EntityNode) -> None:
    el = ET.SubElement(parent, "filter")
    if kind != "and":
        el.set("type", kind)
    for item in items:
        if isinstance(item, Condition):
            _condition(el, item, owner)
        elif isinstance(item, LinkFilter):
            _entity(el, item.node, [])
        else:
            _filter(el, item.type, item.items, owner)


def _condition(parent: ET.Element, cond: Condition, owner: EntityNode) -> None:
    el = ET.SubElement(parent, "condition")
    if cond.node is not owner:
        el.set("entityname", cond.node.alias or "")
    el.set("attribute", cond.attribute.logical_name)
    el.set("operator", cond.operator)
    if cond.value_of:
        el.set("valueof", cond.value_of)
    elif cond.operator in ("in", "not-in", "between", "not-between"):
        for value in cond.values:
            ET.SubElement(el, "value").text = value.fetch_text
    elif cond.values:
        el.set("value", cond.values[0].fetch_text)
