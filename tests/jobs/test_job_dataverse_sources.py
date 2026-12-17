from __future__ import annotations

import json
import sqlite3

import httpx
import pytest
import respx
from conftest import FakeTokens
from connfixtures import A1, BASE, C1, C2, go, table

from d365tool.client import DataverseClient
from d365tool.config import Profile
from d365tool.store import Store

AUD1 = "33333333-0000-0000-0000-000000000001"
AUD2 = "33333333-0000-0000-0000-000000000002"
F = "@OData.Community.Display.V1.FormattedValue"


@pytest.fixture
def workdir(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    return d


AUDIT_JOB = """
job: contact-audit
vars: {since: "2024-01-01"}
sources:
  history:
    type: dataverse_audit
    entity: contact
    since: ":since"
    until: "2024-02-01T00:00:00Z"
    operations: [create, update]
"""


async def test_audit_rows_per_changed_attribute(store, client, workdir, tmp_path):
    def audits(request: httpx.Request) -> httpx.Response:
        f = request.url.params["$filter"]
        assert f == (
            "objecttypecode eq 'contact' and createdon ge 2024-01-01T00:00:00Z and "
            "createdon lt 2024-02-01T00:00:00+00:00 and (operation eq 1 or operation eq 2)"
        )
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "auditid": AUD1,
                        "createdon": "2024-01-05T10:00:00Z",
                        "operation": 2,
                        "operation" + F: "Update",
                        "action": 2,
                        "_objectid_value": C1,
                        "_userid_value": A1,
                        "_userid_value" + F: "Dana Admin",
                    },
                    {"auditid": AUD2, "createdon": "2024-01-06T10:00:00Z", "operation": 1},
                ]
            },
        )

    details = {
        AUD1: {
            "AuditDetail": {
                "@odata.type": "#Microsoft.Dynamics.CRM.AttributeAuditDetail",
                "OldValue": {
                    "firstname": "Ann",
                    "_parentcustomerid_value": C2,
                    "_parentcustomerid_value" + F: "Bea",
                },
                "NewValue": {"firstname": "Anne", "statecode": 1, "statecode" + F: "Inactive"},
            }
        },
        AUD2: {"AuditDetail": {"@odata.type": "#Microsoft.Dynamics.CRM.AuditDetail"}},
    }

    def detail(request: httpx.Request) -> httpx.Response:
        aid = request.url.path.split("audits(")[1].split(")")[0]
        return httpx.Response(200, json=details[aid])

    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + "audits").mock(side_effect=audits)
        router.get(
            url__regex=r".*/audits\([0-9a-f-]+\)/Microsoft\.Dynamics\.CRM\.RetrieveAuditDetails\(\)"
        ).mock(side_effect=detail)
        rep = await go(AUDIT_JOB, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    rows = table(rep, "history")
    changed = {r["attribute"]: r for r in rows if r["audit_id"] == AUD1}
    assert set(changed) == {"firstname", "parentcustomerid", "statecode"}
    assert (
        changed["firstname"]["old_value"] == "Ann" and changed["firstname"]["new_value"] == "Anne"
    )
    assert changed["parentcustomerid"]["old_label"] == "Bea"
    assert changed["statecode"]["new_label"] == "Inactive"
    assert changed["firstname"]["user_name"] == "Dana Admin"
    assert changed["firstname"]["operation"] == "Update"
    assert [r["attribute"] for r in rows if r["audit_id"] == AUD2] == [None]
    assert rep.sources["history"]["detail_requests"] == 2


async def test_audit_attribute_filter_and_no_details(store, client, workdir, tmp_path):
    job = AUDIT_JOB.replace(
        "operations: [create, update]", "attributes: [firstname]\n    details: false"
    )
    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + "audits").mock(
            return_value=httpx.Response(200, json={"value": [{"auditid": AUD1}]})
        )
        rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "ok" and table(rep, "history") == []


METADATA_JOB = """
job: docs
sources:
  attrs:
    type: dataverse_metadata
    kind: attributes
    entities: [contact]
  opts:
    type: dataverse_metadata
    kind: optionsets
    entities: [contact]
  rels:
    type: dataverse_metadata
    kind: relationships
    entities: [contact]
  keys:
    type: dataverse_metadata
    kind: keys
    entities: [contact]
  ents:
    type: dataverse_metadata
    kind: entities
steps:
  - name: lookups
    sql: SELECT logical_name, targets FROM attrs WHERE attribute_type IN ('Lookup', 'Customer')
"""


