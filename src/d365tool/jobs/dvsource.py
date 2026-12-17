"""Read a job's Dataverse source into rows, with the column names imported SSIS jobs expect.

`d365 query` keeps its own naming (SQL output names); this adapter only serves jobs:

- root attributes by logical name; lookups give their GUID under the logical name
  (not `_x_value`),
- link-entity attributes as `alias.attr`,
- `<attr>name` for the formatted value (option label, lookup name) when the job uses it,
- `<attr>type` for a lookup's target entity (owner, customer, regarding) when the job uses it,
- `key_filter`: only records whose key is among the given values, fetched in batched
  `<condition operator="in">` requests.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from typing import Any
from xml.etree import ElementTree as ET

from d365tool.metadata.models import EntityMeta

FORMATTED = "@OData.Community.Display.V1.FormattedValue"
LOOKUP_TYPE = "@Microsoft.Dynamics.CRM.lookuplogicalname"
_GUID_RE = re.compile(
    r"^\{?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}?$"
)


@dataclass
class FetchColumn:
    name: str  # column name in the job's table
    keys: tuple[str, ...]  # JSON keys to try in each Web API record, in order


@dataclass
class FetchShape:
    entity: str
    columns: list[FetchColumn]
    all_attributes: bool = False


MetaFn = Callable[[str], EntityMeta | None]


def _is_lookup(meta: EntityMeta | None, attr: str) -> bool:
    a = meta.attribute(attr) if meta else None
    return bool(a and a.is_lookup)


def _filtering_link(el: ET.Element) -> bool:
    """any / not any / all / not all / exists / in: filters rows, returns no columns."""
    lt = " ".join((el.get("link-type") or "inner").lower().split())
    return lt in ("any", "not any", "all", "not all", "exists", "in")


def prepare_fetch(
    fetchxml: str, meta_of: MetaFn, wanted: Iterable[str] = ()
) -> tuple[ET.Element, FetchShape]:
    """Parse FetchXML, give unaliased link-entities an alias and work out the columns.

    `wanted` holds lower-cased names the job reads; `<column>name` is added for those.
    """
    root = ET.fromstring(fetchxml)
    entity = root.find("entity")
    if entity is None or not entity.get("name"):
        raise ValueError("FetchXML has no <entity name=...>")
    wanted_set = {w.lower() for w in wanted}
    cols: list[FetchColumn] = []
    all_attrs = entity.find("all-attributes") is not None

    def walk(node: ET.Element, alias: str | None, meta: EntityMeta | None) -> None:
        for child in node:
            if child.tag == "attribute" and child.get("name"):
                attr = child.get("name", "").lower()
                given = child.get("alias")
                if given:
                    name = given
                    keys: tuple[str, ...] = (given,)
                elif alias:
                    name = f"{alias}.{attr}"
                    keys = (name, f"{alias}._{attr}_value")
                elif _is_lookup(meta, attr):
                    name = attr
                    keys = (f"_{attr}_value", attr)
                else:
                    name = attr
                    keys = (attr, f"_{attr}_value")
                cols.append(FetchColumn(name, keys))
                if (name + "name").lower() in wanted_set:
                    cols.append(FetchColumn(name + "name", tuple(k + FORMATTED for k in keys)))
                if (name + "type").lower() in wanted_set:
                    typed = tuple(k + LOOKUP_TYPE for k in keys) + (name + "type",)
                    cols.append(FetchColumn(name + "type", typed))
            elif child.tag == "link-entity" and not _filtering_link(child):
                link_name = child.get("name", "")
                link_alias = child.get("alias")
                if not link_alias:
                    link_alias = link_name
                    child.set("alias", link_alias)
                walk(child, link_alias, meta_of(link_name))

    walk(entity, None, meta_of(entity.get("name", "")))
    seen: set[str] = set()
    unique = []
    for c in cols:
        if c.name.lower() not in seen:
            seen.add(c.name.lower())
            unique.append(c)
    return root, FetchShape(entity.get("name", "").lower(), unique, all_attrs)


def declared_order(names: list[str], declared: Iterable[str]) -> list[str]:
    """`names` in the order of the job's `columns:` (matched ignoring case); names it
    doesn't list follow, in their own order. Set operations and `*` take a staged table's
    columns by position, so the order the job states is the one the table gets."""
    by_low = {n.lower(): n for n in names}
    first = [by_low[d.lower()] for d in dict.fromkeys(declared) if d.lower() in by_low]
    taken = {n.lower() for n in first}
    return first + [n for n in names if n.lower() not in taken]


def order_columns(columns: list[FetchColumn], declared: Iterable[str]) -> list[FetchColumn]:
    """`declared_order` for fetch columns."""
    by_name = {c.name: c for c in columns}
    return [by_name[n] for n in declared_order([c.name for c in columns], declared)]


def add_in_filter(root: ET.Element, attribute: str, values: list[str]) -> str:
    """FetchXML text with `attribute in (values)` ANDed onto the root entity's filter."""
    tree = ET.fromstring(ET.tostring(root, encoding="unicode"))
    entity = tree.find("entity")
    assert entity is not None
    cond = ET.Element("condition", {"attribute": attribute, "operator": "in"})
    for v in values:
        ET.SubElement(cond, "value").text = v
    existing = entity.find("filter")
    if existing is None:
        f = ET.SubElement(entity, "filter", {"type": "and"})
        f.append(cond)
    else:
        idx = list(entity).index(existing)
        entity.remove(existing)
        f = ET.Element("filter", {"type": "and"})
        f.append(existing)
        f.append(cond)
        entity.insert(idx, f)
    return ET.tostring(tree, encoding="unicode")


