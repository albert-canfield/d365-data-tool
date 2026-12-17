"""Create / update / upsert / delete rows on an F&O or Business Central entity set.

- Records are addressed by key: `Set(value)` or `Set(dataAreaId='x',Account='y')`. When the
  job's `keys` aren't the entity key, each row is first looked up with `$filter`.
- upsert reads the record first: 404 (or no match) creates it, otherwise it is updated.
- Business Central needs `If-Match` on PATCH / DELETE: the etag column when given, else the
  etag read just before the write (one GET per row); `*` (overwrite whatever is there) only
  with `if_match="any"`.
  https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/api/dynamics_salesorder_update
- Requests go in `$batch` calls of `batch_size`; each request succeeds or fails on its own.
  Parts answered 429 / 503 are sent again one by one (with the client's retry rules).
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from d365tool.config import ProfileKind
from d365tool.connectors.odata import (
    BatchRequest,
    BatchResponse,
    ODataClient,
    ODataError,
    key_predicate,
)
from d365tool.connectors.odataquery import format_value, member_name
from d365tool.metadata.odata import ODataEntity, ODataProperty

ACTIONS = ("create", "update", "upsert", "delete")
RESULT_OF = {"create": "created", "update": "updated", "delete": "deleted", "invoke": "invoked"}
_INT = {"Edm.Int16", "Edm.Int32", "Edm.Int64", "Edm.Byte", "Edm.SByte"}
_FLOAT = {"Edm.Double", "Edm.Single", "Edm.Decimal"}
LOOKUP_CONCURRENCY = 4


class ODataWriteError(ValueError):
    """A row (or the mapping) can't be written as asked."""


@dataclass
class RowResult:
    result: str  # created, updated, deleted, failed, invalid, not_sent, would_<action>
    status: int | None = None
    key: str | None = None
    error: str | None = None
    retries: int = 0
    duration_ms: int = 0
    # The coerced values the row would send (dry run) or was to send, keys included.
    values: dict[str, Any] | None = None


@dataclass
class WriteOutcome:
    rows: list[RowResult]
    requests: int = 0
    stopped: bool = False

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.rows:
            out[r.result] = out.get(r.result, 0) + 1
        return out


def coerce(prop: ODataProperty, value: Any) -> Any:
    """A SQLite / Python value as the JSON value the property takes."""
    if value is None:
        return None
    t = prop.type
    if prop.is_enum:
        if isinstance(value, int | float) and not isinstance(value, bool):
            name = next((k for k, v in prop.members.items() if v == int(value)), None)
            if name is None:
                raise ODataWriteError(f"{prop.name}: {value} is not a value of {t}")
            return name
        match = member_name(prop.members, value)
        if match is None and str(value).strip().lstrip("-").isdigit():
            match = next((k for k, v in prop.members.items() if v == int(value)), None)
        if prop.members and match is None:
            raise ODataWriteError(f"{prop.name}: '{value}' is not one of {', '.join(prop.members)}")
        return match or str(value)
    if t == "Edm.String":
        text = value if isinstance(value, str) else str(value)
        if prop.max_length and len(text) > prop.max_length:
            raise ODataWriteError(
                f"{prop.name}: {len(text)} characters, more than the {prop.max_length} allowed"
            )
        return text
    if t in _INT:
        try:
            num = Decimal(str(value).strip())
        except InvalidOperation:
            raise ODataWriteError(f"{prop.name}: '{value}' is not a whole number") from None
        if num != num.to_integral_value():
            raise ODataWriteError(f"{prop.name}: '{value}' is not a whole number")
        return int(num)
    if t in _FLOAT:
        try:
            return float(Decimal(str(value).strip()))
        except InvalidOperation:
            raise ODataWriteError(f"{prop.name}: '{value}' is not a number") from None
    if t == "Edm.Boolean":
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("true", "1", "yes", "y"):
                return True
            if low in ("false", "0", "no", "n", ""):
                return False
            raise ODataWriteError(f"{prop.name}: '{value}' is not a boolean")
        return bool(value)
    if t == "Edm.DateTimeOffset":
        try:
            return format_value(prop, value, ProfileKind.BC)
        except ValueError as e:
            raise ODataWriteError(str(e)) from None
    if t == "Edm.Date":
        if isinstance(value, datetime | date):
            return value.isoformat()[:10]
        return str(value)[:10]
    if t == "Edm.Guid":
        return str(value).strip("{}")
    if isinstance(value, str) and value[:1] in "{[":
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def key_text(keys: dict[str, Any]) -> str:
    if len(keys) == 1:
        return str(next(iter(keys.values())))
    return ";".join(f"{k}={v}" for k, v in keys.items())


