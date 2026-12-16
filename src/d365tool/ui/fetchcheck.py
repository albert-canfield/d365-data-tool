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


# Link types that filter the parent rows and return no columns.
FILTER_LINKS = ("any", "not any", "all", "not all", "exists", "in")
# The link types a link-entity inside a <filter> may use.
IN_FILTER_LINKS = ("any", "not any", "all", "not all")
MAX_LINKS = 15
MAX_CONDITIONS = 500
FISCAL_OPS = ("fiscal",)
HOUR_OPS = ("last-x-hours", "next-x-hours", "olderthan-x-hours", "olderthan-x-minutes")


@dataclass
class Finding:
    level: str  # error | warning
    message: str
    path: str  # child-element indices from <fetch>, e.g. "0.3.1" ("" for the whole query)


@dataclass
class CheckResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)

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
        res.findings.append(Finding("error", str(e), ""))
        return res
    _Checker(res, metas, operators, unknown_entities or set()).run(root)
    return res


def link_type(el: ET.Element) -> str:
    return " ".join((el.get("link-type") or "inner").lower().split())


def _paths(root: ET.Element) -> dict[int, str]:
    out: dict[int, str] = {id(root): ""}

    def walk(el: ET.Element, prefix: str) -> None:
        for i, child in enumerate(el):
            path = f"{prefix}.{i}" if prefix else str(i)
            out[id(child)] = path
            walk(child, path)

    walk(root, "")
    return out


