"""Metadata for destination-feature tests: states, owners, party lists, files, N:N."""

from __future__ import annotations

from typing import Any

from d365tool.metadata.models import (
    AttributeMeta,
    EntityMeta,
    InMemoryMetadata,
    ManyToManyMeta,
    OptionMeta,
    RelationshipMeta,
)

from .conftest import contact_meta, simple_meta


def _a(name: str, kind: str, **kw: Any) -> AttributeMeta:
    return AttributeMeta(logical_name=name, attribute_type=kind, **kw)


def _rel(entity: str, attr: str, target: str, nav: str | None = None) -> RelationshipMeta:
    return RelationshipMeta(
        schema_name=f"{entity}_{attr}_{target}",
        referenced_entity=target,
        referenced_attribute=f"{target}id",
        referencing_entity=entity,
        referencing_attribute=attr,
        referencing_navigation_property=nav or attr,
    )


STATE = [OptionMeta(value=0, label="Active"), OptionMeta(value=1, label="Inactive")]
STATUS = [
    OptionMeta(value=1, label="Active", state=0),
    OptionMeta(value=2, label="Inactive", state=1),
    OptionMeta(value=100, label="Retired", state=1),
]


def contact() -> EntityMeta:
    m = contact_meta()
    m.attributes["statuscode"] = _a("statuscode", "Status", options=list(STATUS))
    m.attributes["ownerid"] = _a("ownerid", "Owner", targets=["systemuser", "team"])
    m.attributes["new_tier"] = _a(
        "new_tier",
        "Picklist",
        options=[OptionMeta(value=1, label="Gold"), OptionMeta(value=2, label="Silver")],
        option_set_name="new_contact_new_tier",
    )
    m.attributes["new_region"] = _a(
        "new_region",
        "Picklist",
        options=[OptionMeta(value=1, label="North")],
        option_set_name="new_region",
        option_set_is_global=True,
    )
    m.attributes["new_cv"] = _a("new_cv", "Virtual", attribute_type_name="FileType")
    m.attributes["entityimage"] = _a("entityimage", "Virtual", attribute_type_name="ImageType")
    m.attributes["new_accountid"] = _a("new_accountid", "Lookup", targets=["account"])
    m.many_to_one.append(_rel("contact", "new_accountid", "account", "new_AccountId"))
    m.many_to_one.append(
        RelationshipMeta(
            schema_name="owner_contacts",
            referenced_entity="owner",
            referenced_attribute="ownerid",
            referencing_entity="contact",
            referencing_attribute="ownerid",
            referencing_navigation_property="ownerid",
        )
    )
    m.many_to_many.append(
        ManyToManyMeta(
            schema_name="new_contact_new_event",
            entity1="contact",
            entity2="new_event",
            entity1_navigation_property="new_contact_new_event",
            entity2_navigation_property="new_contact_new_event_rev",
        )
    )
    return m


def account() -> EntityMeta:
    m = simple_meta("account", "accounts")
    m.attributes["accountnumber"] = _a("accountnumber", "String", max_length=20)
    m.attributes["new_total"] = _a("new_total", "Money")
    return m


def email() -> EntityMeta:
    attrs = [
        _a("activityid", "Uniqueidentifier", is_primary_id=True),
        _a("subject", "String", max_length=200),
        _a("from", "PartyList"),
        _a("to", "PartyList"),
        _a("cc", "PartyList"),
    ]
    return EntityMeta(
        logical_name="email",
        entity_set_name="emails",
        primary_id_attribute="activityid",
        attributes={a.logical_name: a for a in attrs},
    )


def annotation() -> EntityMeta:
    attrs = [
        _a("annotationid", "Uniqueidentifier", is_primary_id=True),
        _a("subject", "String", max_length=200),
        _a("documentbody", "Memo"),
        _a("filename", "String", max_length=255),
        _a("mimetype", "String", max_length=255),
    ]
    return EntityMeta(
        logical_name="annotation",
        entity_set_name="annotations",
        primary_id_attribute="annotationid",
        attributes={a.logical_name: a for a in attrs},
    )


def _by_pk(name: str, es: str) -> EntityMeta:
    m = simple_meta(name, es)
    m.attributes["statecode"] = _a("statecode", "State", options=list(STATE))
    m.attributes["statuscode"] = _a("statuscode", "Status", options=list(STATUS))
    return m


def metadata() -> InMemoryMetadata:
    return InMemoryMetadata(
        [
            contact(),
            account(),
            email(),
            annotation(),
            simple_meta("systemuser", "systemusers"),
            simple_meta("team", "teams"),
            simple_meta("new_event", "new_events"),
            _by_pk("lead", "leads"),
            _by_pk("opportunity", "opportunities"),
            _by_pk("quote", "quotes"),
            _by_pk("salesorder", "salesorders"),
        ]
    )
