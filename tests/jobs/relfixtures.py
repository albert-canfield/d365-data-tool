"""A fake Dataverse for the reliability tests: a paged `account` source (FetchXML with
paging cookies), and `contact` creates that behave like the service (a CreateMultiple is
all or nothing; an id that already exists is a duplicate-key error)."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree as ET

import httpx

from d365tool.metadata.models import AttributeMeta, EntityMeta, InMemoryMetadata

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
MORE = "@Microsoft.Dynamics.CRM.morerecords"
COOKIE = "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie"


def _a(name: str, kind: str, **kw: Any) -> AttributeMeta:
    return AttributeMeta(logical_name=name, attribute_type=kind, **kw)


def metadata() -> InMemoryMetadata:
    account = EntityMeta(
        logical_name="account",
        entity_set_name="accounts",
        primary_id_attribute="accountid",
        primary_name_attribute="name",
        attributes={
            a.logical_name: a
            for a in [
                _a("accountid", "Uniqueidentifier", is_primary_id=True),
                _a("name", "String", max_length=160),
                _a("accountnumber", "String", max_length=20),
            ]
        },
    )
    contact = EntityMeta(
        logical_name="contact",
        entity_set_name="contacts",
        primary_id_attribute="contactid",
        attributes={
            a.logical_name: a
            for a in [
                _a("contactid", "Uniqueidentifier", is_primary_id=True),
                _a("lastname", "String", max_length=100),
                _a("emailaddress1", "String", max_length=100),
            ]
        },
    )
    return InMemoryMetadata([account, contact])


def job_yaml(
    *, batch: int = 10, concurrency: int = 1, extra_dest: str = "", checks: str = ""
) -> str:
    return f"""
job: contoso-contacts
sources:
  accounts:
    type: dataverse
    fetchxml: |-
      <fetch>
        <entity name="account">
          <attribute name="accountid" />
          <attribute name="name" />
          <attribute name="accountnumber" />
        </entity>
      </fetch>
{checks}
steps:
- name: people
  sql: SELECT name AS lastname, lower(accountnumber) || '@contoso.com' AS email FROM accounts
destinations:
- name: load
  entity: contact
  from: people
  action: create
  columns:
    lastname: lastname
    emailaddress1: email
  options:
    batch_size: {batch}
    concurrency: {concurrency}
{extra_dest}
"""


class Crash(BaseException):
    """Stands for the process dying: not an Exception, so nothing handles it."""


class FakeServer:
    def __init__(self, n: int, page: int = 25):
        self.n = n
        self.page = page
        self.reads: list[int] = []  # page numbers requested
        self.contacts: dict[str, dict[str, Any]] = {}
        self.no_id_creates = 0
        self.create_calls = 0
        self.duplicate_replies = 0
        self.lookups = 0
        # Called with the call number (1-based) before a CreateMultiple is processed;
        # may return a Response to send instead, or raise.
        self.before_create: Callable[[int], httpx.Response | None] | None = None
        # Called after the records of a CreateMultiple were stored, before replying.
        self.after_create: Callable[[int], None] | None = None
        # Called with the page number before a page is read; may return a Response to send
        # instead, or raise.
        self.before_read: Callable[[int], httpx.Response | None] | None = None

    def account(self, i: int) -> dict[str, Any]:
        return {
            "accountid": str(uuid.UUID(int=i + 1)),
            "name": f"Contoso {i:06d}",
            "accountnumber": f"C{i:06d}",
        }

    def install(self, router: Any) -> None:
        router.get(BASE + "accounts").mock(side_effect=self.read)
        router.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(
            side_effect=self.create
        )
        router.get(url__regex=re.escape(BASE) + r"contacts\(([0-9a-f-]+)\).*").mock(
            side_effect=self.get_one
        )
        router.get(url__regex=re.escape(BASE) + r"contacts(\?.*)?$").mock(side_effect=self.query)

    def read(self, request: httpx.Request) -> httpx.Response:
        root = ET.fromstring(request.url.params["fetchXml"])
        if root.get("aggregate") == "true":
            return httpx.Response(200, json={"value": [{"n": self.n}]})
        page = int(root.get("page", "1"))
        if page > 1:
            assert root.get("paging-cookie") == f'<cookie page="{page - 1}"/>', "bad cookie"
        self.reads.append(page)
        if self.before_read:
            got = self.before_read(page)
            if isinstance(got, httpx.Response):
                return got
        start = (page - 1) * self.page
        end = min(start + self.page, self.n)
        body: dict[str, Any] = {"value": [self.account(i) for i in range(start, end)]}
        if end < self.n:
            inner = quote(quote(f'<cookie page="{page}"/>'))
            body[MORE] = True
            body[COOKIE] = f'<cookie pagenumber="{page + 1}" pagingcookie="{inner}" />'
        return httpx.Response(200, json=body)

    def create(self, request: httpx.Request) -> httpx.Response:
        self.create_calls += 1
        if self.before_create:
            got = self.before_create(self.create_calls)
            if got is not None:
                return got
        targets = json.loads(request.content)["Targets"]
        ids = [t.get("contactid") for t in targets]
        if any(i in self.contacts for i in ids if i):
            self.duplicate_replies += 1
            return httpx.Response(
                412,
                json={"error": {"code": "0x80040237", "message": "Cannot insert duplicate key."}},
            )
        out = []
        for t in targets:
            rid = t.get("contactid")
            if not rid:
                rid = str(uuid.uuid4())
                self.no_id_creates += 1
            self.contacts[rid] = {k: v for k, v in t.items() if not k.startswith("@")}
            out.append(rid)
        if self.after_create:
            self.after_create(self.create_calls)
        return httpx.Response(200, json={"Ids": out})

    def query(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if "fetchXml" in params:
            root = ET.fromstring(params["fetchXml"])
            ids = [v.text or "" for v in root.iter("value")]
            n = sum(1 for i in ids if i in self.contacts)
            return httpx.Response(200, json={"value": [{"n": n}]})
        self.lookups += 1
        ids = re.findall(r"contactid eq ([0-9a-f-]+)", params.get("$filter", ""))
        found = [{"contactid": i} for i in ids if i in self.contacts]
        return httpx.Response(200, json={"value": found})

    def get_one(self, request: httpx.Request) -> httpx.Response:
        rid = re.search(r"contacts\(([0-9a-f-]+)\)", str(request.url)).group(1)  # type: ignore[union-attr]
        rec = self.contacts.get(rid)
        if rec is None:
            return httpx.Response(404, json={"error": {"code": "0x80040217", "message": "nf"}})
        return httpx.Response(200, json=rec)
