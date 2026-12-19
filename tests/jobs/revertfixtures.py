"""A fake Dataverse for the revert tests: `account` records with versions (`@odata.etag`),
read with FetchXML, written through `$batch` (create with or without an id, PATCH and DELETE
with `If-Match`: a version that moved on is refused with 412, a missing record with 404)
and CreateMultiple / UpdateMultiple / UpsertMultiple."""

from __future__ import annotations

import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import httpx

from d365tool.metadata.models import (
    AttributeMeta,
    EntityMeta,
    InMemoryMetadata,
    OptionMeta,
    RelationshipMeta,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from write.batchfake import Part, parse_parts, respond  # noqa: E402

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
A1 = "a1000000-0000-0000-0000-000000000001"
A2 = "a1000000-0000-0000-0000-000000000002"
A3 = "a1000000-0000-0000-0000-000000000003"
A9 = "a1000000-0000-0000-0000-000000000009"
C1 = "c1000000-0000-0000-0000-000000000001"
C2 = "c1000000-0000-0000-0000-000000000002"
LOOKUP = "@Microsoft.Dynamics.CRM.lookuplogicalname"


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
                _a("name", "String", max_length=160, is_primary_name=True),
                _a("creditlimit", "Money"),
                _a("telephone1", "String", max_length=50),
                _a("primarycontactid", "Lookup", targets=["contact"]),
                _a(
                    "statecode",
                    "State",
                    options=[
                        OptionMeta(value=0, label="Active"),
                        OptionMeta(value=1, label="Inactive"),
                    ],
                ),
                _a("statuscode", "Status", options=[OptionMeta(value=1, label="Active", state=0)]),
                _a("createdon", "DateTime", is_valid_for_create=False, is_valid_for_update=False),
                _a("versionnumber", "BigInt", is_valid_for_create=False, is_valid_for_update=False),
            ]
        },
        many_to_one=[
            RelationshipMeta(
                schema_name="account_primary_contact",
                referenced_entity="contact",
                referenced_attribute="contactid",
                referencing_entity="account",
                referencing_attribute="primarycontactid",
                referencing_navigation_property="primarycontactid",
            )
        ],
    )
    contact = EntityMeta(
        logical_name="contact",
        entity_set_name="contacts",
        primary_id_attribute="contactid",
        primary_name_attribute="fullname",
        attributes={
            "contactid": _a("contactid", "Uniqueidentifier", is_primary_id=True),
            "fullname": _a("fullname", "String", is_primary_name=True),
        },
    )
    return InMemoryMetadata([account, contact])


def update_job(extra: str = "") -> str:
    return f"""
job: limits
profile: dev
sources:
  input:
    type: csv
    path: ./in.csv
destinations:
- name: limits
  entity: account
  from: input
  action: update
  match: {{primary_key: accountid}}
  columns:
    accountid: accountid
    creditlimit: limit
    telephone1: phone
  options: {{batch_size: 10, concurrency: 1}}
  errors: {{mode: redirect}}
{extra}"""


CREATE_JOB = """
job: new-accounts
profile: dev
sources:
  input:
    type: csv
    path: ./new.csv
destinations:
- name: new
  entity: account
  from: input
  action: create
  columns:
    name: name
    creditlimit: limit
  options: {batch_size: 10, concurrency: 1}
"""

DELETE_JOB = """
job: drop-accounts
profile: dev
sources:
  input:
    type: csv
    path: ./gone.csv
destinations:
- name: drop
  entity: account
  from: input
  action: delete
  match: {primary_key: accountid}
  columns:
    accountid: accountid
  options: {batch_size: 10, concurrency: 1}
"""

UPSERT_JOB = """
job: sync-accounts
profile: dev
sources:
  input:
    type: csv
    path: ./sync.csv
destinations:
- name: sync
  entity: account
  from: input
  action: upsert
  match: {primary_key: accountid}
  columns:
    accountid: accountid
    name: name
    creditlimit: limit
  options: {batch_size: 10, concurrency: 1}
"""


