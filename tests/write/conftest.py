from __future__ import annotations

import pytest

from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile
from d365tool.metadata.models import (
    AlternateKeyMeta,
    AttributeMeta,
    EntityMeta,
    InMemoryMetadata,
    OptionMeta,
    RelationshipMeta,
)
from d365tool.store import Store

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
ACCOUNT_ID = "11111111-1111-1111-1111-111111111111"
USER_ID = "22222222-2222-2222-2222-222222222222"


class FakeTokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


def _a(name: str, kind: str, **kw) -> AttributeMeta:
    return AttributeMeta(logical_name=name, attribute_type=kind, **kw)


def contact_meta() -> EntityMeta:
    attrs = [
        _a("contactid", "Uniqueidentifier", is_primary_id=True, is_valid_for_update=False),
        _a("fullname", "String", is_valid_for_create=False, is_valid_for_update=False),
        _a("firstname", "String", max_length=50),
        _a("lastname", "String", max_length=50),
        _a("emailaddress1", "String", max_length=100),
        _a("numberofchildren", "Integer"),
        _a("creditlimit", "Money"),
        _a(
            "donotemail",
            "Boolean",
            options=[OptionMeta(value=0, label="Allow"), OptionMeta(value=1, label="Do Not Allow")],
        ),
        _a("birthdate", "DateTime", datetime_behavior="DateOnly"),
        _a("lastonholdtime", "DateTime", datetime_behavior="UserLocal"),
        _a("createdon", "DateTime", is_valid_for_create=False, is_valid_for_update=False),
        _a(
            "gendercode",
            "Picklist",
            options=[OptionMeta(value=1, label="Male"), OptionMeta(value=2, label="Female")],
        ),
        _a(
            "statecode",
            "State",
            is_valid_for_create=False,
            options=[OptionMeta(value=0, label="Active"), OptionMeta(value=1, label="Inactive")],
        ),
        _a(
            "new_interests",
            "MultiSelectPicklist",
            options=[OptionMeta(value=10, label="Milk"), OptionMeta(value=20, label="Cheese")],
        ),
        _a("parentcustomerid", "Customer", targets=["account", "contact"]),
        _a("preferredsystemuserid", "Lookup", targets=["systemuser"]),
        _a("new_externalid", "String", max_length=20),
    ]
    rel = [
        RelationshipMeta(
            schema_name="contact_customer_accounts",
            referenced_entity="account",
            referenced_attribute="accountid",
            referencing_entity="contact",
            referencing_attribute="parentcustomerid",
            referencing_navigation_property="parentcustomerid_account",
        ),
        RelationshipMeta(
            schema_name="contact_customer_contacts",
            referenced_entity="contact",
            referenced_attribute="contactid",
            referencing_entity="contact",
            referencing_attribute="parentcustomerid",
            referencing_navigation_property="parentcustomerid_contact",
        ),
        RelationshipMeta(
            schema_name="system_user_contacts",
            referenced_entity="systemuser",
            referenced_attribute="systemuserid",
            referencing_entity="contact",
            referencing_attribute="preferredsystemuserid",
            referencing_navigation_property="preferredsystemuserid",
        ),
    ]
    return EntityMeta(
        logical_name="contact",
        entity_set_name="contacts",
        primary_id_attribute="contactid",
        primary_name_attribute="fullname",
        attributes={a.logical_name: a for a in attrs},
        many_to_one=rel,
        keys=[
            AlternateKeyMeta(logical_name="emailkey", key_attributes=["emailaddress1"]),
            AlternateKeyMeta(logical_name="namekey", key_attributes=["firstname", "lastname"]),
        ],
    )


def simple_meta(name: str, entity_set: str) -> EntityMeta:
    return EntityMeta(
        logical_name=name,
        entity_set_name=entity_set,
        primary_id_attribute=f"{name}id",
        attributes={
            f"{name}id": _a(f"{name}id", "Uniqueidentifier", is_primary_id=True),
            "name": _a("name", "String"),
        },
    )


def all_meta() -> list[EntityMeta]:
    return [
        contact_meta(),
        simple_meta("account", "accounts"),
        simple_meta("systemuser", "systemusers"),
    ]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def metadata() -> InMemoryMetadata:
    return InMemoryMetadata(all_meta())


@pytest.fixture
def profile() -> Profile:
    return Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI, allow_writes=True)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store.sqlite")
    yield s
    s.close()


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def client(profile, sleeps):
    async def sleep(s: float) -> None:
        sleeps.append(s)

    return DataverseClient(profile, token_provider=FakeTokens(), sleep=sleep, http2=False)
