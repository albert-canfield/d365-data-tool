from __future__ import annotations

from d365tool.metadata.cache import parse_entity


def test_parse_entity_reads_status_states_file_types_global_sets_and_nn():
    core = {
        "LogicalName": "contact",
        "EntitySetName": "contacts",
        "PrimaryIdAttribute": "contactid",
        "Attributes": [
            {"LogicalName": "contactid", "AttributeType": "Uniqueidentifier"},
            {"LogicalName": "statuscode", "AttributeType": "Status"},
            {"LogicalName": "new_tier", "AttributeType": "Picklist"},
            {
                "LogicalName": "new_cv",
                "AttributeType": "Virtual",
                "AttributeTypeName": {"Value": "FileType"},
            },
        ],
        "ManyToManyRelationships": [
            {
                "SchemaName": "new_contact_new_event",
                "Entity1LogicalName": "contact",
                "Entity2LogicalName": "new_event",
                "Entity1NavigationPropertyName": "new_contact_new_event",
                "Entity2NavigationPropertyName": "new_contact_new_event",
                "IntersectEntityName": "new_contact_new_event",
            }
        ],
    }
    options = [
        {
            "LogicalName": "statuscode",
            "OptionSet": {"Options": [{"Value": 2, "State": 1, "Label": {}}]},
        },
        {
            "LogicalName": "new_tier",
            "OptionSet": {"Name": "new_tiers", "IsGlobal": True, "Options": []},
        },
    ]
    m = parse_entity(core, options)
    assert m.attributes["statuscode"].options[0].state == 1
    assert m.attributes["new_cv"].is_file and not m.attributes["new_cv"].is_image
    tier = m.attributes["new_tier"]
    assert tier.option_set_name == "new_tiers" and tier.option_set_is_global
    assert m.many_to_many[0].entity2 == "new_event"
