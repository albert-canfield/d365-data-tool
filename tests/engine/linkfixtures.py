"""A fake Dataverse for queries sorted on a linked table: such a query is paged by page
number and silently ends at the legacy limit, while one sorted on the root table is paged
with a cookie and has no limit (like the service)."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree as ET

import httpx

from d365tool import fetchpaging
from d365tool.metadata.models import AttributeMeta, EntityMeta, InMemoryMetadata, RelationshipMeta

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
MORE = "@Microsoft.Dynamics.CRM.morerecords"
COOKIE = "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie"
FORMATTED = "@OData.Community.Display.V1.FormattedValue"
# How the service decides (kept before a test can replace it).
LEGACY = fetchpaging.needs_rewrite


def _a(name: str, kind: str, **kw: Any) -> AttributeMeta:
    return AttributeMeta(logical_name=name, attribute_type=kind, **kw)


def metadata() -> InMemoryMetadata:
    contact = EntityMeta(
        logical_name="contact",
        entity_set_name="contacts",
        primary_id_attribute="contactid",
        primary_name_attribute="fullname",
        attributes={
            a.logical_name: a
            for a in [
                _a("contactid", "Uniqueidentifier", is_primary_id=True),
                _a("fullname", "String", is_primary_name=True),
                _a("parentcustomerid", "Customer", targets=["account"]),
            ]
        },
        many_to_one=[
            RelationshipMeta(
                schema_name="contact_customer_accounts",
                referenced_entity="account",
                referenced_attribute="accountid",
                referencing_entity="contact",
                referencing_attribute="parentcustomerid",
                referencing_navigation_property="parentcustomerid_account",
                referenced_navigation_property="contact_customer_accounts",
            )
        ],
    )
    account = EntityMeta(
        logical_name="account",
        entity_set_name="accounts",
        primary_id_attribute="accountid",
        primary_name_attribute="name",
        attributes={
            a.logical_name: a
            for a in [
                _a("accountid", "Uniqueidentifier", is_primary_id=True),
                _a("name", "String", is_primary_name=True),
                _a("numberofemployees", "Integer"),
            ]
        },
        one_to_many=contact.many_to_one,
    )
    return InMemoryMetadata([contact, account])


def guid(i: int) -> str:
    return f"00000000-0000-0000-0000-{i + 1:012d}"


class LinkedSortServer:
    """`contacts` joined to their account; the account names run opposite to the ids.

    With `group` > 1 that many neighbouring contacts share an account name (odd ones in
    upper case, which DISTINCT treats as the same name). A `distinct` request returns the
    selected columns de-duplicated, like the service."""

    def __init__(self, n: int, group: int = 1):
        self.n = n
        self.group = group
        self.requests: list[ET.Element] = []

    def record(self, i: int) -> dict[str, Any]:
        name = f"Account {(self.n - i) // self.group:06d}"
        return {
            "contactid": guid(i),
            "fullname": f"Contact {i:06d}",
            "_parentcustomerid_value": guid(10_000 + i),
            "a.name": name.upper() if self.group > 1 and i % 2 else name,
            "a.numberofemployees": i % 7,
        }

    @staticmethod
    def selected(root: ET.Element) -> list[str]:
        entity = root.find("entity")
        assert entity is not None
        keys = [a.get("name", "") for a in entity.findall("attribute")]
        for link in entity.iter("link-entity"):
            keys += [f"{link.get('alias')}.{a.get('name')}" for a in link.findall("attribute")]
        return keys

    def __call__(self, request: httpx.Request) -> httpx.Response:
        root = ET.fromstring(request.url.params["fetchXml"])
        self.requests.append(root)
        page = int(root.get("page", "1"))
        top = root.get("top")
        size = int(top or root.get("count") or fetchpaging.DEFAULT_PAGE)
        legacy = LEGACY(root)
        rows = [self.record(i) for i in range(self.n)]
        if root.get("distinct") == "true":
            keys = self.selected(root)
            seen: set[tuple[Any, ...]] = set()
            unique = []
            for r in rows:
                k = tuple(str(r.get(c)).casefold() for c in keys)
                if k not in seen:
                    seen.add(k)
                    unique.append({c: r.get(c) for c in keys})
            rows = unique
        if legacy:
            # The service sorts these itself (here on the account name, descending or not).
            desc = any(o.get("descending") == "true" for o in root.iter("order"))
            rows.sort(key=lambda r: r["a.name"].casefold(), reverse=desc)
        limit = min(len(rows), fetchpaging.LEGACY_LIMIT) if legacy else len(rows)
        start = (page - 1) * size
        end = min(start + size, limit)
        body: dict[str, Any] = {"value": rows[start:end]}
        if end < limit and not top:
            body[MORE] = True
            if not legacy:
                inner = quote(quote(f'<cookie page="{page}"/>'))
                body[COOKIE] = f'<cookie pagenumber="{page + 1}" pagingcookie="{inner}" />'
        return httpx.Response(200, json=body)
