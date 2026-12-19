"""Fetch entity metadata from Dataverse, cache it in SQLite, serve it synchronously."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

from d365tool.client import DataverseClient, DataverseError
from d365tool.metadata.models import (
    AlternateKeyMeta,
    AttributeMeta,
    EntityMeta,
    ManyToManyMeta,
    OptionMeta,
    RelationshipMeta,
    UnknownEntityError,
)
from d365tool.store import Store

DEFAULT_TTL = 24 * 3600.0
_NS = "Microsoft.Dynamics.CRM."
_OPTION_TYPES = (
    "PicklistAttributeMetadata",
    "StateAttributeMetadata",
    "StatusAttributeMetadata",
    "MultiSelectPicklistAttributeMetadata",
    "BooleanAttributeMetadata",
)
# Number types: the decimal places they keep and the range they allow.
_NUMBER_TYPES = {
    "MoneyAttributeMetadata": "LogicalName,Precision,PrecisionSource,MinValue,MaxValue",
    "DecimalAttributeMetadata": "LogicalName,Precision,MinValue,MaxValue",
    "DoubleAttributeMetadata": "LogicalName,Precision,MinValue,MaxValue",
    "IntegerAttributeMetadata": "LogicalName,MinValue,MaxValue",
    "BigIntAttributeMetadata": "LogicalName,MinValue,MaxValue",
}


def _label(obj: dict[str, Any] | None) -> str | None:
    if not obj:
        return None
    loc = obj.get("UserLocalizedLabel") or {}
    if loc.get("Label"):
        return loc["Label"]
    labels = obj.get("LocalizedLabels") or []
    return labels[0].get("Label") if labels else None


def _options(optionset: dict[str, Any] | None) -> list[OptionMeta]:
    if not optionset:
        return []
    out = [
        OptionMeta(
            value=o["Value"],
            label=_label(o.get("Label")) or str(o["Value"]),
            state=o.get("State"),
        )
        for o in optionset.get("Options") or []
    ]
    for key in ("FalseOption", "TrueOption"):
        o = optionset.get(key)
        if o:
            out.append(
                OptionMeta(value=o["Value"], label=_label(o.get("Label")) or str(o["Value"]))
            )
    return out


def _relationship(r: dict[str, Any]) -> RelationshipMeta:
    return RelationshipMeta(
        schema_name=r["SchemaName"],
        referenced_entity=r["ReferencedEntity"],
        referenced_attribute=r["ReferencedAttribute"],
        referencing_entity=r["ReferencingEntity"],
        referencing_attribute=r["ReferencingAttribute"],
        referencing_navigation_property=r.get("ReferencingEntityNavigationPropertyName"),
        referenced_navigation_property=r.get("ReferencedEntityNavigationPropertyName"),
    )


def _many_to_many(r: dict[str, Any]) -> ManyToManyMeta:
    return ManyToManyMeta(
        schema_name=r["SchemaName"],
        entity1=r.get("Entity1LogicalName") or "",
        entity2=r.get("Entity2LogicalName") or "",
        entity1_navigation_property=r.get("Entity1NavigationPropertyName"),
        entity2_navigation_property=r.get("Entity2NavigationPropertyName"),
        intersect_entity=r.get("IntersectEntityName"),
    )


def _type_name(a: dict[str, Any]) -> str | None:
    v = a.get("AttributeTypeName")
    return v.get("Value") if isinstance(v, dict) else v


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    return float(v)


def parse_entity(
    core: dict[str, Any],
    option_attrs: Iterable[dict[str, Any]] = (),
    lookup_attrs: Iterable[dict[str, Any]] = (),
    string_attrs: Iterable[dict[str, Any]] = (),
    datetime_attrs: Iterable[dict[str, Any]] = (),
    number_attrs: Iterable[dict[str, Any]] | None = None,
) -> EntityMeta:
    """Build EntityMeta from the `EntityDefinitions(...)` payload plus typed-cast results.
    `number_attrs` None: the number columns' precision and range weren't read."""
    attrs: dict[str, AttributeMeta] = {}
    for a in core.get("Attributes") or []:
        name = a["LogicalName"].lower()
        attrs[name] = AttributeMeta(
            logical_name=name,
            attribute_type=a.get("AttributeType") or "Virtual",
            display_name=_label(a.get("DisplayName")),
            is_primary_id=bool(a.get("IsPrimaryId")),
            is_primary_name=bool(a.get("IsPrimaryName")),
            is_valid_for_read=a.get("IsValidForRead", True),
            is_valid_for_create=a.get("IsValidForCreate", True),
            is_valid_for_update=a.get("IsValidForUpdate", True),
            attribute_type_name=_type_name(a),
        )
    for a in option_attrs:
        if (m := attrs.get(a["LogicalName"].lower())) is not None:
            os_ = a.get("OptionSet") or a.get("GlobalOptionSet")
            m.options = _options(os_)
            if os_ and m.attribute_type in ("Picklist", "MultiSelectPicklist", "Virtual"):
                m.option_set_name = os_.get("Name")
                m.option_set_is_global = bool(os_.get("IsGlobal"))
    for a in lookup_attrs:
        if (m := attrs.get(a["LogicalName"].lower())) is not None:
            m.targets = list(a.get("Targets") or [])
    for a in string_attrs:
        if (m := attrs.get(a["LogicalName"].lower())) is not None:
            m.max_length = a.get("MaxLength")
    for a in datetime_attrs:
        if (m := attrs.get(a["LogicalName"].lower())) is not None:
            m.datetime_behavior = (a.get("DateTimeBehavior") or {}).get("Value")
    for a in number_attrs or ():
        if (m := attrs.get(a["LogicalName"].lower())) is not None:
            m.precision = _int(a.get("Precision"))
            m.precision_source = _int(a.get("PrecisionSource"))
            m.min_value = _num(a.get("MinValue"))
            m.max_value = _num(a.get("MaxValue"))
    pid = core.get("PrimaryIdAttribute") or ""
    if pid in attrs:
        attrs[pid].is_primary_id = True
    pname = core.get("PrimaryNameAttribute") or None
    if pname in attrs:
        attrs[pname].is_primary_name = True
    return EntityMeta(
        logical_name=core["LogicalName"],
        entity_set_name=core["EntitySetName"],
        primary_id_attribute=pid,
        primary_name_attribute=pname,
        display_name=_label(core.get("DisplayName")),
        object_type_code=core.get("ObjectTypeCode"),
        attributes=attrs,
        many_to_one=[_relationship(r) for r in core.get("ManyToOneRelationships") or []],
        one_to_many=[_relationship(r) for r in core.get("OneToManyRelationships") or []],
        keys=[
            AlternateKeyMeta(
                logical_name=k["LogicalName"], key_attributes=k.get("KeyAttributes") or []
            )
            for k in core.get("Keys") or []
        ],
        many_to_many=[_many_to_many(r) for r in core.get("ManyToManyRelationships") or []],
        change_tracking_enabled=core.get("ChangeTrackingEnabled"),
        table_type=core.get("TableType"),
        numeric_details=number_attrs is not None,
    )


async def fetch_entity(client: DataverseClient, logical_name: str) -> EntityMeta:
    base = f"EntityDefinitions(LogicalName='{logical_name.lower()}')"
    core_params = {
        "$select": "LogicalName,EntitySetName,PrimaryIdAttribute,PrimaryNameAttribute,"
        "DisplayName,ObjectTypeCode,ChangeTrackingEnabled,TableType",
        "$expand": "Attributes($select=LogicalName,AttributeType,DisplayName,IsPrimaryId,"
        "IsPrimaryName,IsValidForRead,IsValidForCreate,IsValidForUpdate,AttributeTypeName),"
        "ManyToOneRelationships,OneToManyRelationships,ManyToManyRelationships,Keys",
    }

    async def cast(type_name: str, params: dict[str, str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        async for page in client.iter_pages(f"{base}/Attributes/{_NS}{type_name}", params):
            out.extend(page)
        return out

    option_params = {
        "$select": "LogicalName",
        "$expand": "OptionSet($select=TrueOption,FalseOption)",
    }
    option_tasks = []
    for t in _OPTION_TYPES:
        params = dict(option_params)
        if t != "BooleanAttributeMetadata":
            params["$expand"] = "OptionSet($select=Options,IsGlobal,Name)"
        option_tasks.append(cast(t, params))

    async def numbers() -> list[dict[str, Any]] | None:
        # Without them the precision and range checks are skipped, not guessed.
        try:
            groups = await asyncio.gather(
                *(cast(t, {"$select": sel}) for t, sel in _NUMBER_TYPES.items())
            )
        except DataverseError as e:
            if e.status == 404:
                raise
            return None
        return [a for g in groups for a in g]

    try:
        core, options, lookups, strings, dates, nums = await asyncio.gather(
            client.get(base, core_params),
            asyncio.gather(*option_tasks),
            cast("LookupAttributeMetadata", {"$select": "LogicalName,Targets"}),
            cast("StringAttributeMetadata", {"$select": "LogicalName,MaxLength"}),
            cast("DateTimeAttributeMetadata", {"$select": "LogicalName,DateTimeBehavior"}),
            numbers(),
        )
    except DataverseError as e:
        if e.status == 404:
            raise UnknownEntityError(logical_name) from e
        raise
    options_flat = [a for group in options for a in group]
    return parse_entity(core, options_flat, lookups, strings, dates, nums)


class MetadataCache:
    """Async fetch + SQLite cache with TTL, and a sync provider over what has been loaded."""

    def __init__(self, client: DataverseClient | None, store: Store, ttl: float = DEFAULT_TTL):
        self._client = client
        self._store = store
        self._ttl = ttl
        self._mem: dict[str, EntityMeta] = {}
        # Entities read from the environment by this cache.
        self._numbers_read: set[str] = set()

    async def get(self, logical_name: str, refresh: bool = False) -> EntityMeta:
        key = logical_name.lower()
        if not refresh:
            if key in self._mem:
                return self._mem[key]
            cached = self._store.get_meta_json(key, self._ttl)
            if cached is not None:
                self._mem[key] = EntityMeta.model_validate_json(cached)
                return self._mem[key]
        if self._client is None:
            raise UnknownEntityError(logical_name)
        meta = await fetch_entity(self._client, key)
        self._store.put_meta_json(key, meta.entity_set_name, meta.model_dump_json())
        self._mem[key] = meta
        self._numbers_read.add(key)
        return meta

    async def with_numbers(self, logical_name: str) -> EntityMeta:
        """The entity with its number columns' precision and range: one cached before they
        were kept is read again (once), when the environment can be reached."""
        meta = await self.get(logical_name)
        key = logical_name.lower()
        if meta.numeric_details or self._client is None or key in self._numbers_read:
            return meta
        return await self.get(logical_name, refresh=True)

    async def ensure(self, entities: Iterable[str], refresh: bool = False) -> None:
        names = list(dict.fromkeys(e.lower() for e in entities))
        await asyncio.gather(*(self.get(n, refresh) for n in names))

    async def list_entities(self, refresh: bool = False) -> list[tuple[str, str, str | None]]:
        """(logical name, entity set name, display name) for every entity."""
        if not refresh:
            cached = self._store.get_entity_list(self._ttl)
            if cached is not None:
                return cached
        if self._client is None:
            return []
        rows: list[tuple[str, str, str | None]] = []
        params = {"$select": "LogicalName,EntitySetName,DisplayName"}
        async for page in self._client.iter_pages("EntityDefinitions", params):
            rows.extend(
                (e["LogicalName"], e.get("EntitySetName") or "", _label(e.get("DisplayName")))
                for e in page
            )
        rows.sort()
        self._store.put_entity_list(rows)
        return rows

    def provider(self) -> CachedMetadata:
        return CachedMetadata(self)

    def lookup_loaded(self, logical_name: str) -> EntityMeta | None:
        key = logical_name.lower()
        if key in self._mem:
            return self._mem[key]
        cached = self._store.get_meta_json(key, None)
        if cached is None:
            return None
        self._mem[key] = EntityMeta.model_validate_json(cached)
        return self._mem[key]

    def lookup_by_set(self, entity_set_name: str) -> EntityMeta | None:
        name = entity_set_name.lower()
        for m in self._mem.values():
            if m.entity_set_name.lower() == name:
                return m
        raw = self._store.find_meta_json_by_set(name)
        if raw is None:
            return None
        meta = EntityMeta.model_validate_json(raw)
        self._mem[meta.logical_name.lower()] = meta
        return meta


class CachedMetadata:
    """Sync MetadataProvider; entities must be pre-loaded with `MetadataCache.ensure`."""

    def __init__(self, cache: MetadataCache):
        self._cache = cache

    def get_entity(self, logical_name: str) -> EntityMeta:
        meta = self._cache.lookup_loaded(logical_name)
        if meta is None:
            raise UnknownEntityError(logical_name)
        return meta

    def find_entity_by_set_name(self, entity_set_name: str) -> EntityMeta | None:
        return self._cache.lookup_by_set(entity_set_name)