async def test_metadata_tables(store, client, workdir, tmp_path):
    rep = await go(METADATA_JOB, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    assert table(rep, "lookups") == [
        {"logical_name": "new_accountid", "targets": "account"},
        {"logical_name": "parentcustomerid", "targets": "account,contact"},
    ]
    assert [(r["attribute"], r["label"]) for r in table(rep, "opts")] == [
        ("statecode", "Active"),
        ("statecode", "Inactive"),
    ]
    assert table(rep, "rels")[0]["navigation_property"] == "parentcustomerid_account"
    assert table(rep, "keys") == [
        {"entity": "contact", "key_name": "new_contact_email", "key_attributes": "emailaddress1"}
    ]
    ents = {r["logical_name"]: r for r in table(rep, "ents")}
    assert ents["contact"]["change_tracking_enabled"] == 1
    assert ents["account"]["change_tracking_enabled"] == 0


async def test_metadata_unknown_entity(store, client, workdir, tmp_path):
    job = "job: d\nsources:\n  a: {type: dataverse_metadata, kind: keys, entities: [nope]}\n"
    rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "failed" and "no entity 'nope'" in rep.errors[0]


# Profile overrides

PROD = "https://prod.crm.dynamics.com/api/data/v9.2/"
COPY_JOB = """
job: copy-contacts
profile: dev
cross_environment: true
sources:
  rows:
    type: dataverse
    profile: prod
    fetchxml: |
      <fetch><entity name="contact"><attribute name="contactid"/><attribute name="firstname"/>
      <attribute name="parentcustomerid"/></entity></fetch>
destinations:
  - entity: contact
    from: rows
    action: upsert
    match: {primary_key: contactid}
    columns:
      contactid: contactid
      firstname: firstname
      parentcustomerid: {column: parentcustomerid, target_from: parentcustomeridtype}
"""


@pytest.fixture
def connector(tmp_path):
    opened = []

    async def nosleep(s):
        pass

    def connect(name):
        prof = Profile(url=f"https://{name}.crm.dynamics.com", allow_writes=name != "readonly")
        c = DataverseClient(prof, token_provider=FakeTokens(), sleep=nosleep, http2=False)
        s = Store(tmp_path / f"{name}.sqlite")
        opened.append((name, c, s))
        return prof, c, s

    connect.opened = opened
    return connect


def _prod_rows(request: httpx.Request) -> httpx.Response:
    assert "parentcustomerid" in request.url.params["fetchXml"]
    return httpx.Response(
        200,
        json={
            "value": [
                {
                    "contactid": C1,
                    "firstname": "Ann",
                    "_parentcustomerid_value": A1,
                    "_parentcustomerid_value@Microsoft.Dynamics.CRM.lookuplogicalname": "account",
                }
            ]
        },
    )


async def test_source_profile_override_reads_the_other_environment(
    store, client, workdir, tmp_path, connector
):
    writes = []

    def upsert(request: httpx.Request) -> httpx.Response:
        writes.append(json.loads(request.content)["Targets"])
        return httpx.Response(204)

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        prod = router.get(PROD + "contacts").mock(side_effect=_prod_rows)
        router.post(BASE + "contacts/Microsoft.Dynamics.CRM.UpsertMultiple").mock(
            side_effect=upsert
        )
        rep = await go(COPY_JOB, store, client, workdir, tmp_path, connect=connector)
    assert rep.status == "ok", rep.errors
    assert prod.call_count == 1 and rep.sources["rows"]["profile"] == "prod"
    assert table(rep, "rows")[0]["parentcustomeridtype"] == "account"
    target = writes[0][0]
    assert target["contactid"] == C1
    assert target["parentcustomerid_account@odata.bind"] == f"/accounts({A1})"
    # The extra client and store are closed after the run.
    assert [n for n, _, _ in connector.opened] == ["prod"]
    with pytest.raises(sqlite3.ProgrammingError):
        connector.opened[0][2].kv_get("x")


async def test_destination_profile_override_writes_there(
    store, client, workdir, tmp_path, connector
):
    job = COPY_JOB.replace("    profile: prod\n", "").replace(
        "  - entity: contact\n", "  - entity: contact\n    profile: target\n"
    )
    target_writes = []
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(BASE + "contacts").mock(side_effect=_prod_rows)
        router.post(
            "https://target.crm.dynamics.com/api/data/v9.2/contacts/Microsoft.Dynamics.CRM.UpsertMultiple"
        ).mock(side_effect=lambda r: target_writes.append(r) or httpx.Response(204))
        rep = await go(job, store, client, workdir, tmp_path, connect=connector)
    assert rep.status == "ok", rep.errors
    assert len(target_writes) == 1


async def test_read_only_destination_profile_runs_dry(store, client, workdir, tmp_path, connector):
    job = COPY_JOB.replace("  - entity: contact\n", "  - entity: contact\n    profile: readonly\n")
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(PROD + "contacts").mock(side_effect=_prod_rows)
        router.get("https://readonly.crm.dynamics.com/api/data/v9.2/contacts").respond(
            json={"value": []}
        )
        rep = await go(job, store, client, workdir, tmp_path, connect=connector)
    assert rep.dry_run and rep.dry_reason == "read_only" and rep.read_only == ["readonly"]
    assert rep.status == "planned", rep.errors
    assert not [c for c in router.calls if c.request.method != "GET"]
    assert connector.opened[0][0] == "readonly"


def test_job_lists_profiles():
    from d365tool.jobs import load_job

    assert load_job(COPY_JOB).profiles() == {"prod"}