def resolve_fields(entity: ODataEntity, names: list[str]) -> dict[str, str]:
    """Field name as written -> the entity's real field name; unknown names raise."""
    out: dict[str, str] = {}
    missing = []
    for n in names:
        p = entity.prop(n)
        if p is None:
            missing.append(n)
        else:
            out[n] = p.name
    if missing:
        raise ODataWriteError(f"{entity.name} has no field(s): {', '.join(missing)}")
    return out


@dataclass
class _Op:
    row: int
    body: dict[str, Any] = field(default_factory=dict)
    keys: dict[str, Any] = field(default_factory=dict)
    etag: str | None = None
    action: str = ""
    address: dict[str, Any] | None = None  # entity-key values once known


def prepare(
    entity: ODataEntity,
    rows: list[dict[str, Any]],
    action: str,
    keys: list[str],
    *,
    company: str | None = None,
    etags: list[str | None] | None = None,
) -> tuple[list[_Op], dict[int, RowResult]]:
    """Coerce each row (field -> value); rows that can't be written come back as invalid."""
    if action not in ACTIONS:
        raise ODataWriteError(f"unknown action '{action}'")
    key_names = list(resolve_fields(entity, keys).values()) if keys else list(entity.keys)
    if action != "create" and not key_names:
        raise ODataWriteError(f"{entity.name} has no key; give `keys`")
    props = {p.name: p for p in entity.properties}
    ops: list[_Op] = []
    invalid: dict[int, RowResult] = {}
    for i, raw in enumerate(rows):
        try:
            values = {}
            for name, v in raw.items():
                p = entity.prop(name)
                if p is None:
                    raise ODataWriteError(f"{entity.name} has no field '{name}'")
                values[p.name] = coerce(p, v)
            if company and entity.has_data_area:
                area = entity.prop("dataAreaId")
                assert area is not None
                if values.get(area.name) in (None, ""):
                    values[area.name] = company
            op = _Op(row=i, action=action)
            if action != "create":
                for k in key_names:
                    if values.get(k) in (None, ""):
                        raise ODataWriteError(f"key field {k} is empty")
                op.keys = {k: values[k] for k in key_names}
            if action != "delete":
                skip = set(key_names) if action in ("update", "upsert") else set()
                body = {k: v for k, v in values.items() if k not in skip}
                for k, v in values.items():
                    if k in skip and props[k].read_only is False and action == "upsert":
                        op.body.setdefault("__create__", {})[k] = v
                op.body.update(body)
            if etags is not None:
                op.etag = etags[i] or None
            ops.append(op)
        except ODataWriteError as e:
            invalid[i] = RowResult("invalid", error=str(e))
    return ops, invalid


