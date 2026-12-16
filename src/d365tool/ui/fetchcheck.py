"""FetchXML checks against metadata for the builder (pure: no I/O)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from d365tool.metadata.models import AttributeMeta, EntityMeta

TOP_LIMIT = 5000
AGGREGATES = ("count", "countcolumn", "sum", "avg", "min", "max")
DATE_GROUPINGS = ("day", "week", "month", "quarter", "year", "fiscal-period", "fiscal-year")
LINK_TYPES = (
    "inner", "outer", "any", "not any", "all", "not all", "exists", "in",
    "matchfirstrowusingcrossapply",
)  # fmt: skip
_KNOWN = {
    "fetch": {"entity", "order"},
    "entity": {"attribute", "all-attributes", "order", "filter", "link-entity"},
    "link-entity": {"attribute", "all-attributes", "order", "filter", "link-entity"},
    "filter": {"condition", "filter", "link-entity"},
    "condition": {"value"},
}
_GUID = re.compile(r"^\{?[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\}?$")


def type_group(attr: AttributeMeta) -> str:
    """The operator family of a column: string, number, date, option, multi, bool, lookup,
    id or any."""
    t = attr.attribute_type
    if t in ("String", "Memo", "EntityName"):
        return "string"
    if t in ("Integer", "BigInt", "Decimal", "Double", "Money"):
        return "number"
    if t == "DateTime":
        return "date"
    if t in ("Picklist", "State", "Status"):
        return "option"
    if t == "MultiSelectPicklist" or attr.attribute_type_name == "MultiSelectPicklistType":
        return "multi"
    if t == "Boolean":
        return "bool"
    if t in ("Lookup", "Customer", "Owner"):
        return "lookup"
    if t == "Uniqueidentifier":
        return "id"
    return "any"


@dataclass
class CheckResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def parse_fetch(xml: str) -> ET.Element:
    try:
        root = ET.fromstring(xml.strip())
    except ET.ParseError as e:
        raise ValueError(f"Not well-formed XML: {e}") from None
    if root.tag != "fetch":
        raise ValueError("The root element must be <fetch>")
    return root


def check_fetch(
    xml: str,
    metas: Mapping[str, EntityMeta],
    operators: Mapping[str, Mapping[str, Any]],
    unknown_entities: set[str] | None = None,
) -> CheckResult:
    """Errors and warnings for a FetchXML query; `metas` holds every entity it names."""
    res = CheckResult()
    try:
        root = parse_fetch(xml)
    except ValueError as e:
        res.errors.append(str(e))
        return res
    _Checker(res, metas, operators, unknown_entities or set()).run(root)
    return res


class _Checker:
    def __init__(
        self,
        res: CheckResult,
        metas: Mapping[str, EntityMeta],
        operators: Mapping[str, Mapping[str, Any]],
        unknown: set[str],
    ):
        self.res = res
        self.metas = {k.lower(): v for k, v in metas.items()}
        self.ops = operators
        self.unknown = {u.lower() for u in unknown}
        self.aliases: dict[str, EntityMeta | None] = {}
        self.aggregate = False
        self.attr_aliases: set[str] = set()

    def err(self, msg: str) -> None:
        if msg not in self.res.errors:
            self.res.errors.append(msg)

    def warn(self, msg: str) -> None:
        if msg not in self.res.warnings:
            self.res.warnings.append(msg)

    def run(self, root: ET.Element) -> None:
        self.aggregate = root.get("aggregate", "").lower() == "true"
        top, count, page = root.get("top"), root.get("count"), root.get("page")
        for key, val in (("top", top), ("count", count), ("page", page)):
            if val is not None and not (val.isdigit() and int(val) > 0):
                self.err(f"fetch {key}='{val}' must be a positive whole number")
            elif val is not None and key != "page" and int(val) > TOP_LIMIT:
                self.err(f"fetch {key} can be at most {TOP_LIMIT:,}")
        if top and (count or page):
            self.err("fetch top cannot be combined with count / page; use one or the other")
        for flag in ("distinct", "no-lock", "aggregate", "returntotalrecordcount"):
            v = root.get(flag)
            if v is not None and v.lower() not in ("true", "false", "1", "0"):
                self.err(f"fetch {flag}='{v}' must be true or false")
        entities = root.findall("entity")
        if len(entities) != 1:
            self.err("A fetch needs exactly one <entity>")
            return
        self._children(root, "fetch")
        ent = entities[0]
        meta = self._meta(ent)
        # Collect every link alias first: conditions may refer to aliases defined later.
        for link in ent.iter("link-entity"):
            alias = link.get("alias")
            if alias:
                key = alias.lower()
                if key in self.aliases:
                    self.err(f"Alias '{alias}' is used more than once")
                self.aliases[key] = self._meta(link, quiet=True)
        self._node(ent, meta, None, is_root=True)

    def _meta(self, el: ET.Element, quiet: bool = False) -> EntityMeta | None:
        name = (el.get("name") or "").lower()
        if not name:
            if not quiet:
                self.err(f"<{el.tag}> needs a name")
            return None
        meta = self.metas.get(name)
        if meta is None and not quiet:
            if name in self.unknown or not self.metas:
                self.err(f"Unknown table '{name}'")
            else:
                self.warn(f"No metadata for '{name}'; its columns were not checked")
        return meta

    def _children(self, el: ET.Element, tag: str) -> None:
        allowed = _KNOWN.get(tag, set())
        for child in el:
            if child.tag not in allowed:
                self.warn(f"<{child.tag}> inside <{tag}> is not checked (kept as written)")

    def _attr(self, meta: EntityMeta | None, name: str | None, where: str) -> AttributeMeta | None:
        if meta is None:
            return None
        if not name:
            self.err(f"{where}: no column name")
            return None
        attr = meta.attribute(name)
        if attr is None:
            self.err(f"{where}: '{meta.logical_name}' has no column '{name}'")
        return attr

    def _node(
        self, el: ET.Element, meta: EntityMeta | None, parent: EntityMeta | None, is_root: bool
    ) -> None:
        tag = el.tag
        self._children(el, tag)
        if not is_root:
            self._link(el, meta, parent)
        for a in el.findall("attribute"):
            self._attribute(a, meta)
        if self.aggregate and el.find("all-attributes") is not None:
            self.err("An aggregate query cannot use <all-attributes>")
        for o in el.findall("order"):
            self._order(o, meta)
        for f in el.findall("filter"):
            self._filter(f, meta, is_root)
        for link in el.findall("link-entity"):
            self._node(link, self._meta(link), meta, is_root=False)

    def _link(self, el: ET.Element, meta: EntityMeta | None, parent: EntityMeta | None) -> None:
        name = el.get("name") or "?"
        lt = (el.get("link-type") or "inner").lower()
        if lt not in LINK_TYPES:
            self.err(f"link-entity {name}: unknown link-type '{lt}'")
        frm, to = el.get("from"), el.get("to")
        if not frm or not to:
            self.warn(
                f"link-entity {name}: from and to are both needed unless a relationship is implied"
            )
        if frm:
            self._attr(meta, frm, f"link-entity {name} from")
        if to:
            self._attr(parent, to, f"link-entity {name} to")
        if el.get("intersect", "").lower() == "true" and el.findall("attribute"):
            self.warn(f"link-entity {name}: columns of an intersect table are rarely useful")

    def _attribute(self, a: ET.Element, meta: EntityMeta | None) -> None:
        name = a.get("name")
        attr = self._attr(meta, name, "attribute")
        alias = a.get("alias")
        agg = (a.get("aggregate") or "").lower()
        groupby = a.get("groupby", "").lower() == "true"
        if alias:
            if alias.lower() in self.attr_aliases:
                self.err(f"Column alias '{alias}' is used more than once")
            self.attr_aliases.add(alias.lower())
        if self.aggregate:
            if not agg and not groupby:
                self.err(f"attribute {name}: an aggregate query needs aggregate= or groupby")
            if not alias:
                self.err(f"attribute {name}: an aggregate query needs an alias on every column")
            if agg and agg not in AGGREGATES:
                self.err(f"attribute {name}: unknown aggregate '{agg}'")
            if agg in ("sum", "avg") and attr is not None and type_group(attr) != "number":
                self.err(f"attribute {name}: {agg} needs a number column")
            dg = a.get("dategrouping")
            if dg and dg not in DATE_GROUPINGS:
                self.err(f"attribute {name}: unknown dategrouping '{dg}'")
            if dg and attr is not None and type_group(attr) != "date":
                self.err(f"attribute {name}: dategrouping needs a date column")
        elif agg or groupby:
            self.err(f'attribute {name}: aggregate / groupby need aggregate="true" on <fetch>')
        if attr is not None and not attr.is_valid_for_read:
            self.warn(f"attribute {name}: the column is not readable")

    def _order(self, o: ET.Element, meta: EntityMeta | None) -> None:
        alias = o.get("alias")
        if self.aggregate:
            if not alias:
                self.err("order: an aggregate query sorts by a column alias (order alias=...)")
            elif alias.lower() not in self.attr_aliases:
                self.warn(f"order: no column has the alias '{alias}'")
            return
        if alias and not o.get("attribute"):
            self.warn("order alias= only applies to aggregate queries")
            return
        target = meta
        if o.get("entityname"):
            target = self.aliases.get(o.get("entityname", "").lower())
        self._attr(target, o.get("attribute"), "order")
        d = o.get("descending")
        if d is not None and d.lower() not in ("true", "false"):
            self.err(f"order descending='{d}' must be true or false")

    def _filter(self, f: ET.Element, meta: EntityMeta | None, is_root: bool) -> None:
        self._children(f, "filter")
        t = (f.get("type") or "and").lower()
        if t not in ("and", "or"):
            self.err(f"filter type='{t}' must be and or or")
        if not list(f):
            self.warn("An empty <filter> has no effect")
        for c in f.findall("condition"):
            self._condition(c, meta, is_root)
        for sub in f.findall("filter"):
            self._filter(sub, meta, is_root)

    def _condition(self, c: ET.Element, meta: EntityMeta | None, is_root: bool) -> None:
        target = meta
        en = c.get("entityname")
        if en:
            if en.lower() not in self.aliases:
                self.err(f"condition: no link-entity has the alias '{en}'")
                return
            if not is_root:
                self.warn("condition entityname= is meant for the root entity's filter")
            target = self.aliases[en.lower()]
        name = c.get("attribute")
        attr = self._attr(target, name, "condition")
        op = (c.get("operator") or "").lower()
        spec = self.ops.get(op)
        if spec is None:
            self.err(f"condition {name}: unknown operator '{op}'")
            return
        group = type_group(attr) if attr is not None else None
        types = spec.get("types") or ["any"]
        if group is not None and "any" not in types and group not in types:
            self.warn(f"condition {name}: '{op}' is unusual for a {group} column")
        values = [v.text or "" for v in c.findall("value")]
        single = c.get("value")
        if c.get("valueof"):
            target_attr = c.get("valueof", "")
            if "." not in target_attr:
                self._attr(target, target_attr, "condition valueof")
            return
        arity = spec.get("values")
        given = len(values) + (1 if single is not None else 0)
        if arity == "none" and given:
            self.warn(f"condition {name}: '{op}' takes no value")
        elif arity in ("one", "int") and given != 1:
            self.err(f"condition {name}: '{op}' needs one value")
        elif arity == "two" and len(values) != 2:
            self.err(f"condition {name}: '{op}' needs two <value> elements")
        elif arity == "many" and not values and single is None:
            self.err(f"condition {name}: '{op}' needs at least one <value>")
        allv = values + ([single] if single is not None else [])
        if arity == "int":
            for v in allv:
                if not v.strip().lstrip("-").isdigit():
                    self.err(f"condition {name}: '{op}' needs a whole number, not '{v}'")
        elif attr is not None and arity in ("one", "two", "many") and "fiscal" not in op:
            self._values(name or "", op, attr, allv)

    def _values(self, name: str, op: str, attr: AttributeMeta, values: list[str]) -> None:
        group = type_group(attr)
        for v in values:
            if group in ("number", "option", "multi") and op not in ("like", "not-like"):
                try:
                    float(v)
                except ValueError:
                    self.err(f"condition {name}: '{v}' is not a number")
                    continue
                if group in ("option", "multi") and attr.options:
                    if int(float(v)) not in {o.value for o in attr.options}:
                        self.warn(f"condition {name}: {v} is not one of the column's choices")
            elif group == "bool" and v.lower() not in ("0", "1", "true", "false"):
                self.err(f"condition {name}: '{v}' should be 0 or 1")
            elif group in ("lookup", "id") and not _GUID.match(v.strip()):
                self.err(f"condition {name}: '{v}' is not a GUID")
            elif group == "date" and not re.match(r"^\d{4}-\d{2}-\d{2}", v.strip()):
                self.warn(f"condition {name}: '{v}' is not an ISO date (yyyy-mm-dd)")
