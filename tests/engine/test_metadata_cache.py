from __future__ import annotations

import pytest
import respx

from d365tool.client import DataverseClient
from d365tool.metadata import MetadataCache, UnknownEntityError
from d365tool.store import open_store

from .fixtures import ENTITY_LIST, mock_contact_metadata

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"


def client(profile, tokens):
    return DataverseClient(profile, token_provider=tokens, http2=False)


@respx.mock
async def test_fetch_parse_and_cache(profile, tokens):
    mock_contact_metadata(respx, BASE)
    with open_store("t") as store:
        async with client(profile, tokens) as c:
            cache = MetadataCache(c, store)
            await cache.ensure(["Contact"])
            calls = respx.calls.call_count
            m = cache.provider().get_entity("CONTACT")
            await cache.get("contact")  # served from memory
            assert respx.calls.call_count == calls
        assert m.entity_set_name == "contacts"
        assert m.display_name == "Contact"
        assert m.attributes["contactid"].is_primary_id
        assert m.attributes["fullname"].is_primary_name
        assert not m.attributes["fullname"].is_valid_for_create
        assert [o.label for o in m.attributes["gendercode"].options] == ["Male", "Female"]
        assert m.attributes["statecode"].options[1].label == "Inactive"
        assert {o.value for o in m.attributes["donotemail"].options} == {0, 1}
        pc = m.attributes["parentcustomerid"]
        assert pc.is_lookup and pc.targets == ["account", "contact"]
        assert m.attributes["lastname"].max_length == 50
        assert m.attributes["birthdate"].datetime_behavior == "DateOnly"
        assert m.many_to_one[0].referencing_navigation_property == "parentcustomerid_account"
        assert m.one_to_many[0].referencing_entity == "activityparty"
        assert m.keys[0].key_attributes == ["emailaddress1"]

        # new cache instance, no client: loads from SQLite
        offline = MetadataCache(None, store)
        assert (await offline.get("contact")).entity_set_name == "contacts"
        assert offline.provider().find_entity_by_set_name("Contacts").logical_name == "contact"
        with pytest.raises(UnknownEntityError):
            offline.provider().get_entity("account")


@respx.mock
async def test_ttl_expiry_refetches(profile, tokens):
    mock_contact_metadata(respx, BASE)
    with open_store("t") as store:
        async with client(profile, tokens) as c:
            await MetadataCache(c, store, ttl=-1).get("contact")
            n = respx.calls.call_count
            await MetadataCache(c, store, ttl=-1).get("contact")
            assert respx.calls.call_count == 2 * n


@respx.mock
async def test_unknown_entity_404(profile, tokens):
    respx.route().respond(404, json={"error": {"code": "0x80060888", "message": "nope"}})
    with open_store("t") as store:
        async with client(profile, tokens) as c:
            with pytest.raises(UnknownEntityError):
                await MetadataCache(c, store).get("nothing")


@respx.mock
async def test_list_entities_cached(profile, tokens):
    route = respx.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    with open_store("t") as store:
        async with client(profile, tokens) as c:
            cache = MetadataCache(c, store)
            rows = await cache.list_entities()
            assert rows[0] == ("account", "accounts", "Account")
            await cache.list_entities()
            assert route.call_count == 1