class ODataWriter:
    def __init__(
        self,
        client: ODataClient,
        entity: ODataEntity,
        *,
        batch_size: int = 50,
        errors: str = "fail",
        max_errors: int | None = None,
        on_result: Any = None,
        if_match: str = "etag",
    ):
        self.client = client
        self.if_match = if_match
        self.entity = entity
        self.batch_size = max(1, min(batch_size, client.max_batch))
        self.errors = errors
        self.max_errors = max_errors
        self.on_result = on_result
        self.is_bc = client.kind == ProfileKind.BC
        self.types = entity.types()
        self.direct = False
        self.failed = 0
        # Send the parts of a $batch answered 429 / 503 again one by one.
        self.resend_parts = True

    async def _path(self, keys: dict[str, Any] | None = None) -> str:
        base = await self.client.entity_path(self.entity.name)
        return base + key_predicate(keys, self.types) if keys is not None else base

    async def _lookup(self, op: _Op) -> tuple[dict[str, Any] | None, str | None, str | None]:
        """(entity key values, etag, error) of the record the op's keys find."""
        if self.direct:
            try:
                resp = await self.client.request("GET", await self._path(op.keys))
            except ODataError as e:
                if e.status == 404:
                    return None, None, None
                return None, None, str(e)
            rec = resp.json() if resp.content else {}
            return dict(op.keys), rec.get("@odata.etag"), None
        flt = " and ".join(
            f"{k} eq {format_value(self.entity.prop(k) or ODataProperty(name=k, type='Edm.String'), v, self.client.kind)}"  # noqa: E501
            for k, v in op.keys.items()
        )
        params = {"$filter": flt, "$top": "2"}
        if self.entity.keys:
            params["$select"] = ",".join(self.entity.keys)
        try:
            data = await self.client.get(await self._path(), params)
        except ODataError as e:
            return None, None, str(e)
        found = data.get("value", [])
        if not found:
            return None, None, None
        if len(found) > 1:
            return (
                None,
                None,
                f"more than one {self.entity.name} record matches {key_text(op.keys)}",
            )
        rec = found[0]
        return {k: rec.get(k) for k in self.entity.keys}, rec.get("@odata.etag"), None

    def _request(self, op: _Op) -> tuple[str, dict[str, Any] | None, dict[str, str]]:
        """(method, body, headers) for a resolved op (`op.action` is final here)."""
        headers: dict[str, str] = {}
        if op.action in ("update", "delete") and self.is_bc:
            tag = op.etag or ("*" if self.if_match == "any" else None)
            if tag:
                headers["If-Match"] = tag
        body = {k: v for k, v in op.body.items() if k != "__create__"}
        if op.action == "create":
            body = {**op.body.get("__create__", {}), **body}
            return "POST", body, headers
        if op.action == "update":
            return "PATCH", body, headers
        return "DELETE", None, headers

    async def run(self, ops: list[_Op], results: list[RowResult]) -> WriteOutcome:
        """Send the ops; every result of a row that was to be sent carries its `values`."""
        planned = {o.row: {**o.keys, **o.body} for o in ops}
        try:
            return await self._run(ops, results)
        finally:
            for row, values in planned.items():
                if results[row].result != "invalid" and results[row].values is None:
                    results[row].values = values

    async def _run(self, ops: list[_Op], results: list[RowResult]) -> WriteOutcome:
        out = WriteOutcome(results)
        keyset = {k.lower() for k in self.entity.keys}
        self.direct = bool(ops) and {k.lower() for k in ops[0].keys} == keyset
        needs_lookup = [o for o in ops if self._needs_lookup(o)]
        if needs_lookup:
            sem = asyncio.Semaphore(LOOKUP_CONCURRENCY)

            async def look(op: _Op) -> None:
                async with sem:
                    addr, etag, err = await self._lookup(op)
                if err:
                    op.action = "failed"
                    results[op.row] = RowResult("failed", error=err)
                    return
                if addr is None:
                    if op.action == "upsert":
                        op.action = "create"
                        return
                    op.action = "failed"
                    results[op.row] = RowResult(
                        "failed",
                        status=404,
                        error=f"no {self.entity.name} record matches {key_text(op.keys)}",
                    )
                    return
                op.address = addr
                op.etag = op.etag or etag
                if op.action == "upsert":
                    op.action = "update"

            await asyncio.gather(*(look(o) for o in needs_lookup))
        for o in ops:
            if o.action == "failed":
                self.failed += 1
                if self.on_result:
                    self.on_result(o, results[o.row])
        todo = [o for o in ops if o.action != "failed"]
        for start in range(0, len(todo), self.batch_size):
            if out.stopped:
                break
            chunk = todo[start : start + self.batch_size]
            await self._send(chunk, results, out)
            if self.errors == "fail" and self.failed:
                out.stopped = True
            if self.max_errors is not None and self.failed > self.max_errors:
                out.stopped = True
        return out

    def _needs_lookup(self, op: _Op) -> bool:
        if op.action == "upsert" or (op.keys and not self.direct):
            return True
        # Business Central: no etag for this row and `*` not allowed -> read it first.
        return (
            self.is_bc
            and self.if_match != "any"
            and op.action in ("update", "delete")
            and not op.etag
        )

    async def _op_path(self, op: _Op) -> str:
        return await self._path(None if op.action == "create" else (op.address or op.keys))

    async def _after(self, chunk: list[_Op], responses: list[BatchResponse]) -> None:
        """Follow-up work on the answered ops (e.g. uploading content); may replace
        responses in place."""

    async def _single(self, op: _Op) -> BatchResponse:
        method, body, headers = self._request(op)
        path = await self._op_path(op)
        before = self.client.retries
        try:
            resp = await self.client.request(method, path, json_body=body, headers=headers)
        except ODataError as e:
            r = BatchResponse(e.status, {"error": {"code": e.code, "message": e.message}})
        else:
            parsed = None
            if resp.content:
                try:
                    parsed = resp.json()
                except ValueError:
                    parsed = resp.text
            r = BatchResponse(resp.status_code, parsed, dict(resp.headers))
        r.headers["x-retries"] = str(self.client.retries - before)
        return r

    async def _send(self, chunk: list[_Op], results: list[RowResult], out: WriteOutcome) -> None:
        t0 = time.monotonic()
        if len(chunk) == 1 or self.batch_size == 1:
            responses = [await self._single(o) for o in chunk]
            out.requests += len(chunk)
        else:
            reqs = []
            for o in chunk:
                method, body, headers = self._request(o)
                path = await self._op_path(o)
                reqs.append(BatchRequest(method, path, body, headers))
            try:
                responses = await self.client.batch(reqs)
                out.requests += 1
            except ODataError as e:
                responses = [
                    BatchResponse(e.status, {"error": {"code": e.code, "message": e.message}})
                ] * len(chunk)
                out.requests += 1
            for n, (o, r) in enumerate(zip(chunk, responses, strict=True)):
                if r.status in (429, 503) and self.resend_parts:
                    responses[n] = await self._single(o)
                    out.requests += 1
        await self._after(chunk, responses)
        ms = int((time.monotonic() - t0) * 1000 / max(len(chunk), 1))
        for o, r in zip(chunk, responses, strict=True):
            retries = int(r.headers.get("x-retries", 0) or 0)
            key = o.address or o.keys
            if 200 <= r.status < 300:
                res = RESULT_OF[o.action]
                if o.action == "create" and isinstance(r.body, dict):
                    got = {k: r.body.get(k) for k in self.entity.keys if k in r.body}
                    key = got or key
                results[o.row] = RowResult(
                    res, r.status, key_text(key) if key else None, None, retries, ms
                )
            else:
                self.failed += 1
                results[o.row] = RowResult(
                    "failed", r.status, key_text(key) if key else None, r.error(), retries, ms
                )
            if self.on_result:
                self.on_result(o, results[o.row])


