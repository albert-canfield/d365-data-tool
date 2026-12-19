"""Shared metadata model.

This is the contract between the metadata cache (which fills it from
`EntityDefinitions`) and the SQL translator (which binds names against it).
Field names follow Dataverse metadata, in snake_case.
"""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, Field


class OptionMeta(BaseModel):
    value: int
    label: str
    # Status options only: the statecode value this status belongs to.
    state: int | None = None


class AttributeMeta(BaseModel):
    logical_name: str
    # Dataverse AttributeType: String, Memo, Integer, BigInt, Decimal, Double, Money,
    # Boolean, DateTime, Lookup, Customer, Owner, Picklist, State, Status,
    # MultiSelectPicklist, Uniqueidentifier, Virtual, EntityName, ...
    attribute_type: str
    display_name: str | None = None
    is_primary_id: bool = False
    is_primary_name: bool = False
    is_valid_for_read: bool = True
    is_valid_for_create: bool = True
    is_valid_for_update: bool = True
    # Lookup / Customer / Owner: logical names of the entities it can point to.
    targets: list[str] = Field(default_factory=list)
    # Picklist / State / Status / MultiSelectPicklist / Boolean.
    options: list[OptionMeta] = Field(default_factory=list)
    # DateTime only: UserLocal, DateOnly, TimeZoneIndependent.
    datetime_behavior: str | None = None
    max_length: int | None = None
    # AttributeTypeName, e.g. FileType, ImageType, MultiSelectPicklistType (Virtual columns
    # are only told apart by it).
    attribute_type_name: str | None = None
    # Picklist / MultiSelectPicklist: the option set's name and whether it is global.
    option_set_name: str | None = None
    option_set_is_global: bool = False
    # Decimal / Double / Money: decimal places kept. Money only, where they come from:
    # 0 the attribute's `precision`, 1 the organization's pricing decimal precision, 2 the
    # record currency's precision. None: not known (older cache).
    precision: int | None = None
    precision_source: int | None = None
    # Integer / BigInt / Decimal / Double / Money: the smallest and largest value allowed.
    min_value: float | None = None
    max_value: float | None = None

    @property
    def is_file(self) -> bool:
        return self.attribute_type_name == "FileType"

    @property
    def is_image(self) -> bool:
        return self.attribute_type_name == "ImageType"

    @property
    def is_lookup(self) -> bool:
        return self.attribute_type in ("Lookup", "Customer", "Owner")


class RelationshipMeta(BaseModel):
    """A 1:N relationship seen from either side.

    `referenced_*` is the "one" side (e.g. account.accountid);
    `referencing_*` is the "many" side (e.g. contact.parentcustomerid).
    """

    schema_name: str
    referenced_entity: str
    referenced_attribute: str
    referencing_entity: str
    referencing_attribute: str
    # Single-valued nav property on the referencing entity (OData $expand / @odata.bind),
    # e.g. "parentcustomerid_account".
    referencing_navigation_property: str | None = None
    # Collection nav property on the referenced entity, e.g. "contact_customer_accounts".
    referenced_navigation_property: str | None = None


class ManyToManyMeta(BaseModel):
    """An N:N relationship; each side has a collection navigation property."""

    schema_name: str
    entity1: str
    entity2: str
    entity1_navigation_property: str | None = None
    entity2_navigation_property: str | None = None
    intersect_entity: str | None = None


class AlternateKeyMeta(BaseModel):
    logical_name: str
    key_attributes: list[str]


class EntityMeta(BaseModel):
    logical_name: str
    entity_set_name: str
    primary_id_attribute: str
    primary_name_attribute: str | None = None
    display_name: str | None = None
    object_type_code: int | None = None
    attributes: dict[str, AttributeMeta] = Field(default_factory=dict)
    many_to_one: list[RelationshipMeta] = Field(default_factory=list)
    one_to_many: list[RelationshipMeta] = Field(default_factory=list)
    keys: list[AlternateKeyMeta] = Field(default_factory=list)
    many_to_many: list[ManyToManyMeta] = Field(default_factory=list)
    # Whether the entity tracks changes (delta reads); None when not known (older cache).
    change_tracking_enabled: bool | None = None
    # TableType: Standard, Elastic, Virtual, ...; None when not known (older cache).
    table_type: str | None = None
    # Whether the number columns' precision and range were read (false: an older cache).
    numeric_details: bool = False

    @property
    def is_elastic(self) -> bool:
        return (self.table_type or "").lower() == "elastic"

    def attribute(self, name: str) -> AttributeMeta | None:
        return self.attributes.get(name.lower())


class MetadataProvider(Protocol):
    """Anything that can resolve entity metadata by logical name (case-insensitive)."""

    def get_entity(self, logical_name: str) -> EntityMeta: ...

    def find_entity_by_set_name(self, entity_set_name: str) -> EntityMeta | None: ...


class UnknownEntityError(KeyError):
    pass


class InMemoryMetadata:
    """MetadataProvider backed by a dict; used in tests and by the cache once loaded."""

    def __init__(self, entities: list[EntityMeta]):
        self._by_name = {e.logical_name.lower(): e for e in entities}

    def get_entity(self, logical_name: str) -> EntityMeta:
        try:
            return self._by_name[logical_name.lower()]
        except KeyError:
            raise UnknownEntityError(logical_name) from None

    def list_entities(self) -> list[EntityMeta]:
        return sorted(self._by_name.values(), key=lambda e: e.logical_name)

    def find_entity_by_set_name(self, entity_set_name: str) -> EntityMeta | None:
        name = entity_set_name.lower()
        return next((e for e in self._by_name.values() if e.entity_set_name.lower() == name), None)
