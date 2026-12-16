"""Fixture metadata: contact, account, systemuser, opportunity, lead and incident with
realistic lookups."""

from __future__ import annotations

import pytest

from d365tool.metadata.models import (
    AttributeMeta,
    EntityMeta,
    InMemoryMetadata,
    OptionMeta,
    RelationshipMeta,
)


def _a(name: str, kind: str, **kw) -> AttributeMeta:
    return AttributeMeta(logical_name=name, attribute_type=kind, **kw)


def _opts(*pairs: tuple[int, str]) -> list[OptionMeta]:
    return [OptionMeta(value=v, label=label) for v, label in pairs]


def _common(entity: str, primary_name: str) -> list[AttributeMeta]:
    return [
        _a(f"{entity}id", "Uniqueidentifier", is_primary_id=True),
        _a(primary_name, "String", is_primary_name=True, max_length=160),
        _a("createdon", "DateTime", datetime_behavior="UserLocal", is_valid_for_create=False),
        _a("modifiedon", "DateTime", datetime_behavior="UserLocal", is_valid_for_create=False),
        _a("createdby", "Lookup", targets=["systemuser"], is_valid_for_create=False),
        _a("ownerid", "Owner", targets=["systemuser", "team"]),
        _a("owninguser", "Lookup", targets=["systemuser"], is_valid_for_create=False),
    ]


def _entity(name: str, set_name: str, primary_name: str, attrs: list[AttributeMeta]) -> EntityMeta:
    all_attrs = _common(name, primary_name) + attrs
    return EntityMeta(
        logical_name=name,
        entity_set_name=set_name,
        primary_id_attribute=f"{name}id",
        primary_name_attribute=primary_name,
        attributes={a.logical_name: a for a in all_attrs},
    )


def _rel(schema: str, one: str, many: str, lookup: str, nav: str, coll: str) -> RelationshipMeta:
    return RelationshipMeta(
        schema_name=schema,
        referenced_entity=one,
        referenced_attribute=f"{one}id",
        referencing_entity=many,
        referencing_attribute=lookup,
        referencing_navigation_property=nav,
        referenced_navigation_property=coll,
    )


STATE = _opts((0, "Active"), (1, "Inactive"))
STATUS = _opts((1, "Active"), (2, "Inactive"))