def plan_only(ops: list[_Op], results: list[RowResult]) -> WriteOutcome:
    """Dry run: what each row would do, without contacting the server."""
    for o in ops:
        results[o.row] = RowResult(
            f"would_{o.action}",
            key=key_text(o.keys) if o.keys else None,
            values={**o.keys, **o.body},
        )
    return WriteOutcome(results)


async def write_rows(
    client: ODataClient,
    entity: ODataEntity,
    rows: list[dict[str, Any]],
    *,
    action: str,
    keys: list[str] | None = None,
    batch_size: int = 50,
    errors: str = "fail",
    max_errors: int | None = None,
    company: str | None = None,
    etags: list[str | None] | None = None,
    dry_run: bool = False,
    on_result: Any = None,
    if_match: str = "etag",
) -> WriteOutcome:
    """Write `rows` (field -> value). Every row gets a result; with errors: fail the first
    failed request stops the rest (`not_sent`)."""
    ops, invalid = prepare(entity, rows, action, keys or [], company=company, etags=etags)
    results = [invalid.get(i) or RowResult("not_sent") for i in range(len(rows))]
    if dry_run:
        return plan_only(ops, results)
    if invalid and errors == "fail":
        return WriteOutcome(results, stopped=True)
    writer = ODataWriter(
        client,
        entity,
        batch_size=batch_size,
        errors=errors,
        max_errors=max_errors,
        on_result=on_result,
        if_match=if_match,
    )
    writer.failed = len(invalid)
    return await writer.run(ops, results)