def write_csv(folder: Path, name: str, rows: list[dict[str, Any]]) -> None:
    cols = list(rows[0])
    lines = [",".join(cols)] + [",".join(str(r.get(c, "")) for c in cols) for r in rows]
    (folder / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


class Service:
    """The fake service; `rows` is the `account` table (id -> values, `v` its version)."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {
            A1: {"accountid": A1, "name": "Contoso A", "creditlimit": 1000.0,
                 "telephone1": "555-0101", "_primarycontactid_value": C1, "v": 10},
            A2: {"accountid": A2, "name": "Contoso B", "creditlimit": 2000.0,
                 "telephone1": None, "_primarycontactid_value": None, "v": 20},
            A3: {"accountid": A3, "name": "Contoso C", "creditlimit": 3000.0,
                 "telephone1": "555-0103", "_primarycontactid_value": C2, "v": 30,
                 "statecode": 0, "statuscode": 1},
        }  # fmt: skip
        self.parts: list[Part] = []
        self.multiple: list[tuple[str, dict[str, Any]]] = []
        self.reads = 0

    def install(self, router: Any) -> None:
        router.get(BASE + "accounts").mock(side_effect=self.read)
        router.post(BASE + "$batch").mock(side_effect=self.batch)
        for msg in ("CreateMultiple", "UpdateMultiple", "UpsertMultiple"):
            router.post(f"{BASE}accounts/Microsoft.Dynamics.CRM.{msg}").mock(
                side_effect=self._multiple(msg)
            )

    def etag(self, rid: str) -> str:
        return f'W/"{self.rows[rid]["v"]}"'

    def edit(self, rid: str, **values: Any) -> None:
        """Someone else changes a record (its version moves on)."""
        self.rows[rid].update(values)
        self.rows[rid]["v"] += 1

    def _out(self, r: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in r.items() if k != "v" and v is not None}
        if out.get("_primarycontactid_value"):
            out["_primarycontactid_value" + LOOKUP] = "contact"
        out["versionnumber"] = r["v"]
        out["@odata.etag"] = f'W/"{r["v"]}"'
        return out

    def read(self, request: httpx.Request) -> httpx.Response:
        self.reads += 1
        root = ET.fromstring(request.url.params["fetchXml"])
        cond = root.find(".//condition[@operator='in']")
        if cond is None:
            return httpx.Response(200, json={"value": [self._out(r) for r in self.rows.values()]})
        wanted = {(v.text or "").lower() for v in cond.findall("value")}
        got = [self._out(r) for rid, r in self.rows.items() if rid in wanted]
        return httpx.Response(200, json={"value": got})

    def _apply(self, rid: str, body: dict[str, Any]) -> None:
        r = self.rows[rid]
        for k, v in body.items():
            if k.startswith("@"):
                continue
            if k.endswith("@odata.bind"):
                nav = k[: -len("@odata.bind")]
                m = re.search(r"\(([0-9a-f-]+)\)", v or "")
                r[f"_{nav}_value"] = m.group(1) if m else None
            else:
                r[k] = v

    def create(self, body: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        rid = str(body.get("accountid") or uuid.uuid4())
        if rid in self.rows:
            return 400, {}, {"error": {"code": "0x80040237", "message": "duplicate key"}}
        self.rows[rid] = {"accountid": rid, "name": None, "creditlimit": None, "telephone1": None,
                          "_primarycontactid_value": None, "v": 1}  # fmt: skip
        self._apply(rid, body)
        return 204, {"OData-EntityId": f"{BASE}accounts({rid})"}, None

    def batch(self, request: httpx.Request) -> httpx.Response:
        parts = parse_parts(request)
        self.parts += parts
        return respond([self._part(p) for p in parts])

    def _part(self, p: Part) -> tuple[int, dict[str, str], Any]:
        if p.method == "POST" and p.path == "accounts":
            return self.create(p.body or {})
        m = re.fullmatch(r"accounts\(([0-9a-f-]+)\)", p.path)
        assert m, p
        rid = m.group(1)
        want = p.headers.get("If-Match")
        if rid not in self.rows:
            if p.method == "PATCH" and not want:
                return self.create({**(p.body or {}), "accountid": rid})
            return 404, {}, {"error": {"code": "0x80040217", "message": "Does Not Exist"}}
        if want and want != "*" and want != self.etag(rid):
            return 412, {}, {"error": {"code": "0x80060882", "message": "version mismatch"}}
        if p.method == "DELETE":
            del self.rows[rid]
            return 204, {}, None
        self._apply(rid, p.body or {})
        self.rows[rid]["v"] += 1
        return 204, {}, None

    def _multiple(self, msg: str):
        def handler(request: httpx.Request) -> httpx.Response:
            ids = []
            for t in json.loads(request.content)["Targets"]:
                self.multiple.append((msg, t))
                body = {k: v for k, v in t.items() if not k.startswith("@")}
                rid = body.get("accountid")
                if msg == "CreateMultiple" or (msg == "UpsertMultiple" and rid not in self.rows):
                    _, hdrs, _ = self.create(body)
                    ids.append(hdrs["OData-EntityId"].rsplit("(", 1)[1].rstrip(")"))
                else:
                    self._apply(rid, body)
                    self.rows[rid]["v"] += 1
                    ids.append(rid)
            if msg == "UpdateMultiple":
                return httpx.Response(204)
            return httpx.Response(200, json={"Ids": ids})

        return handler

    def of(self, method: str) -> list[Part]:
        return [p for p in self.parts if p.method == method]
