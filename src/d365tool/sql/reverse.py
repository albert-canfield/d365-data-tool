"""FetchXML → T-SQL (pure: no I/O), covering what `translate` emits."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass

from d365tool.metadata.models import AttributeMeta, EntityMeta, MetadataProvider
from d365tool.sql.binder import CHOICE_TYPES
from d365tool.sql.errors import SqlParseError, UnsupportedSqlError
from d365tool.sql.values import INT_TYPES, NUMBER_TYPES, OPTION_TYPES

_UNQUOTED = INT_TYPES | NUMBER_TYPES | OPTION_TYPES | {"Boolean"}
_COMPARE = {"eq": "=", "ne": "<>", "neq": "<>", "gt": ">", "ge": ">=", "lt": "<", "le": "<="}
_AGG = {"sum": "SUM", "avg": "AVG", "min": "MIN", "max": "MAX"}


@dataclass
class FetchXmlSql:
    sql: str
    page_size: int | None  # the fetch `count`, which T-SQL has no syntax for


def fetchxml_to_sql(xml: str, metadata: MetadataProvider) -> str:
    """T-SQL SELECT equivalent to a FetchXML query."""
    return fetchxml_to_query(xml, metadata).sql


def fetchxml_entities(xml: str) -> list[str]:
    """Entity logical names a FetchXML query reads (for loading metadata first)."""
    root = _parse(xml)
    return sorted({el.get("name", "").lower() for el in root.iter() if el.tag in _NODES} - {""})


_NODES = ("entity", "link-entity")


def _parse(xml: str) -> ET.Element:
    try:
        root = ET.fromstring(xml.strip())
    except ET.ParseError as e:
        raise SqlParseError(f"Could not parse FetchXML: {e}") from None
    if root.tag != "fetch":
        raise SqlParseError("FetchXML must have a <fetch> root element")
    return root


def fetchxml_to_query(xml: str, metadata: MetadataProvider) -> FetchXmlSql:
    root = _parse(xml)
    entity = root.find("entity")
    if entity is None:
        raise SqlParseError("FetchXML has no <entity> element")
    return _Writer(metadata, root, entity).build()


@dataclass
class _Node:
    el: ET.Element
    meta: EntityMeta
    name: str  # SQL name (alias)


class _Writer:
    def __init__(self, metadata: MetadataProvider, fetch: ET.Element, entity: ET.Element):
        self.metadata = metadata
        self.fetch = fetch
        self.aggregate = fetch.get("aggregate", "").lower() == "true"
        root_meta = self._meta(entity)
        self.root = _Node(entity, root_meta, root_meta.logical_name)
        self.nodes: dict[str, _Node] = {}
        self.by_element: dict[int, _Node] = {}
        self.qualify = entity.find(".//link-entity") is not None
        self.select: list[str] = []
        self.joins: list[str] = []
        self.where: list[str] = []
        self.group: list[str] = []
        self.root_orders: list[str] = []
        self.link_orders: list[str] = []
        self.counter = 0

    def _meta(self, el: ET.Element) -> EntityMeta:
        name = el.get("name")
        if not name:
            raise SqlParseError(f"<{el.tag}> needs a name")
        return self.metadata.get_entity(name)

    def build(self) -> FetchXmlSql:
        for el in self.root.el.iter("link-entity"):
            meta = self._meta(el)
            alias = el.get("alias")
            if not alias:
                self.counter += 1
                alias = f"{meta.logical_name}{self.counter}"
            node = _Node(el, meta, alias.lower())
            self.nodes[node.name] = node
            self.by_element[id(el)] = node
        self._entity(self.root)
        parts = ["SELECT"]
        if self.fetch.get("distinct", "").lower() == "true" and not self.aggregate:
            parts.append("DISTINCT")
        top = self.fetch.get("top")
        if top:
            parts.append(f"TOP {int(top)}")
        parts.append(
            ", ".join(self.select) or f"{self._col(self.root, self.root.meta.primary_id_attribute)}"
        )
        parts.append(f"FROM {self.root.meta.logical_name}")
        parts += self.joins
        if self.where:
            parts.append("WHERE " + " AND ".join(self.where))
        if self.group:
            parts.append("GROUP BY " + ", ".join(self.group))
        orders = self.root_orders + self.link_orders
        if orders:
            parts.append("ORDER BY " + ", ".join(orders))
        count = self.fetch.get("count")
        return FetchXmlSql(" ".join(parts), int(count) if count and not top else None)

    def _col(self, node: _Node, attr: str) -> str:
        return f"{node.name}.{attr}" if self.qualify else attr

    def _entity(self, node: _Node) -> None:
        el = node.el
        if el.find("all-attributes") is not None:
            self.select.append(f"{node.name}.*" if self.qualify else "*")
        for a in el.findall("attribute"):
            self._attribute(node, a)
        orders = self.root_orders if node is self.root else self.link_orders
        for o in el.findall("order"):
            orders.append(self._order(node, o))
        filt = el.find("filter")
        if filt is not None:
            text = self._filter(node, filt)
            if text:
                self.where.append(text)
        for link in el.findall("link-entity"):
            self._link(node, link)

    def _attribute(self, node: _Node, a: ET.Element) -> None:
        name = (a.get("name") or "").lower()
        alias = a.get("alias")
        col = self._col(node, name)
        agg = (a.get("aggregate") or "").lower()
        if a.get("groupby", "").lower() == "true":
            self.group.append(col)
            if a.get("dategrouping"):
                raise UnsupportedSqlError("FetchXML dategrouping has no SQL equivalent here")
            self.select.append(f"{col} AS {alias}" if alias else col)
            return
        if agg:
            distinct = a.get("distinct", "").lower() == "true"
            if agg == "count":
                expr = "COUNT(*)"
            elif agg == "countcolumn":
                expr = f"COUNT({'DISTINCT ' if distinct else ''}{col})"
            elif agg in _AGG:
                expr = f"{_AGG[agg]}({col})"
            else:
                raise UnsupportedSqlError(f"Unsupported aggregate '{agg}'")
            self.select.append(f"{expr} AS {alias}" if alias else expr)
            return
        self.select.append(f"{col} AS {alias}" if alias and alias != name else col)

    def _order(self, node: _Node, o: ET.Element) -> str:
        desc = " DESC" if o.get("descending", "").lower() == "true" else ""
        if o.get("alias"):
            return o.get("alias", "") + desc
        target = node
        if o.get("entityname"):
            target = self._named(o.get("entityname", ""))
        name = (o.get("attribute") or "").lower()
        attr = target.meta.attribute(name)
        raw = self.fetch.get("useraworderby", "").lower() in ("true", "1")
        if attr is not None and attr.attribute_type in CHOICE_TYPES and not raw:
            name += "name"  # Dataverse sorts choices on their labels
        return self._col(target, name) + desc

    def _named(self, name: str) -> _Node:
        node = self.nodes.get(name.lower())
        if node is None:
            raise SqlParseError(f"Unknown entityname '{name}' in FetchXML")
        return node

    def _link(self, parent: _Node, el: ET.Element) -> None:
        node = self.by_element[id(el)]
        meta = node.meta
        link_type = (el.get("link-type") or "inner").lower()
        if link_type not in ("inner", "outer"):
            raise UnsupportedSqlError(f"link-type '{link_type}' has no SQL equivalent here")
        on = f"{node.name}.{el.get('from', '').lower()} = {parent.name}.{el.get('to', '').lower()}"
        filt = el.find("filter")
        extra = self._filter(node, filt) if filt is not None else ""
        if extra and link_type == "outer":
            on += f" AND {_paren(extra)}"
        elif extra:
            self.where.append(_paren(extra))
        join = "LEFT JOIN" if link_type == "outer" else "JOIN"
        self.joins.append(f"{join} {meta.logical_name} AS {node.name} ON {on}")
        self._entity_children(node)

    def _entity_children(self, node: _Node) -> None:
        for a in node.el.findall("attribute"):
            self._attribute(node, a)
        if node.el.find("all-attributes") is not None:
            self.select.append(f"{node.name}.*")
        for o in node.el.findall("order"):
            self.link_orders.append(self._order(node, o))
        for link in node.el.findall("link-entity"):
            self._link(node, link)

    def _filter(self, owner: _Node, el: ET.Element) -> str:
        kind = (el.get("type") or "and").lower()
        parts = []
        for child in el:
            if child.tag == "condition":
                parts.append(self._condition(owner, child))
            elif child.tag == "filter":
                text = self._filter(owner, child)
                if text:
                    parts.append(_paren(text))
        if not parts:
            return ""
        return (" OR " if kind == "or" else " AND ").join(parts)

    def _condition(self, owner: _Node, c: ET.Element) -> str:
        node = self._named(c.get("entityname", "")) if c.get("entityname") else owner
        name = (c.get("attribute") or "").lower()
        attr = node.meta.attribute(name)
        if attr is None:
            raise SqlParseError(f"Unknown attribute '{name}' on {node.meta.logical_name}")
        col = self._col(node, name) if self.qualify or node is not self.root else name
        op = (c.get("operator") or "").lower()
        values = [v.text or "" for v in c.findall("value")]
        single = c.get("value")
        if c.get("valueof"):
            if op not in _COMPARE:
                raise UnsupportedSqlError(f"valueof with operator '{op}' is not supported")
            other = c.get("valueof", "").lower()
            if "." in other:
                a, b = other.split(".", 1)
                other_col = f"{a}.{b}"
            else:
                other_col = self._col(node, other)
            return f"{col} {_COMPARE[op]} {other_col}"
        if op in _COMPARE:
            return (
                f"{col} {_COMPARE[op]} {_lit(attr, single if single is not None else _one(values))}"
            )
        match op:
            case "like" | "not-like":
                kw = "NOT LIKE" if op == "not-like" else "LIKE"
                return f"{col} {kw} {_quote(single or _one(values))}"
            case "begins-with" | "not-begin-with":
                kw = "NOT LIKE" if op.startswith("not") else "LIKE"
                return f"{col} {kw} {_quote((single or _one(values)) + '%')}"
            case "ends-with" | "not-end-with":
                kw = "NOT LIKE" if op.startswith("not") else "LIKE"
                return f"{col} {kw} {_quote('%' + (single or _one(values)))}"
            case "in" | "not-in":
                vals = values or ([single] if single is not None else [])
                kw = "NOT IN" if op == "not-in" else "IN"
                return f"{col} {kw} ({', '.join(_lit(attr, v) for v in vals)})"
            case "between" | "not-between":
                if len(values) != 2:
                    raise SqlParseError(f"'{op}' needs two <value> elements")
                kw = "NOT BETWEEN" if op == "not-between" else "BETWEEN"
                return f"{col} {kw} {_lit(attr, values[0])} AND {_lit(attr, values[1])}"
            case "null":
                return f"{col} IS NULL"
            case "not-null":
                return f"{col} IS NOT NULL"
        raise UnsupportedSqlError(f"FetchXML operator '{op}' has no SQL equivalent here")


def _one(values: list[str]) -> str:
    if len(values) != 1:
        raise SqlParseError("Condition needs exactly one value")
    return values[0]


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _lit(attr: AttributeMeta, text: str) -> str:
    if attr.attribute_type in _UNQUOTED:
        try:
            float(text)
            return text
        except ValueError:
            pass
    return _quote(text)


def _paren(text: str) -> str:
    return f"({text})" if " OR " in text or " AND " in text else text