def normalise_key(v: Any) -> str | None:
    """Key value as sent in an `in` condition: trimmed, GUID braces removed."""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    if _GUID_RE.match(s):
        return str(uuid.UUID(s.strip("{}")))
    return s


def distinct_keys(values: Iterable[Any]) -> list[str]:
    seen: dict[str, str] = {}
    for v in values:
        k = normalise_key(v)
        if k is not None and k.lower() not in seen:
            seen[k.lower()] = k
    return list(seen.values())


def to_cell(v: Any) -> Any:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, dict | list):
        return json.dumps(v)
    return v


def record_row(rec: dict[str, Any], columns: list[FetchColumn]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for c in columns:
        val = None
        for k in c.keys:
            if k in rec:
                val = rec[k]
                break
        out[c.name] = to_cell(val)
    return out


def all_attribute_columns(records: list[dict[str, Any]]) -> list[FetchColumn]:
    """Columns for `<all-attributes/>`: every non-annotation key seen, lookups renamed."""
    names: dict[str, FetchColumn] = {}
    for rec in records:
        for k in rec:
            if "@" in k:
                continue
            m = re.fullmatch(r"_(.+)_value", k)
            name = m.group(1) if m else k
            names.setdefault(name.lower(), FetchColumn(name, (k,)))
    return list(names.values())


PageFn = Callable[[str, str], AsyncIterator[list[dict[str, Any]]]]


async def fetch_rows(
    fetch: PageFn,
    entity_set: str,
    root: ET.Element,
    shape: FetchShape,
    *,
    key_attribute: str | None = None,
    keys: list[str] | None = None,
    batch_size: int = 200,
    on_request: Callable[[], None] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Run the FetchXML (once, or once per key batch) and return (columns, rows)."""
    texts: list[str]
    if key_attribute is not None:
        ks = keys or []
        texts = [
            add_in_filter(root, key_attribute, ks[i : i + batch_size])
            for i in range(0, len(ks), batch_size)
        ]
    else:
        texts = [ET.tostring(root, encoding="unicode")]
    records: list[dict[str, Any]] = []
    for text in texts:
        async for page in fetch(entity_set, text):
            if on_request:
                on_request()
            records.extend(page)
    columns = list(shape.columns)
    if shape.all_attributes:
        known = {c.name.lower() for c in columns}
        columns += [c for c in all_attribute_columns(records) if c.name.lower() not in known]
    return [c.name for c in columns], [record_row(r, columns) for r in records]
