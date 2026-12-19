"""Recorded-style Dataverse metadata payloads for a trimmed `contact` entity."""

from __future__ import annotations

import httpx


def label(text: str) -> dict:
    return {
        "LocalizedLabels": [{"Label": text, "LanguageCode": 1033}],
        "UserLocalizedLabel": {"Label": text, "LanguageCode": 1033},
    }


CONTACT_CORE = {
    "LogicalName": "contact",
    "EntitySetName": "contacts",
    "PrimaryIdAttribute": "contactid",
    "PrimaryNameAttribute": "fullname",
    "ObjectTypeCode": 2,
    "DisplayName": label("Contact"),
    "Attributes": [
        {
            "LogicalName": "contactid",
            "AttributeType": "Uniqueidentifier",
            "IsPrimaryId": True,
            "DisplayName": label("Contact"),
            "IsValidForRead": True,
            "IsValidForCreate": True,
            "IsValidForUpdate": False,
        },
        {
            "LogicalName": "fullname",
            "AttributeType": "String",
            "IsPrimaryName": False,
            "DisplayName": label("Full Name"),
            "IsValidForCreate": False,
            "IsValidForUpdate": False,
        },
        {"LogicalName": "lastname", "AttributeType": "String", "DisplayName": label("Last Name")},
        {"LogicalName": "gendercode", "AttributeType": "Picklist", "DisplayName": label("Gender")},
        {"LogicalName": "statecode", "AttributeType": "State", "DisplayName": label("Status")},
        {
            "LogicalName": "donotemail",
            "AttributeType": "Boolean",
            "DisplayName": label("Do not email"),
        },
        {
            "LogicalName": "parentcustomerid",
            "AttributeType": "Customer",
            "DisplayName": label("Company Name"),
        },
        {"LogicalName": "birthdate", "AttributeType": "DateTime", "DisplayName": label("Birthday")},
    ],
    "ManyToOneRelationships": [
        {
            "SchemaName": "contact_customer_accounts",
            "ReferencedEntity": "account",
            "ReferencedAttribute": "accountid",
            "ReferencingEntity": "contact",
            "ReferencingAttribute": "parentcustomerid",
            "ReferencingEntityNavigationPropertyName": "parentcustomerid_account",
            "ReferencedEntityNavigationPropertyName": "contact_customer_accounts",
        },
    ],
    "OneToManyRelationships": [
        {
            "SchemaName": "contact_activity_parties",
            "ReferencedEntity": "contact",
            "ReferencedAttribute": "contactid",
            "ReferencingEntity": "activityparty",
            "ReferencingAttribute": "partyid",
            "ReferencingEntityNavigationPropertyName": "partyid_contact",
            "ReferencedEntityNavigationPropertyName": "contact_activity_parties",
        },
    ],
    "Keys": [{"LogicalName": "emailkey", "KeyAttributes": ["emailaddress1"]}],
}

PICKLISTS = [
    {
        "LogicalName": "gendercode",
        "OptionSet": {
            "Options": [
                {"Value": 1, "Label": label("Male")},
                {"Value": 2, "Label": label("Female")},
            ]
        },
    }
]
STATES = [
    {
        "LogicalName": "statecode",
        "OptionSet": {
            "Options": [
                {"Value": 0, "Label": label("Active")},
                {"Value": 1, "Label": label("Inactive")},
            ]
        },
    }
]
BOOLEANS = [
    {
        "LogicalName": "donotemail",
        "OptionSet": {
            "TrueOption": {"Value": 1, "Label": label("Do Not Allow")},
            "FalseOption": {"Value": 0, "Label": label("Allow")},
        },
    }
]
LOOKUPS = [{"LogicalName": "parentcustomerid", "Targets": ["account", "contact"]}]
STRINGS = [{"LogicalName": "lastname", "MaxLength": 50}]
DATES = [{"LogicalName": "birthdate", "DateTimeBehavior": {"Value": "DateOnly"}}]

ENTITY_LIST = {
    "value": [
        {"LogicalName": "contact", "EntitySetName": "contacts", "DisplayName": label("Contact")},
        {"LogicalName": "account", "EntitySetName": "accounts", "DisplayName": label("Account")},
    ]
}


def mock_contact_metadata(respx_mock, base: str) -> None:
    """Register routes for all metadata calls made by fetch_entity('contact')."""
    ent = base + "EntityDefinitions(LogicalName='contact')"
    respx_mock.get(ent).respond(json=CONTACT_CORE)
    pre = ent + "/Attributes/Microsoft.Dynamics.CRM."
    for t, vals in [
        ("PicklistAttributeMetadata", PICKLISTS),
        ("StateAttributeMetadata", STATES),
        ("StatusAttributeMetadata", []),
        ("MultiSelectPicklistAttributeMetadata", []),
        ("BooleanAttributeMetadata", BOOLEANS),
        ("LookupAttributeMetadata", LOOKUPS),
        ("StringAttributeMetadata", STRINGS),
        ("DateTimeAttributeMetadata", DATES),
        ("MoneyAttributeMetadata", []),
        ("DecimalAttributeMetadata", []),
        ("DoubleAttributeMetadata", []),
        ("IntegerAttributeMetadata", []),
        ("BigIntAttributeMetadata", []),
    ]:
        respx_mock.get(pre + t).mock(side_effect=_option_handler(t, vals))


def _option_handler(type_name: str, vals: list):
    """Mimic Dataverse: BooleanOptionSetMetadata has TrueOption/FalseOption, not Options."""

    def handler(request: httpx.Request) -> httpx.Response:
        expand = request.url.params.get("$expand", "")
        if type_name == "BooleanAttributeMetadata" and "Options," in expand + ",":
            msg = "Could not find a property named 'Options' on type 'BooleanOptionSetMetadata'."
            return httpx.Response(400, json={"error": {"code": "0x80060888", "message": msg}})
        return httpx.Response(200, json={"value": vals})

    return handler
