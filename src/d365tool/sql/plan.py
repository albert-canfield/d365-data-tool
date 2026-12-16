"""Query plan: the bound, back-end-neutral form of a SELECT, plus the public result types."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass, field

from d365tool.metadata.models import AttributeMeta, EntityMeta, RelationshipMeta
from d365tool.sql.values import Value

# Web API annotation holding a column's display text (choice label, lookup record name).
FORMATTED = "@OData.Community.Display.V1.FormattedValue"


@dataclass(eq=False)
class Condition:
    node: EntityNode
    attribute: AttributeMeta
    operator: str  # FetchXML operator: eq, ne, lt, le, gt, ge, like, not-like, in, ...
    values: list[Value] = field(default_factory=list)
    value_of: str | None = None  # compare with another attribute of the same entity


@dataclass(eq=False)
class Filter:
    type: str  # "and" | "or"
    items: list[Condition | Filter] = field(default_factory=list)


@dataclass(eq=False)
class LinkFilter:
    """A link-entity inside a filter (`any` / `not any`): EXISTS / NOT EXISTS on a related
    table. `node.parent` is the entity the link correlates with; `node.filter_items` hold the
    conditions on the related rows."""

    node: EntityNode


Predicate = Condition | Filter | LinkFilter


def iter_conditions(pred: Predicate) -> Iterator[Condition]:
    """Conditions on the query's own tables (not those inside a link-entity filter)."""
    if isinstance(pred, Condition):
        yield pred
    elif isinstance(pred, Filter):
        for item in pred.items:
            yield from iter_conditions(item)


def iter_links(pred: Predicate) -> Iterator[LinkFilter]:
    """Link-entity filters directly in `pred` (not nested inside another link filter)."""
    if isinstance(pred, LinkFilter):
        yield pred
    elif isinstance(pred, Filter):
        for item in pred.items:
            yield from iter_links(item)


def predicate_nodes(pred: Predicate) -> list[EntityNode]:
    """The query's tables a predicate refers to (a link filter refers to its parent)."""
    out: dict[int, EntityNode] = {id(c.node): c.node for c in iter_conditions(pred)}
    for link in iter_links(pred):
        parent = link.node.parent
        if parent is not None:
            out[id(parent)] = parent
    return list(out.values())


@dataclass
class FetchAttribute:
    name: str
    alias: str | None = None
    aggregate: str | None = None  # count, countcolumn, sum, avg, min, max
    groupby: bool = False
    distinct: bool = False
    dategrouping: str | None = None  # day, month, year (grouped in UTC)


@dataclass
class Order:
    attribute: str | None = None
    alias: str | None = None
    descending: bool = False
    entityname: str | None = None


@dataclass(eq=False)
class EntityNode:
    meta: EntityMeta
    sql_name: str  # how SQL refers to it (table alias or table name)
    alias: str | None = None  # FetchXML link-entity alias; None for the root
    parent: EntityNode | None = None
    link_type: str | None = None  # inner | outer; any | not any inside a filter
    from_attr: str | None = None  # attribute on this (linked) entity
    to_attr: str | None = None  # attribute on the parent entity
    relationship: RelationshipMeta | None = None
    many_to_one: bool = False  # parent holds the lookup, this side is the "one"
    on_filter: bool = False  # filter_items include extra ON predicates
    all_attributes: bool = False
    attributes: list[FetchAttribute] = field(default_factory=list)
    filter_items: list[Predicate] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    children: list[EntityNode] = field(default_factory=list)

    @property
    def is_root(self) -> bool:
        return self.parent is None

    def chain(self) -> list[EntityNode]:
        """Link nodes from just below the root down to this node."""
        out: list[EntityNode] = []
        node: EntityNode | None = self
        while node is not None and node.parent is not None:
            out.append(node)
            node = node.parent
        return out[::-1]

    def add_attribute(self, name: str) -> None:
        if not any(a.name == name and a.aggregate is None for a in self.attributes):
            self.attributes.append(FetchAttribute(name))

    def walk(self) -> Iterator[EntityNode]:
        yield self
        for child in self.children:
            yield from child.walk()


@dataclass(eq=False)
class OutputItem:
    """Internal: one output column with its bound source."""

    name: str
    node: EntityNode
    attribute: AttributeMeta | None
    aggregate: str | None = None
    fetch_alias: str | None = None
    label: bool = False  # the display text of `attribute` (a `<column>name` column)


@dataclass
class QueryPlan:
    root: EntityNode
    filter_items: list[Predicate] = field(default_factory=list)
    outputs: list[OutputItem] = field(default_factory=list)
    top: int | None = None
    distinct: bool = False
    aggregate: bool = False
    page_size: int | None = None
    # ORDER BY in SQL sequence: (node, attribute, descending) or (None, alias, descending)
    sql_orders: list[tuple[EntityNode | None, str, bool]] = field(default_factory=list)
    # Dataverse sorts choice columns on their labels: `raw_order` (useraworderby) sorts
    # them on their values, as SQL does; `label_order` marks a sort on a `<column>name`.
    raw_order: bool = False
    label_order: bool = False


@dataclass
class OutputColumn:
    """Maps one SQL output column to where its value appears in Web API results."""

    name: str
    entity: str  # logical name of the source entity
    entity_alias: str | None  # FetchXML link-entity alias; None for the root entity
    attribute: str | None  # logical name; None for COUNT(*)
    attribute_type: str | None
    fetch_key: str  # JSON key in FetchXML results (e.g. fullname, _ownerid_value, a.name)
    odata_path: list[str] | None = None  # JSON path in OData results
    aggregate: str | None = None

    @property
    def source(self) -> str:
        base = f"{self.entity_alias or self.entity}.{self.attribute or '*'}"
        return f"{self.aggregate}({base})" if self.aggregate else base


@dataclass
class TranslatedQuery:
    entity: str
    entity_set: str
    fetchxml: str
    odata: str | None
    columns: list[OutputColumn]
    warnings: list[str] = field(default_factory=list)
    odata_params: dict[str, str] | None = None
    odata_unavailable: str | None = None  # why odata is None
    top: int | None = None
    page_size: int | None = None
    aggregate: bool = False
    distinct: bool = False
    local_remainder: LocalRemainder | None = None
    # fetchxml: the server runs everything; fetchxml+sqlite: server scans, then SQLite;
    # sqlite: no table is read (constant expressions only).
    backend: str = "fetchxml"

    def pretty_fetchxml(self) -> str:
        return pretty_xml(self.fetchxml)


def pretty_xml(xml: str) -> str:
    element = ET.fromstring(xml)
    ET.indent(element, space="  ")
    return ET.tostring(element, encoding="unicode")


@dataclass
class ServerScan:
    """One FetchXML query whose rows are loaded into a local SQLite table."""

    table: str  # SQLite table name
    source: str  # what it reads, e.g. "contact AS c JOIN account AS a"
    query: TranslatedQuery
    columns: list[str]  # SQLite column names, aligned with query.columns
    aggregate: bool = False  # grouped on the server (may hit the 50,000 record limit)


@dataclass
class LocalRemainder:
    """The part of a query finished locally in SQLite after the server scans."""

    sql: str  # SQLite dialect, run against the scan tables
    tsql: str  # the same step written as T-SQL, for display
    scans: list[ServerScan]
    reason: str  # why the query could not run entirely on the server
