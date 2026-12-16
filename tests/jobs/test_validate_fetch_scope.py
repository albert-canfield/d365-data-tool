"""FetchXML validation checks each condition against the entity whose filter holds it."""

import asyncio

from d365tool.jobs import load_job
from d365tool.jobs.validate import validate_job

JOB = """
job: nested-links
profile: dev
sources:
  lines:
    type: dataverse
    fetchxml: |
      <fetch>
        <entity name="contact">
          <attribute name="fullname" />
          <filter><condition attribute="statecode" operator="eq" value="0" /></filter>
          <link-entity name="account" from="accountid" to="parentcustomerid" alias="acc">
            <filter><condition attribute="name" operator="not-null" /></filter>
            <link-entity name="systemuser" from="systemuserid" to="ownerid" alias="own">
              <filter><condition attribute="isdisabled" operator="eq" value="0" /></filter>
            </link-entity>
          </link-entity>
          <filter><condition entityname="own" attribute="domainname" operator="not-null" /></filter>
        </entity>
      </fetch>
destinations:
- type: csv
  from: lines
  path: ./out.csv
"""


def _meta():
    from d365tool.metadata.models import AttributeMeta, EntityMeta

    def ent(name, set_name, pk, *attrs):
        a = {n: AttributeMeta(logical_name=n, attribute_type="String") for n in (pk, *attrs)}
        return EntityMeta(
            logical_name=name, entity_set_name=set_name, primary_id_attribute=pk, attributes=a
        )

    return {
        "contact": ent(
            "contact", "contacts", "contactid", "fullname", "statecode", "parentcustomerid"
        ),
        "account": ent("account", "accounts", "accountid", "name", "ownerid"),
        "systemuser": ent("systemuser", "systemusers", "systemuserid", "isdisabled", "domainname"),
    }


def _errors(fetch_job: str) -> list[str]:
    metas = _meta()

    async def entity_of(name):
        return metas.get(name.lower())

    found = asyncio.run(validate_job(load_job(fetch_job), entity_of=entity_of))
    return [f.message for f in found if f.level == "error"]


def test_nested_link_conditions_are_checked_against_their_own_entity():
    assert _errors(JOB) == []


def test_a_wrong_attribute_is_reported_once_on_the_right_entity():
    bad = JOB.replace('attribute="isdisabled"', 'attribute="nope"')
    assert _errors(bad) == ["systemuser has no attribute 'nope' (condition)"]


def test_entityname_conditions_use_the_aliased_entity():
    bad = JOB.replace('entityname="own" attribute="domainname"', 'entityname="own" attribute="x"')
    assert _errors(bad) == ["systemuser has no attribute 'x' (condition)"]


def test_link_to_is_checked_against_the_parent():
    bad = JOB.replace('to="parentcustomerid"', 'to="missing"')
    assert any("contact has no attribute 'missing' (to)" in e for e in _errors(bad))
