"""FetchXML → T-SQL (pure: no I/O).

Joins: inner → JOIN, outer → LEFT JOIN, matchfirstrowusingcrossapply → CROSS APPLY (TOP 1).
Filtering links (inside a filter or under an entity): any / not all / exists → EXISTS,
not any → NOT EXISTS, in → IN (subquery), all → EXISTS (related rows) AND NOT EXISTS
(related rows matching the filter), as Microsoft Learn documents each link type.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from d365tool.metadata.models import AttributeMeta, EntityMeta, MetadataProvider
from d365tool.sql.binder import CHOICE_TYPES
from d365tool.sql.errors import SqlParseError, UnsupportedSqlError
from d365tool.sql.values import INT_TYPES, NUMBER_TYPES, OPTION_TYPES

_UNQUOTED = INT_TYPES | NUMBER_TYPES | OPTION_TYPES | {"Boolean"}
_COMPARE = {"eq": "=", "ne": "<>", "neq": "<>", "gt": ">", "ge": ">=", "lt": "<", "le": "<="}
_AGG = {"sum": "SUM", "avg": "AVG", "min": "MIN", "max": "MAX"}
_JOINS = ("inner", "outer", "matchfirstrowusingcrossapply")
FILTER_LINKS = ("any", "not any", "all", "not all", "exists", "in")
LINK_TYPES = _JOINS + FILTER_LINKS
_DATE_PARTS = {
    "year": "YEAR({})",
    "month": "MONTH({})",
    "day": "DAY({})",
    "week": "DATEPART(week, {})",
    "quarter": "DATEPART(quarter, {})",
}


@dataclass
class FetchXmlSql:
    sql: str
    page_size: int | None  # the fetch `count`, which T-SQL has no syntax for
    warnings: list[str] = field(default_factory=list)  # where the SQL differs slightly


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


def link_type(el: ET.Element) -> str:
    return " ".join((el.get("link-type") or "inner").lower().split())


@dataclass
class _Node:
    el: ET.Element
    meta: EntityMeta
    name: str  # SQL name (alias)


@dataclass
class _Scope:
    """FROM additions and WHERE conjuncts of one SELECT (the query or a subquery)."""

    joins: list[str] = field(default_factory=list)
    where: list[str] = field(default_factory=list)
    main: bool = False


class _Writer:
    def __init__(self, metadata: MetadataProvider, fetch: ET.Element, entity: ET.Element):
        self.metadata = metadata
        self.fetch = fetch
        self.aggregate = fetch.get("aggregate", "").lower() == "true"
        root_meta = self._meta(entity)
        self.root = _Node(entity, root_meta, root_meta.logical_name)
        self.nodes: dict[str, _Node] = {}  # FetchXML alias (or name when unaliased) -> node
        self.by_element: dict[int, _Node] = {}
        self.qualify = entity.find(".//link-entity") is not None
        self.select: list[str] = []
        self.group: list[str] = []
        self.root_orders: list[str] = []
        self.link_orders: list[str] = []
        self.warnings: list[str] = []

    def _warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)

    def _meta(self, el: ET.Element) -> EntityMeta:
        name = el.get("name")
        if not name:
            raise SqlParseError(f"<{el.tag}> needs a name")
        return self.metadata.get_entity(name)

    def _name_links(self) -> None:
        used = {self.root.name}
        counter = 0
        for el in self.root.el.iter("link-entity"):
            meta = self._meta(el)
            alias = (el.get("alias") or "").lower()
            if not alias or alias in used:
                counter += 1
                alias = f"{meta.logical_name}{counter}"
                while alias in used:
                    counter += 1
                    alias = f"{meta.logical_name}{counter}"
            used.add(alias)
            node = _Node(el, meta, alias)
            self.by_element[id(el)] = node
            key = (el.get("alias") or el.get("name") or "").lower()
            self.nodes.setdefault(key, node)

    def build(self) -> FetchXmlSql:
        self._name_links()
        scope = _Scope(main=True)
        self._columns(self.root)
        self._body(scope, self.root, scope.where, self.root_orders)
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
        parts += scope.joins
        if scope.where:
            parts.append("WHERE " + _and(scope.where))
        if self.group:
            parts.append("GROUP BY " + ", ".join(self.group))
        orders = self.root_orders + self.link_orders
        if orders:
            parts.append("ORDER BY " + ", ".join(orders))
        count = self.fetch.get("count")
        return FetchXmlSql(
            " ".join(parts), int(count) if count and not top else None, self.warnings
        )

    def _col(self, node: _Node, attr: str) -> str:
        return f"{node.name}.{attr}" if self.qualify else attr

    def _columns(self, node: _Node) -> None:
        el = node.el
        is_root = node is self.root
        if is_root and el.find("all-attributes") is not None:
            self.select.append(f"{node.name}.*" if self.qualify else "*")
        for a in el.findall("attribute"):
            self._attribute(node, a)
        if not is_root and el.find("all-attributes") is not None:
            self.select.append(f"{node.name}.*")

    def _body(self, scope: _Scope, node: _Node, preds: list[str], orders: list[str]) -> None:
        """The node's sorts, filter and child links, into `scope` (`preds` takes the
        node's own conditions: WHERE, or the ON clause of an outer join)."""
        if scope.main:
            for o in node.el.findall("order"):
                orders.append(self._order(node, o))
        filt = node.el.find("filter")
        if filt is not None:
            text = self._filter(node, filt)
            if text:
                preds.append(text)
        for link in node.el.findall("link-entity"):
            lt = link_type(link)
            if lt in FILTER_LINKS:
                preds.append(self._semi(node, link))
            else:
                self._join(scope, node, link)

    def _attribute(self, node: _Node, a: ET.Element) -> None:
        name = (a.get("name") or "").lower()
        alias = a.get("alias")
        col = self._col(node, name)
        agg = (a.get("aggregate") or "").lower()
        if a.get("groupby", "").lower() == "true":
            dg = (a.get("dategrouping") or "").lower()
            if dg:
                if dg not in _DATE_PARTS:
                    raise UnsupportedSqlError(f"dategrouping '{dg}' has no SQL equivalent here")
                col = _DATE_PARTS[dg].format(col)
                if dg in ("week", "quarter"):
                    self._warn(
                        f"dategrouping '{dg}' follows the organisation's calendar settings; "
                        f"the SQL uses DATEPART({dg}, ...)"
                    )
                if (a.get("usertimezone") or "").lower() not in ("false", "0"):
                    self._warn(
                        "FetchXML groups dates in the user's time zone; the SQL groups the "
                        'stored UTC values (usertimezone="false" matches it)'
                    )
            self.group.append(col)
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

    def _on(self, parent: _Node, node: _Node) -> str:
        frm, to = (node.el.get("from") or "").lower(), (node.el.get("to") or "").lower()
        if not frm or not to:
            raise UnsupportedSqlError(
                f"link-entity {node.meta.logical_name} needs from and to for SQL"
            )
        return f"{node.name}.{frm} = {parent.name}.{to}"

    def _join(self, scope: _Scope, parent: _Node, el: ET.Element) -> None:
        node = self.by_element[id(el)]
        lt = link_type(el)
        if lt not in _JOINS:
            raise UnsupportedSqlError(f"link-type '{lt}' has no SQL equivalent here")
        on = self._on(parent, node)
        if scope.main:
            self._columns(node)
        index = len(scope.joins)
        scope.joins.append("")
        own: list[str] = []
        self._body(scope, node, own, self.link_orders)
        table = f"{node.meta.logical_name} AS {node.name}"
        if lt == "outer":
            on += "".join(f" AND {_paren(p)}" for p in own)
            scope.joins[index] = f"LEFT JOIN {table} ON {on}"
        elif lt == "inner":
            scope.where.extend(own)
            scope.joins[index] = f"JOIN {table} ON {on}"
        else:
            inner = " AND ".join([on] + [_paren(p) for p in own])
            scope.joins[index] = (
                f"CROSS APPLY (SELECT TOP 1 * FROM {table} WHERE {inner}) AS {node.name}"
            )

    def _semi(self, parent: _Node, el: ET.Element) -> str:
        """A filtering link (any, not any, all, not all, exists, in) as a SQL predicate."""
        node = self.by_element[id(el)]
        lt = link_type(el)
        if el.findall("attribute") or el.find("all-attributes") is not None:
            self._warn(f"link-type '{lt}' returns no columns; its <attribute> elements are ignored")
        on = self._on(parent, node)
        sub = _Scope()
        own: list[str] = []
        self._body(sub, node, own, [])
        sub.where = own + sub.where
        source = " ".join([f"{node.meta.logical_name} AS {node.name}"] + sub.joins)

        def exists(preds: list[str]) -> str:
            return f"EXISTS (SELECT 1 FROM {source} WHERE {_and([on] + preds)})"

        if lt == "in":
            frm = on.split(" = ", 1)
            where = f" WHERE {_and(sub.where)}" if sub.where else ""
            return f"{frm[1]} IN (SELECT {frm[0]} FROM {source}{where})"
        if lt == "not any":
            return "NOT " + exists(sub.where)
        if lt == "all":
            if not sub.where:
                raise UnsupportedSqlError("link-type 'all' needs a filter inside the link-entity")
            return f"({exists([])} AND NOT {exists(sub.where)})"
        return exists(sub.where)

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
            elif child.tag == "link-entity":
                lt = link_type(child)
                if lt not in FILTER_LINKS:
                    raise UnsupportedSqlError(
                        f"link-type '{lt}' inside a filter; use any, not any, all or not all"
                    )
                parts.append(self._semi(owner, child))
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
                other_col = f"{self._named(a).name}.{b}"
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


def _top_level(text: str, words: tuple[str, ...] = (" OR ", " AND ")) -> bool:
    """`text` has one of `words` outside parentheses and quotes."""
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
        elif depth == 0 and any(text.startswith(w, i) for w in words):
            return True
    return False


def _paren(text: str) -> str:
    return f"({text})" if _top_level(text) else text


def _and(parts: list[str]) -> str:
    if len(parts) == 1:
        return parts[0]
    return " AND ".join(f"({p})" if _top_level(p, (" OR ",)) else p for p in parts)