def joined_links(el: ET.Element) -> list[ET.Element]:
    """Link-entities joined into `el`'s row (not those that only filter: any, exists, ...)."""
    out: list[ET.Element] = []
    for link in el.findall("link-entity"):
        if link_type(link) not in FILTER_LINKS:
            out.append(link)
            out.extend(joined_links(link))
    return out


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
        self.aggregate = False
        self.attr_aliases: set[str] = set()
        self.paths: dict[int, str] = {}
        self.all_aliases: set[str] = set()

    def _add(self, level: str, msg: str, el: ET.Element | None) -> None:
        bucket = self.res.errors if level == "error" else self.res.warnings
        if msg not in bucket:
            bucket.append(msg)
        path = self.paths.get(id(el), "") if el is not None else ""
        self.res.findings.append(Finding(level, msg, path))

    def err(self, msg: str, el: ET.Element | None = None) -> None:
        self._add("error", msg, el)

    def warn(self, msg: str, el: ET.Element | None = None) -> None:
        self._add("warning", msg, el)

    def run(self, root: ET.Element) -> None:
        self.paths = _paths(root)
        self.aggregate = root.get("aggregate", "").lower() == "true"
        top, count, page = root.get("top"), root.get("count"), root.get("page")
        for key, val in (("top", top), ("count", count), ("page", page)):
            if val is not None and not (val.isdigit() and int(val) > 0):
                self.err(f"fetch {key}='{val}' must be a positive whole number", root)
            elif val is not None and key != "page" and int(val) > TOP_LIMIT:
                self.err(f"fetch {key} can be at most {TOP_LIMIT:,}", root)
        if top and (count or page):
            self.err("fetch top cannot be combined with count / page; use one or the other", root)
        if top and root.get("returntotalrecordcount", "").lower() in ("true", "1"):
            self.warn("fetch top cannot be combined with returntotalrecordcount", root)
        for flag in (
            "distinct",
            "no-lock",
            "aggregate",
            "returntotalrecordcount",
            "latematerialize",
            "useraworderby",
        ):
            v = root.get(flag)
            if v is not None and v.lower() not in ("true", "false", "1", "0"):
                self.err(f"fetch {flag}='{v}' must be true or false", root)
        limit = root.get("aggregatelimit")
        if limit is not None and not (limit.isdigit() and 0 < int(limit) <= 50_000):
            self.err("fetch aggregatelimit must be a whole number from 1 to 50,000", root)
        entities = root.findall("entity")
        if len(entities) != 1:
            self.err("A fetch needs exactly one <entity>", root)
            return
        self._children(root, "fetch")
        ent = entities[0]
        links = list(ent.iter("link-entity"))
        if len(links) > MAX_LINKS:
            self.err(f"A query can have at most {MAX_LINKS} link-entity elements", root)
        if len(links) + sum(1 for _ in ent.iter("condition")) > MAX_CONDITIONS:
            self.err(f"A query can have at most {MAX_CONDITIONS} conditions and links", root)
        for link in links:
            alias = link.get("alias")
            if alias:
                if alias.lower() in self.all_aliases:
                    self.err(f"Alias '{alias}' is used more than once", link)
                self.all_aliases.add(alias.lower())
        meta = self._meta(ent)
        self._node(ent, meta, None, self._scope({}, ent), filtering=False)

    def _scope(
        self, outer: dict[str, EntityMeta | None], el: ET.Element
    ) -> dict[str, EntityMeta | None]:
        """Names `entityname` may use inside `el`: its joined links (by alias, or by name
        when unaliased) plus those visible outside it."""
        scope = dict(outer)
        names: dict[str, int] = {}
        for link in joined_links(el):
            if not link.get("alias"):
                key = (link.get("name") or "").lower()
                names[key] = names.get(key, 0) + 1
        for link in joined_links(el):
            alias = link.get("alias")
            key = (alias or link.get("name") or "").lower()
            if not alias and names.get(key, 0) > 1:
                continue
            scope[key] = self._meta(link, quiet=True)
        return scope

    def _meta(self, el: ET.Element, quiet: bool = False) -> EntityMeta | None:
        name = (el.get("name") or "").lower()
        if not name:
            if not quiet:
                self.err(f"<{el.tag}> needs a name", el)
            return None
        meta = self.metas.get(name)
        if meta is None and not quiet:
            if name in self.unknown or not self.metas:
                self.err(f"Unknown table '{name}'", el)
            else:
                self.warn(f"No metadata for '{name}'; its columns were not checked", el)
        return meta

    def _children(self, el: ET.Element, tag: str) -> None:
        allowed = _KNOWN.get(tag, set())
        for child in el:
            if child.tag not in allowed:
                self.warn(f"<{child.tag}> inside <{tag}> is not checked (kept as written)", child)

    def _attr(
        self, meta: EntityMeta | None, name: str | None, where: str, el: ET.Element
    ) -> AttributeMeta | None:
        if meta is None:
            return None
        if not name:
            self.err(f"{where}: no column name", el)
            return None
        attr = meta.attribute(name)
        if attr is None:
            self.err(f"{where}: '{meta.logical_name}' has no column '{name}'", el)
        return attr

    def _node(
        self,
        el: ET.Element,
        meta: EntityMeta | None,
        parent: EntityMeta | None,
        scope: dict[str, EntityMeta | None],
        filtering: bool,
    ) -> None:
        """Check an entity or link-entity; `filtering` is true inside a link that only
        filters (any, not any, all, not all, exists, in), whose columns are not returned."""
        is_root = el.tag == "entity"
        self._children(el, el.tag)
        if not is_root:
            self._link(el, meta, parent)
        quiet = filtering or (link_type(el) in FILTER_LINKS and not is_root)
        if quiet and (el.findall("attribute") or el.find("all-attributes") is not None):
            self.warn(
                f"link-entity {el.get('name')}: link-type '{link_type(el)}' returns no columns; "
                "its columns are ignored",
                el,
            )
        else:
            for a in el.findall("attribute"):
                self._attribute(a, meta)
            if self.aggregate and el.find("all-attributes") is not None:
                self.err("An aggregate query cannot use <all-attributes>", el)
        for o in el.findall("order"):
            if quiet:
                self.warn(f"link-entity {el.get('name')}: a filtering link is not sorted", o)
            else:
                self._order(o, meta, scope)
        filters = el.findall("filter")
        if len(filters) > 1:
            self.warn(f"<{el.tag}> has more than one <filter>; Dataverse uses them all (and)", el)
        for f in filters:
            self._filter(f, meta, is_root, scope, filtering)
        for link in el.findall("link-entity"):
            child_filtering = filtering or link_type(link) in FILTER_LINKS
            inner = self._scope(scope, link) if child_filtering else scope
            self._node(link, self._meta(link), meta, inner, child_filtering)

    def _link(self, el: ET.Element, meta: EntityMeta | None, parent: EntityMeta | None) -> None:
        name = el.get("name") or "?"
        lt = link_type(el)
        if lt not in LINK_TYPES:
            self.err(f"link-entity {name}: unknown link-type '{lt}'", el)
        frm, to = el.get("from"), el.get("to")
        if not frm or not to:
            self.warn(
                f"link-entity {name}: from and to are both needed unless a relationship is implied",
                el,
            )
        fattr = self._attr(meta, frm, f"link-entity {name} from", el) if frm else None
        tattr = self._attr(parent, to, f"link-entity {name} to", el) if to else None
        if fattr is not None and tattr is not None:
            a, b = type_group(fattr), type_group(tattr)
            ids = {"lookup", "id"}
            if a != b and not (a in ids and b in ids):
                self.warn(
                    f"link-entity {name}: from ({fattr.attribute_type}) and to "
                    f"({tattr.attribute_type}) are different types",
                    el,
                )
        if el.get("intersect", "").lower() == "true" and el.findall("attribute"):
            self.warn(f"link-entity {name}: columns of an intersect table are rarely useful", el)
        visible = el.get("visible")
        if visible is not None and visible.lower() not in ("true", "false", "1", "0"):
            self.err(f"link-entity {name}: visible='{visible}' must be true or false", el)

    def _attribute(self, a: ET.Element, meta: EntityMeta | None) -> None:
        name = a.get("name")
        attr = self._attr(meta, name, "attribute", a)
        alias = a.get("alias")
        agg = (a.get("aggregate") or "").lower()
        groupby = a.get("groupby", "").lower() == "true"
        if alias:
            if alias.lower() in self.attr_aliases:
                self.err(f"Column alias '{alias}' is used more than once", a)
            self.attr_aliases.add(alias.lower())
        if self.aggregate:
            if not agg and not groupby:
                self.err(f"attribute {name}: an aggregate query needs aggregate= or groupby", a)
            if not alias:
                self.err(f"attribute {name}: an aggregate query needs an alias on every column", a)
            if agg and agg not in AGGREGATES:
                self.err(f"attribute {name}: unknown aggregate '{agg}'", a)
            if agg in ("sum", "avg") and attr is not None and type_group(attr) != "number":
                self.err(f"attribute {name}: {agg} needs a number column", a)
            if a.get("distinct", "").lower() == "true" and agg != "countcolumn":
                self.warn(f"attribute {name}: distinct only applies to countcolumn", a)
            dg = a.get("dategrouping")
            if dg and dg not in DATE_GROUPINGS:
                self.err(f"attribute {name}: unknown dategrouping '{dg}'", a)
            if dg and attr is not None and type_group(attr) != "date":
                self.err(f"attribute {name}: dategrouping needs a date column", a)
            if dg and not groupby:
                self.err(f'attribute {name}: dategrouping needs groupby="true"', a)
        elif agg or groupby:
            self.err(f'attribute {name}: aggregate / groupby need aggregate="true" on <fetch>', a)
        if attr is not None and not attr.is_valid_for_read:
            self.warn(f"attribute {name}: the column is not readable", a)

    def _order(
        self, o: ET.Element, meta: EntityMeta | None, scope: dict[str, EntityMeta | None]
    ) -> None:
        alias = o.get("alias")
        if self.aggregate:
            if not alias:
                self.err("order: an aggregate query sorts by a column alias (order alias=...)", o)
            elif alias.lower() not in self.attr_aliases:
                self.warn(f"order: no column has the alias '{alias}'", o)
            return
        if alias and not o.get("attribute"):
            self.warn("order alias= only applies to aggregate queries", o)
            return
        target = meta
        en = o.get("entityname")
        if en:
            if en.lower() not in scope:
                self.err(f"order: no link-entity has the alias '{en}'", o)
                return
            target = scope[en.lower()]
        self._attr(target, o.get("attribute"), "order", o)
        d = o.get("descending")
        if d is not None and d.lower() not in ("true", "false"):
            self.err(f"order descending='{d}' must be true or false", o)

    def _filter(
        self,
        f: ET.Element,
        meta: EntityMeta | None,
        is_root: bool,
        scope: dict[str, EntityMeta | None],
        filtering: bool,
    ) -> None:
        self._children(f, "filter")
        t = (f.get("type") or "and").lower()
        if t not in ("and", "or"):
            self.err(f"filter type='{t}' must be and or or", f)
        if not list(f):
            self.warn("An empty <filter> has no effect", f)
        for child in f:
            if child.tag == "condition":
                self._condition(child, meta, is_root, scope)
            elif child.tag == "filter":
                self._filter(child, meta, is_root, scope, filtering)
            elif child.tag == "link-entity":
                lt = link_type(child)
                if lt not in IN_FILTER_LINKS:
                    self.err(
                        f"link-entity {child.get('name')} inside a filter needs link-type any, "
                        f"not any, all or not all (not '{lt}')",
                        child,
                    )
                self._node(child, self._meta(child), meta, self._scope(scope, child), True)

    def _condition(
        self,
        c: ET.Element,
        meta: EntityMeta | None,
        is_root: bool,
        scope: dict[str, EntityMeta | None],
    ) -> None:
        target = meta
        en = c.get("entityname")
        if en:
            if en.lower() not in scope:
                if en.lower() in self.all_aliases:
                    self.err(
                        f"condition: the link-entity '{en}' only filters (any, not any, "
                        "exists, ...) or sits in a filter; its columns can't be used here",
                        c,
                    )
                else:
                    self.err(f"condition: no link-entity has the alias '{en}'", c)
                return
            if not is_root:
                self.warn("condition entityname= is meant for the root entity's filter", c)
            target = scope[en.lower()]
        name = c.get("attribute")
        attr = self._attr(target, name, "condition", c)
        op = (c.get("operator") or "").lower()
        spec = self.ops.get(op)
        if spec is None:
            self.err(f"condition {name}: unknown operator '{op}'", c)
            return
        group = type_group(attr) if attr is not None else None
        types = spec.get("types") or ["any"]
        if group is not None and "any" not in types and group not in types:
            self.warn(f"condition {name}: '{op}' is unusual for a {group} column", c)
        if (
            attr is not None
            and op in HOUR_OPS
            and (attr.datetime_behavior or "").lower() == "dateonly"
        ):
            self.err(f"condition {name}: '{op}' can't be used on a date-only column", c)
        values = [v.text or "" for v in c.findall("value")]
        single = c.get("value")
        if c.get("valueof"):
            self._valueof(c, name, op, target, attr, scope)
            return
        arity = spec.get("values")
        given = len(values) + (1 if single is not None else 0)
        if arity == "none" and given:
            self.warn(f"condition {name}: '{op}' takes no value", c)
        elif arity in ("one", "int") and given != 1:
            self.err(f"condition {name}: '{op}' needs one value", c)
        elif arity == "two" and len(values) != 2:
            self.err(f"condition {name}: '{op}' needs two <value> elements", c)
        elif arity == "many" and not values and single is None:
            self.err(f"condition {name}: '{op}' needs at least one <value>", c)
        allv = values + ([single] if single is not None else [])
        if arity == "int":
            for v in allv:
                if not v.strip().lstrip("-").isdigit():
                    self.err(f"condition {name}: '{op}' needs a whole number, not '{v}'", c)
        elif attr is not None and arity in ("one", "two", "many") and "fiscal" not in op:
            self._values(name or "", op, attr, allv, c)

    def _valueof(
        self,
        c: ET.Element,
        name: str | None,
        op: str,
        target: EntityMeta | None,
        attr: AttributeMeta | None,
        scope: dict[str, EntityMeta | None],
    ) -> None:
        if op not in ("eq", "ne", "gt", "ge", "lt", "le"):
            self.err(f"condition {name}: valueof only works with eq, ne, gt, ge, lt and le", c)
        ref = c.get("valueof", "")
        other_meta, other_name = target, ref
        if "." in ref:
            alias, other_name = ref.split(".", 1)
            if alias.lower() not in scope:
                self.err(f"condition {name}: valueof uses an unknown alias '{alias}'", c)
                return
            other_meta = scope[alias.lower()]
        other = self._attr(other_meta, other_name, "condition valueof", c)
        if attr is not None and other is not None and type_group(attr) != type_group(other):
            self.err(f"condition {name}: valueof compares columns of different types", c)

    def _values(
        self, name: str, op: str, attr: AttributeMeta, values: list[str], c: ET.Element
    ) -> None:
        group = type_group(attr)
        for v in values:
            if group in ("number", "option", "multi") and op not in ("like", "not-like"):
                try:
                    float(v)
                except ValueError:
                    self.err(f"condition {name}: '{v}' is not a number", c)
                    continue
                if group in ("option", "multi") and attr.options:
                    if int(float(v)) not in {o.value for o in attr.options}:
                        self.warn(f"condition {name}: {v} is not one of the column's choices", c)
            elif group == "bool" and v.lower() not in ("0", "1", "true", "false"):
                self.err(f"condition {name}: '{v}' should be 0 or 1", c)
            elif group in ("lookup", "id") and not _GUID.match(v.strip()):
                self.err(f"condition {name}: '{v}' is not a GUID", c)
            elif group == "date" and not re.match(r"^\d{4}-\d{2}-\d{2}", v.strip()):
                self.warn(f"condition {name}: '{v}' is not an ISO date (yyyy-mm-dd)", c)
