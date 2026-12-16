"""Queries sorted on a linked table must not stop at Dataverse's 50,000-row legacy limit."""

import xml.etree.ElementTree as ET

import httpx
import pytest
import respx

from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile
from d365tool.fetchpaging import (
    PagingLimitError,
    SortKey,
    make_cookie_pageable,
    needs_rewrite,
    stopped_at_legacy_limit,
)

LINKED_SORT = """
<fetch useraworderby="true">
  <entity name="new_line">
    <attribute name="new_lineid" />
    <order attribute="new_billing" descending="true" />
    <link-entity name="contact" from="contactid" to="new_contact" alias="con">
      <attribute name="fullname" />
    </link-entity>
    <order entityname="con" attribute="contactid" />
    <link-entity name="account" from="accountid" to="new_account">
      <order attribute="name" />
    </link-entity>
  </entity>
</fetch>
"""


def test_detects_queries_dataverse_pages_by_number():
    assert needs_rewrite(ET.fromstring(LINKED_SORT))
    plain = "<fetch><entity name='contact'><order attribute='fullname'/></entity></fetch>"
    assert not needs_rewrite(ET.fromstring(plain))
    agg = "<fetch aggregate='true' useraworderby='true'><entity name='contact'/></fetch>"
    assert not needs_rewrite(ET.fromstring(agg))


def test_rewrite_sorts_on_primary_id_and_keeps_the_original_sort():
    root = ET.fromstring(LINKED_SORT)
    keys = make_cookie_pageable(root, "new_lineid")
    assert keys == [
        SortKey(None, "new_billing", True),
        SortKey("con", "contactid", False),
        SortKey("account", "name", False),
    ]
    assert root.get("useraworderby") is None
    orders = [(o.get("attribute"), o.get("entityname")) for o in root.iter("order")]
    assert orders == [("new_lineid", None)]
    entity = root.find("entity")
    names = [a.get("name") for a in entity.findall("attribute")]
    assert "new_billing" in names  # added so the staged rows can be sorted
    con = next(e for e in entity.iter("link-entity") if e.get("alias") == "con")
    assert "contactid" in [a.get("name") for a in con.findall("attribute")]
    assert keys[1].column == "con.contactid"


def test_detects_a_read_that_stopped_at_the_limit():
    assert stopped_at_legacy_limit(50_000, 5_000, 5_000, False, None)
    assert not stopped_at_legacy_limit(50_000, 5_000, 5_000, False, "<cookie/>")
    assert not stopped_at_legacy_limit(49_000, 4_000, 5_000, False, None)
    assert not stopped_at_legacy_limit(20_000, 5_000, 5_000, False, None)


@respx.mock
async def test_client_raises_instead_of_returning_a_truncated_result():
    profile = Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI)

    class Tokens:
        async def get_token(self):
            return "t"

    page = {"value": [{"id": i} for i in range(5000)]}
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] < 10:
            return httpx.Response(
                200,
                json={
                    **page,
                    "@Microsoft.Dynamics.CRM.morerecords": True,
                    "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": None,
                },
            )
        return httpx.Response(200, json=page)  # page 10: no "more", no cookie

    respx.get("https://org.crm.dynamics.com/api/data/v9.2/new_lines").mock(side_effect=handler)
    async with DataverseClient(profile, token_provider=Tokens(), http2=False) as c:
        with pytest.raises(PagingLimitError, match="50,000"):
            async for _ in c.fetchxml("new_lines", "<fetch><entity name='new_line'/></fetch>"):
                pass
