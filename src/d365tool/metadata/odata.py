"""Entity metadata for OData services (Finance & Operations data entities, Business Central
APIs), read from `$metadata` (CSDL) and cached in the profile's store.

Names keep their case: OData property and entity set names are case-sensitive. Lookups here
are case-insensitive and return the real name.
"""

from __future__ import annotations

import json
from typing import Any
from xml.etree import ElementTree as ET

from pydantic import BaseModel, Field, ValidationError

from d365tool.metadata.models import UnknownEntityError
from d365tool.store import Store

DEFAULT_TTL = 24 * 3600.0
READ_ONLY_TERMS = ("Org.OData.Core.V1.Computed", "Org.OData.Core.V1.Immutable")


class ODataProperty(BaseModel):
    name: str
    type: str  # Edm.String, Edm.Int32, ..., or a qualified enum type name
    nullable: bool = True
    max_length: int | None = None
    # Enum properties: the enum type's qualified name and its members (name -> value).
    enum_type: str | None = None
    members: dict[str, int] = Field(default_factory=dict)
    read_only: bool = False

    @property
    def is_enum(self) -> bool:
        return self.enum_type is not None


class ODataEntity(BaseModel):
    name: str  # entity set name, e.g. CustomersV3 or customers
    type_name: str  # entity type name, e.g. CustomerV3 or customer
    namespace: str = ""
    keys: list[str] = Field(default_factory=list)
    properties: list[ODataProperty] = Field(default_factory=list)
    navigation: list[str] = Field(default_factory=list)
    label: str | None = None

    def prop(self, name: str) -> ODataProperty | None:
        low = name.lower()
        return next((p for p in self.properties if p.name.lower() == low), None)

    def types(self) -> dict[str, str]:
        return {p.name: p.type for p in self.properties}

    @property
    def has_data_area(self) -> bool:
        return self.prop("dataAreaId") is not None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(el: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in el if _local(c.tag) == name]


def _annotations(el: ET.Element) -> dict[str, str]:
    out = {}
    for a in _children(el, "Annotation"):
        term = a.get("Term", "")
        val = a.get("Bool") or a.get("String") or "true"
        out[term] = val
    return out


def parse_csdl(xml: str | bytes) -> list[ODataEntity]:
    """Entity sets of a `$metadata` document with their keys, properties and enums."""
    root = ET.fromstring(xml)
    schemas = [e for e in root.iter() if _local(e.tag) == "Schema"]
    enums: dict[str, dict[str, int]] = {}
    types: dict[str, ET.Element] = {}
    for s in schemas:
        ns = s.get("Namespace", "")
        alias = s.get("Alias")
        for e in _children(s, "EnumType"):
            members: dict[str, int] = {}
            for i, m in enumerate(_children(e, "Member")):
                try:
                    members[m.get("Name", "")] = int(m.get("Value", i))
                except ValueError:
                    members[m.get("Name", "")] = i
            for prefix in filter(None, (ns, alias)):
                enums[f"{prefix}.{e.get('Name')}"] = members
        for t in _children(s, "EntityType"):
            for prefix in filter(None, (ns, alias)):
                types[f"{prefix}.{t.get('Name')}"] = t

    def build(qname: str, seen: set[str]) -> tuple[list[str], list[ODataProperty], list[str]]:
        t = types[qname]
        keys: list[str] = []
        props: list[ODataProperty] = []
        nav: list[str] = []
        base = t.get("BaseType")
        if base and base in types and base not in seen:
            keys, props, nav = build(base, seen | {qname})
        for k in _children(t, "Key"):
            keys = [r.get("Name", "") for r in _children(k, "PropertyRef")]
        for p in _children(t, "Property"):
            ptype = p.get("Type", "Edm.String")
            notes = _annotations(p)
            ml = p.get("MaxLength")
            props.append(
                ODataProperty(
                    name=p.get("Name", ""),
                    type=ptype,
                    nullable=p.get("Nullable", "true").lower() != "false",
                    max_length=int(ml) if ml and ml.isdigit() else None,
                    enum_type=ptype if ptype in enums else None,
                    members=enums.get(ptype, {}),
                    read_only=any(
                        notes.get(term, "false").lower() == "true" for term in READ_ONLY_TERMS
                    )
                    or any(
                        term.endswith(".AllowEdit") and v.lower() == "false"
                        for term, v in notes.items()
                    ),
                )
            )
        nav += [n.get("Name", "") for n in _children(t, "NavigationProperty")]
        return keys, props, nav

    out: list[ODataEntity] = []
    for s in schemas:
        for c in _children(s, "EntityContainer"):
            for es in _children(c, "EntitySet"):
                qname = es.get("EntityType", "")
                if qname not in types:
                    continue
                keys, props, nav = build(qname, set())
                ns, _, tname = qname.rpartition(".")
                out.append(
                    ODataEntity(
                        name=es.get("Name", ""),
                        type_name=tname,
                        namespace=ns,
                        keys=keys,
                        properties=props,
                        navigation=nav,
                    )
                )
    return out


class ODataMetadataCache:
    """Loads `$metadata` once, keeps each entity set in the store's metadata cache."""

    def __init__(self, client: Any | None, store: Store, ttl: float = DEFAULT_TTL):
        self.client = client
        self.store = store
        self.ttl = ttl
        self._mem: dict[str, ODataEntity] = {}
        self._loaded = False

    async def load_all(self) -> list[ODataEntity]:
        if self.client is None:
            raise UnknownEntityError("no connection to read $metadata")
        entities = parse_csdl(await self.client.metadata_xml())
        self.store.clear_caches()
        for e in entities:
            self.store.put_meta_json(e.name, e.name, e.model_dump_json())
            self._mem[e.name.lower()] = e
        self.store.put_entity_list([(e.type_name, e.name, e.label) for e in entities])
        self._loaded = True
        return entities

    def _cached(self, name: str) -> ODataEntity | None:
        low = name.lower()
        if low in self._mem:
            return self._mem[low]
        raw = self.store.get_meta_json(low, self.ttl)
        if raw is None:
            listed = self.store.get_entity_list(self.ttl) or []
            set_name = next((s for t, s, _ in listed if t.lower() == low), None)
            raw = self.store.get_meta_json(set_name, self.ttl) if set_name else None
        if raw is None:
            return None
        try:
            e = ODataEntity.model_validate(json.loads(raw))
        except (ValidationError, ValueError):
            return None  # e.g. a Dataverse entry left from when the profile was another kind
        self._mem[low] = e
        return e

    async def get(self, name: str, refresh: bool = False) -> ODataEntity:
        if refresh and not self._loaded:
            self._mem.clear()
            await self.load_all()
        found = self._cached(name)
        if found is None and not self._loaded:
            await self.load_all()
            found = self._cached(name)
        if found is None:
            raise UnknownEntityError(f"No entity '{name}'.")
        return found

    async def list_entities(self, refresh: bool = False) -> list[tuple[str, str, str | None]]:
        listed = None if refresh else self.store.get_entity_list(self.ttl)
        if listed is None:
            await self.load_all()
            listed = self.store.get_entity_list(None) or []
        return listed

    def loaded(self, name: str) -> ODataEntity | None:
        return self._cached(name)
