"""A fake Dataverse with record versions for the reviewed-plan tests: `account` records
read with FetchXML (each with its `@odata.etag`), updated through `$batch` (a PATCH with
`If-Match` other than `*` is refused with 412 when the version moved on) or UpdateMultiple.

The job raises every account's credit limit by a var, from the current value: the kind of
job a second application would apply twice."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import httpx

from d365tool.metadata.models import AttributeMeta, EntityMeta, InMemoryMetadata

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from write.batchfake import Part, parse_parts, respond  # noqa: E402

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
A1 = "a1000000-0000-0000-0000-000000000001"
A2 = "a1000000-0000-0000-0000-000000000002"
A3 = "a1000000-0000-0000-0000-000000000003"
A4 = "a1000000-0000-0000-0000-000000000004"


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
            ]
        },
    )
    return InMemoryMetadata([account])


JOB_YAML = """
job: credit-raise
profile: dev
vars:
  increase: 100
sources:
  accounts:
    type: dataverse
    fetchxml: |-
      <fetch>
        <entity name="account">
          <attribute name="accountid" />
          <attribute name="name" />
          <attribute name="creditlimit" />
        </entity>
      </fetch>
steps:
- name: raised
  sql: SELECT accountid, name, creditlimit + :increase AS newlimit FROM accounts ORDER BY name
destinations:
- name: raise
  entity: account
  from: raised
  action: update
  match: {primary_key: accountid}
  columns:
    accountid: accountid
    creditlimit: newlimit
  options: {batch_size: 1, concurrency: 1}
  errors: {mode: redirect}
- type: csv
  description: Raised limits
  from: raised
  path: ./out/raised.csv
"""


class Accounts:
    """The fake service. `fail` maps an account id to the reply a PATCH of it gets (status,
    code); `before_batch` runs before each `$batch` is answered."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {
            A1: {"accountid": A1, "name": "Contoso A", "creditlimit": 1000.0, "v": 10},
            A2: {"accountid": A2, "name": "Contoso B", "creditlimit": 2000.0, "v": 20},
            A3: {"accountid": A3, "name": "Contoso C", "creditlimit": 3000.0, "v": 30},
        }
        self.source_reads = 0
        self.compare_reads = 0
        self.parts: list[Part] = []
        self.multiple: list[dict[str, Any]] = []
        self.fail: dict[str, tuple[int, str]] = {}
        self.before_batch: Callable[[int], None] | None = None
        self.batches = 0

    def install(self, router: Any) -> None:
        router.get(BASE + "accounts").mock(side_effect=self.read)
        router.post(BASE + "$batch").mock(side_effect=self.batch)
        router.post(BASE + "accounts/Microsoft.Dynamics.CRM.UpdateMultiple").mock(
            side_effect=self.update_multiple
        )

    def etag(self, rid: str) -> str:
        return f'W/"{self.rows[rid]["v"]}"'

    def edit(self, rid: str, **values: Any) -> None:
        """Someone else changes a record (its version moves on)."""
        self.rows[rid].update(values)
        self.rows[rid]["v"] += 1

    def _out(self, r: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in r.items() if k != "v"}
        out["@odata.etag"] = f'W/"{r["v"]}"'
        return out

    def read(self, request: httpx.Request) -> httpx.Response:
        root = ET.fromstring(request.url.params["fetchXml"])
        cond = root.find(".//condition[@operator='in']")
        if cond is None:
            self.source_reads += 1
            return httpx.Response(200, json={"value": [self._out(r) for r in self.rows.values()]})
        self.compare_reads += 1
        wanted = {(v.text or "").lower() for v in cond.findall("value")}
        got = [self._out(r) for rid, r in self.rows.items() if rid in wanted]
        return httpx.Response(200, json={"value": got})

    def batch(self, request: httpx.Request) -> httpx.Response:
        self.batches += 1
        if self.before_batch is not None:
            self.before_batch(self.batches)
        parts = parse_parts(request)
        self.parts += parts
        return respond([self._part(p) for p in parts])

    def _part(self, p: Part) -> tuple[int, dict[str, str], Any]:
        m = re.fullmatch(r"accounts\(([0-9a-f-]+)\)", p.path)
        assert m and p.method == "PATCH", p
        rid = m.group(1)
        if rid in self.fail:
            status, code = self.fail[rid]
            return status, {}, {"error": {"code": code, "message": "refused by a plug-in"}}
        if rid not in self.rows:
            return 404, {}, {"error": {"code": "0x80040217", "message": "Does Not Exist"}}
        want = p.headers.get("If-Match")
        if want and want != "*" and want != self.etag(rid):
            return 412, {}, {"error": {"code": "0x80060882", "message": "version mismatch"}}
        self.edit(rid, **p.body)
        return 204, {}, None

    def update_multiple(self, request: httpx.Request) -> httpx.Response:
        for t in json.loads(request.content)["Targets"]:
            self.multiple.append(t)
            rid = t["accountid"]
            self.edit(rid, **{k: v for k, v in t.items() if not k.startswith("@")})
        return httpx.Response(204)

    def patches(self) -> list[Part]:
        return [p for p in self.parts if p.method == "PATCH"]