def build_metadata() -> InMemoryMetadata:
    contact = _entity(
        "contact",
        "contacts",
        "fullname",
        [
            _a("firstname", "String"),
            _a("lastname", "String"),
            _a("emailaddress1", "String"),
            _a("telephone1", "String"),
            _a("jobtitle", "String"),
            _a("description", "Memo"),
            _a("birthdate", "DateTime", datetime_behavior="DateOnly"),
            _a("parentcustomerid", "Customer", targets=["account", "contact"]),
            _a("statecode", "State", options=STATE),
            _a("statuscode", "Status", options=STATUS),
            _a("gendercode", "Picklist", options=_opts((1, "Male"), (2, "Female"))),
            _a(
                "preferredcontactmethodcode",
                "Picklist",
                options=_opts((1, "Any"), (2, "Email"), (3, "Phone"), (4, "Fax"), (5, "Mail")),
            ),
            _a("donotemail", "Boolean", options=_opts((0, "Allow"), (1, "Do Not Allow"))),
            _a("numberofchildren", "Integer"),
            _a("annualincome", "Money"),
            _a("creditlimit", "Money"),
            _a("lastonholdtime", "DateTime", datetime_behavior="TimeZoneIndependent"),
            _a("interests", "MultiSelectPicklist", options=_opts((1, "Golf"), (2, "Cheese"))),
            _a("secretnotes", "String", is_valid_for_read=False),
            _a("fullname_virtual", "Virtual"),
        ],
    )
    account = _entity(
        "account",
        "accounts",
        "name",
        [
            _a("accountnumber", "String"),
            _a("address1_city", "String"),
            _a("revenue", "Money"),
            _a("numberofemployees", "Integer"),
            _a(
                "industrycode",
                "Picklist",
                options=_opts(
                    (1, "Accounting"),
                    (2, "Agriculture and Non-petrol Natural Resource Extraction"),
                    (3, "Broadcasting Printing and Publishing"),
                    (6, "Consulting"),
                    (7, "Consumer Services"),
                    (33, "Wholesale"),
                ),
            ),
            _a("primarycontactid", "Lookup", targets=["contact"]),
            _a("parentaccountid", "Lookup", targets=["account"]),
            _a("statecode", "State", options=STATE),
            _a("statuscode", "Status", options=STATUS),
            _a("creditonhold", "Boolean", options=_opts((0, "No"), (1, "Yes"))),
            _a("exchangerate", "Decimal"),
        ],
    )
    systemuser = _entity(
        "systemuser",
        "systemusers",
        "fullname",
        [
            _a("domainname", "String"),
            _a("internalemailaddress", "String"),
            _a("isdisabled", "Boolean", options=_opts((0, "Enabled"), (1, "Disabled"))),
            _a("businessunitid", "Lookup", targets=["businessunit"]),
        ],
    )
    opportunity = _entity(
        "opportunity",
        "opportunities",
        "name",
        [
            _a("estimatedvalue", "Money"),
            _a("actualvalue", "Money"),
            _a("closeprobability", "Integer"),
            _a("estimatedclosedate", "DateTime", datetime_behavior="DateOnly"),
            _a("customerid", "Customer", targets=["account", "contact"]),
            _a("parentaccountid", "Lookup", targets=["account"]),
            _a("parentcontactid", "Lookup", targets=["contact"]),
            _a("statecode", "State", options=_opts((0, "Open"), (1, "Won"), (2, "Lost"))),
            _a(
                "statuscode",
                "Status",
                options=_opts(
                    (1, "In Progress"),
                    (2, "On Hold"),
                    (3, "Won"),
                    (4, "Canceled"),
                    (5, "Out-Sold"),
                ),
            ),
        ],
    )
    lead = _entity(
        "lead",
        "leads",
        "fullname",
        [
            _a("subject", "String"),
            _a("firstname", "String"),
            _a("lastname", "String"),
            _a("companyname", "String"),
            _a("emailaddress1", "String"),
            _a("estimatedamount", "Money"),
            _a("parentaccountid", "Lookup", targets=["account"]),
            _a("parentcontactid", "Lookup", targets=["contact"]),
            _a(
                "leadsourcecode",
                "Picklist",
                options=_opts((1, "Advertisement"), (4, "Partner"), (8, "Web")),
            ),
            _a(
                "statecode",
                "State",
                options=_opts((0, "Open"), (1, "Qualified"), (2, "Disqualified")),
            ),
            _a(
                "statuscode",
                "Status",
                options=_opts((1, "New"), (2, "Contacted"), (3, "Qualified")),
            ),
        ],
    )
    incident = _entity(
        "incident",
        "incidents",
        "title",
        [
            _a("ticketnumber", "String"),
            _a("customerid", "Customer", targets=["account", "contact"]),
            _a("primarycontactid", "Lookup", targets=["contact"]),
            _a("prioritycode", "Picklist", options=_opts((1, "High"), (2, "Normal"), (3, "Low"))),
            _a(
                "casetypecode",
                "Picklist",
                options=_opts((1, "Question"), (2, "Problem"), (3, "Request")),
            ),
            _a("escalatedon", "DateTime", datetime_behavior="UserLocal"),
            _a("isescalated", "Boolean", options=_opts((0, "No"), (1, "Yes"))),
            _a(
                "statecode",
                "State",
                options=_opts((0, "Active"), (1, "Resolved"), (2, "Cancelled")),
            ),
            _a("statuscode", "Status", options=_opts((1, "In Progress"), (5, "Problem Solved"))),
        ],
    )
    entities = {
        e.logical_name: e for e in (contact, account, systemuser, opportunity, lead, incident)
    }
    relationships = [
        _rel(
            "contact_customer_accounts",
            "account",
            "contact",
            "parentcustomerid",
            "parentcustomerid_account",
            "contact_customer_accounts",
        ),
        _rel(
            "contact_customer_contacts",
            "contact",
            "contact",
            "parentcustomerid",
            "parentcustomerid_contact",
            "contact_customer_contacts",
        ),
        _rel(
            "account_primary_contact",
            "contact",
            "account",
            "primarycontactid",
            "primarycontactid",
            "account_primary_contact",
        ),
        _rel(
            "account_parent_account",
            "account",
            "account",
            "parentaccountid",
            "parentaccountid",
            "account_parent_account",
        ),
        _rel(
            "opportunity_customer_accounts",
            "account",
            "opportunity",
            "customerid",
            "customerid_account",
            "opportunity_customer_accounts",
        ),
        _rel(
            "opportunity_customer_contacts",
            "contact",
            "opportunity",
            "customerid",
            "customerid_contact",
            "opportunity_customer_contacts",
        ),
        _rel(
            "opportunity_parent_account",
            "account",
            "opportunity",
            "parentaccountid",
            "parentaccountid",
            "opportunity_parent_account",
        ),
        _rel(
            "opportunity_parent_contact",
            "contact",
            "opportunity",
            "parentcontactid",
            "parentcontactid",
            "opportunity_parent_contact",
        ),
    ]
    relationships += [
        _rel(
            "lead_parent_account",
            "account",
            "lead",
            "parentaccountid",
            "parentaccountid",
            "lead_parent_account",
        ),
        _rel(
            "lead_parent_contact",
            "contact",
            "lead",
            "parentcontactid",
            "parentcontactid",
            "lead_parent_contact",
        ),
        _rel(
            "incident_customer_accounts",
            "account",
            "incident",
            "customerid",
            "customerid_account",
            "incident_customer_accounts",
        ),
        _rel(
            "incident_customer_contacts",
            "contact",
            "incident",
            "customerid",
            "customerid_contact",
            "incident_customer_contacts",
        ),
        _rel(
            "contact_as_primary_contact",
            "contact",
            "incident",
            "primarycontactid",
            "primarycontactid",
            "incident_customer_contacts_primary",
        ),
    ]
    for entity in ("contact", "account", "opportunity", "lead", "incident"):
        relationships += [
            _rel(
                f"lk_{entity}_createdby",
                "systemuser",
                entity,
                "createdby",
                "createdby",
                f"lk_{entity}_createdby",
            ),
            _rel(
                f"{entity}_owning_user",
                "systemuser",
                entity,
                "owninguser",
                "owninguser",
                f"user_{entity}",
            ),
        ]
    for rel in relationships:
        entities[rel.referencing_entity].many_to_one.append(rel)
        entities[rel.referenced_entity].one_to_many.append(rel)
    return InMemoryMetadata(list(entities.values()))


@pytest.fixture(scope="session")
def metadata() -> InMemoryMetadata:
    return build_metadata()
