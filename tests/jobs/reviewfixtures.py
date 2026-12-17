"""An account table and a fake Dataverse that answers current-value reads, for the review
(before -> after) tests."""

from __future__ import annotations

from typing import Any
from xml.etree import ElementTree as ET

import httpx

from d365tool.metadata.models import (
    AlternateKeyMeta,
    AttributeMeta,
    EntityMeta,
    InMemoryMetadata,
    OptionMeta,
    RelationshipMeta,
)

URL = "https://contoso.crm.dynamics.com"
API = URL + "/api/data/v9.2/"
FORMATTED = "@OData.Community.Display.V1.FormattedValue"


def gid(n: int, prefix: str = "a") -> str:
    return f"{prefix * 8}-0000-0000-0000-{n:012d}"


C1, C2 = gid(1, "c"), gid(2, "c")


def _a(name: str, kind: str, **kw: Any) -> AttributeMeta:
    return AttributeMeta(logical_name=name, attribute_type=kind, **kw)


def entities() -> list[EntityMeta]:
    account = EntityMeta(
        logical_name="account",
        entity_set_name="accounts",
        primary_id_attribute="accountid",
        primary_name_attribute="name",
        attributes={
            a.logical_name: a
            for a in [
                _a("accountid", "Uniqueidentifier", is_primary_id=True),
                _a("name", "String", is_primary_name=True, max_length=160),
                _a("accountnumber", "String", max_length=20),
                _a("revenue", "Money"),
                _a(
                    "industrycode",
                    "Picklist",
                    options=[
                        OptionMeta(value=1, label="Accounting"),
                        OptionMeta(value=2, label="Agriculture"),
                    ],
                ),
                _a("primarycontactid", "Lookup", targets=["contact"]),
                _a(
                    "statecode",
                    "State",
                    options=[
                        OptionMeta(value=0, label="Active"),
                        OptionMeta(value=1, label="Inactive"),
                    ],
                ),
                _a(
                    "statuscode",
                    "Status",
                    options=[
                        OptionMeta(value=1, label="Active", state=0),
                        OptionMeta(value=2, label="Inactive", state=1),
                    ],
                ),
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
        keys=[AlternateKeyMeta(logical_name="accountnumber_key", key_attributes=["accountnumber"])],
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
    return [account, contact]


def metadata() -> InMemoryMetadata:
    return InMemoryMetadata(entities())


def account(n: int, **kw: Any) -> dict[str, Any]:
    """A current account record as the Web API returns it (with annotations)."""
    rec: dict[str, Any] = {
        "accountid": gid(n),
        "name": f"Account {n}",
        "accountnumber": f"AC{n:04d}",
        "revenue": 100.0,
        "industrycode": 1,
        "industrycode" + FORMATTED: "Accounting",
        "_primarycontactid_value": C1,
        "_primarycontactid_value" + FORMATTED: "Avery Howard",
        "_primarycontactid_value@Microsoft.Dynamics.CRM.lookuplogicalname": "contact",
        "statecode": 0,
        "statuscode": 1,
    }
    rec.update(kw)
    return rec


class FakeAccounts:
    """GET accounts?fetchXml=...: the records whose key is among the `in` values (or match
    the `and` filters); every read is recorded."""

    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.records = records
        self.reads: list[list[str]] = []
        self.writes: list[str] = []

    def install(self, router: Any) -> None:
        router.get(API + "accounts").mock(side_effect=self.read)
        for method in ("post", "patch", "put", "delete"):
            getattr(router, method)(url__startswith=API).mock(side_effect=self.write)

    def write(self, request: httpx.Request) -> httpx.Response:
        self.writes.append(f"{request.method} {request.url.path}")
        return httpx.Response(204)

    def read(self, request: httpx.Request) -> httpx.Response:
        root = ET.fromstring(request.url.params["fetchXml"])
        cond = root.find(".//condition[@operator='in']")
        out = []
        if cond is not None:
            attr = cond.get("attribute")
            values = [v.text or "" for v in cond.findall("value")]
            self.reads.append(values)
            wanted = {v.lower() for v in values}
            out = [r for r in self.records if str(r.get(attr, "")).lower() in wanted]
        else:
            pairs = []
            for f in root.findall(".//filter[@type='and']"):
                pairs.append({c.get("attribute"): c.get("value") for c in f.findall("condition")})
            self.reads.append([str(p) for p in pairs])
            out = [
                r
                for r in self.records
                if any(all(r.get(k) == v for k, v in p.items()) for p in pairs)
            ]
        return httpx.Response(200, json={"value": out})
