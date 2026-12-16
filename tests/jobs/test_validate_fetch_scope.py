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


SUBSCRIPTIONS = """
job: subscriptions
profile: dev
sources:
  subs:
    type: dataverse
    fetchxml: |
      <fetch>
        <entity name="contoso_subscription">
          <attribute name="contoso_name" />
          <filter><condition attribute="statecode" operator="eq" value="0" /></filter>
          <link-entity name="contoso_subscriptionline" from="contoso_subscription"
            to="contoso_subscriptionid" link-type="any">
            <filter>
              <condition attribute="contoso_unitprice" operator="eq" value="0.12" />
              <link-entity name="product" from="productid" to="contoso_product" link-type="any">
                <filter><condition attribute="name" operator="like" value="%surcharge%" /></filter>
              </link-entity>
            </filter>
          </link-entity>
          <link-entity name="contoso_subscriptionline" from="contoso_subscription"
            to="contoso_subscriptionid" link-type="not any">
            <filter type="or">
              <condition attribute="contoso_unitprice" operator="null" />
              <link-entity name="product" from="productid" to="contoso_product"
                link-type="not any">
                <filter><condition attribute="name" operator="like" value="%surcharge%" /></filter>
              </link-entity>
            </filter>
          </link-entity>
        </entity>
      </fetch>
destinations:
- type: csv
  from: subs
  path: ./out.csv
"""


def _contoso_errors(job: str) -> list[str]:
    from d365tool.metadata.models import AttributeMeta, EntityMeta

    def ent(name, pk, *attrs):
        a = {n: AttributeMeta(logical_name=n, attribute_type="String") for n in (pk, *attrs)}
        return EntityMeta(
            logical_name=name, entity_set_name=name + "s", primary_id_attribute=pk, attributes=a
        )

    metas = {
        "contoso_subscription": ent(
            "contoso_subscription", "contoso_subscriptionid", "contoso_name", "statecode"
        ),
        "contoso_subscriptionline": ent(
            "contoso_subscriptionline",
            "contoso_subscriptionlineid",
            "contoso_subscription",
            "contoso_product",
            "contoso_unitprice",
        ),
        "product": ent("product", "productid", "name"),
    }

    async def entity_of(name):
        return metas.get(name.lower())

    found = asyncio.run(validate_job(load_job(job), entity_of=entity_of))
    return [f.message for f in found if f.level == "error"]


def test_links_inside_filters_are_checked_against_their_own_entity():
    assert _contoso_errors(SUBSCRIPTIONS) == []
    bad = SUBSCRIPTIONS.replace('to="contoso_product" link-type="any"', 'to="nope" link-type="any"')
    assert _contoso_errors(bad) == [
        "link-entity product: contoso_subscriptionline has no attribute 'nope' (to)"
    ]
    bad = SUBSCRIPTIONS.replace(
        '<filter><condition attribute="name" operator="like"',
        '<filter><condition attribute="contoso_unitprice" operator="like"',
        1,
    )
    assert _contoso_errors(bad) == ["product has no attribute 'contoso_unitprice' (condition)"]


def test_unknown_link_types_and_aliases_are_errors():
    bad = SUBSCRIPTIONS.replace('link-type="not any">', 'link-type="sideways">', 1)
    assert "link-entity contoso_subscriptionline: unknown link-type 'sideways'" in (
        _contoso_errors(bad)
    )
    bad = SUBSCRIPTIONS.replace(
        '<condition attribute="statecode"', '<condition entityname="zz" attribute="statecode"'
    )
    assert _contoso_errors(bad) == ["condition statecode: no link-entity has the alias 'zz'"]


def test_filtering_links_get_no_alias_when_prepared():
    from d365tool.jobs.dvsource import prepare_fetch

    xml = load_job(SUBSCRIPTIONS).sources["subs"].fetchxml
    root, shape = prepare_fetch(xml, lambda n: None)
    assert [c.name for c in shape.columns] == ["contoso_name"]
    assert all(link.get("alias") is None for link in root.iter("link-entity"))
