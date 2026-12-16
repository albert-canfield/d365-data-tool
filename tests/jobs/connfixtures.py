"""Metadata and helpers for the connector job tests (generic contoso data)."""

from __future__ import annotations

import sqlite3
from typing import Any

from d365tool.config import Profile
from d365tool.jobs import load_job
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.metadata.models import (
    AlternateKeyMeta,
    AttributeMeta,
    EntityMeta,
    InMemoryMetadata,
    OptionMeta,
    RelationshipMeta,
)

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
C1 = "11111111-0000-0000-0000-000000000001"
C2 = "11111111-0000-0000-0000-000000000002"
C3 = "11111111-0000-0000-0000-000000000003"
A1 = "22222222-0000-0000-0000-000000000001"


def _a(name: str, kind: str, **kw: Any) -> AttributeMeta:
    return AttributeMeta(logical_name=name, attribute_type=kind, **kw)


def contact() -> EntityMeta:
    attrs = [
        _a("contactid", "Uniqueidentifier", is_primary_id=True),
        _a("firstname", "String", max_length=50),
        _a("lastname", "String", max_length=50, is_primary_name=True),
        _a("emailaddress1", "String", max_length=100),
        _a("parentcustomerid", "Customer", targets=["account", "contact"]),
        _a("new_accountid", "Lookup", targets=["account"]),
        _a(
            "statecode",
            "State",
            is_valid_for_create=False,
            options=[OptionMeta(value=0, label="Active"), OptionMeta(value=1, label="Inactive")],
        ),
        _a("createdon", "DateTime", is_valid_for_create=False, is_valid_for_update=False),
        _a("ownerid", "Owner", targets=["systemuser", "team"]),
        _a("owneridtype", "EntityName"),
        _a("entityimage", "Virtual", attribute_type_name="ImageType"),
    ]
    return EntityMeta(
        logical_name="contact",
        entity_set_name="contacts",
        primary_id_attribute="contactid",
        primary_name_attribute="lastname",
        attributes={a.logical_name: a for a in attrs},
        keys=[AlternateKeyMeta(logical_name="new_contact_email", key_attributes=["emailaddress1"])],
        many_to_one=[
            RelationshipMeta(
                schema_name="contact_customer_accounts",
                referenced_entity="account",
                referenced_attribute="accountid",
                referencing_entity="contact",
                referencing_attribute="parentcustomerid",
                referencing_navigation_property="parentcustomerid_account",
            )
        ],
        change_tracking_enabled=True,
    )


def account() -> EntityMeta:
    return EntityMeta(
        logical_name="account",
        entity_set_name="accounts",
        primary_id_attribute="accountid",
        attributes={
            "accountid": _a("accountid", "Uniqueidentifier", is_primary_id=True),
            "name": _a("name", "String", is_primary_name=True),
        },
        change_tracking_enabled=False,
    )


def metadata() -> InMemoryMetadata:
    return InMemoryMetadata([contact(), account()])


async def go(yaml_text, store, client, workdir, tmp_path, *, meta=None, profile=None, **kw):
    opts_kw = {k: v for k, v in kw.items() if k != "connect"}
    opts = RunOptions(base_dir=workdir, log_root=tmp_path / "logs", **opts_kw)
    return await run_job(
        load_job(yaml_text),
        profile_name="dev",
        profile=profile or Profile(url="https://org.crm.dynamics.com", allow_writes=True),
        store=store,
        client=client,
        options=opts,
        metadata=meta or metadata(),
        connect=kw.get("connect"),
    )


def table(rep, name):
    con = sqlite3.connect(rep.database)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
    finally:
        con.close()
