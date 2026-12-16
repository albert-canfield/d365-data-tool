"""Business Central writes beyond plain create / update / upsert / delete:

- `service`: write through a published page (OData V4 web service) instead of an API page.
- `invoke`: call a bound action per row (`Microsoft.NAV.post`, `.shipAndInvoice`, ...);
  always POST, answered 204 (or 201 with a Location header).
  https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_salesorder
- `lines`: deep insert, a document and its lines in one POST (`salesOrderLines: [...]`).
  https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/dynamics-rate-limits
- `parent`: write under a parent record, e.g. `salesOrders(<id>)/dimensionSetLines`.
  https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/api/dynamics_dimensionsetline_create
- `content`: after creating e.g. a document attachment, upload its file to the stream property
  (`attachmentContent`) with PATCH, `application/octet-stream`, `If-Match: *`.
  https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/resources/dynamics_documentattachment
- `isolation: snapshot`: each $batch is one transaction.
  https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/use-odata-batch
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from d365tool.connectors.bc.client import GUID_RE
from d365tool.connectors.bc.metadata import load_service
from d365tool.connectors.odata import BatchResponse, ODataClient, ODataError, key_predicate
from d365tool.connectors.odatawrite import (
    ODataWriteError,
    ODataWriter,
    RowResult,
    WriteOutcome,
    _Op,
    coerce,
    plan_only,
    prepare,
)
from d365tool.metadata.odata import ODataEntity

SelectFn = Callable[[str], tuple[list[str], list[dict[str, Any]]]]


@dataclass
class Plan:
    """The BC-only options of a destination, read from the job model."""

    service: str | None = None
    action: str = "create"
    invoke: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    param_columns: dict[str, str] = field(default_factory=dict)
    lines_from: str | None = None
    lines_nav: str | None = None
    lines_link: dict[str, str] = field(default_factory=dict)
    lines_columns: dict[str, str] = field(default_factory=dict)
    parent_entity: str | None = None
    parent_key_column: str | None = None
    content_column: str | None = None
    content_field: str = "attachmentContent"
    content_type: str = "application/octet-stream"
    isolation: str | None = None
    if_match: str = "etag"

    @classmethod
    def of(cls, d: Any) -> Plan:
        inv = getattr(d, "invoke", None)
        lines = getattr(d, "lines", None)
        parent = getattr(d, "parent", None)
        content = getattr(d, "content", None)
        return cls(
            service=getattr(d, "service", None),
            action=d.action,
            invoke=inv.name if inv else None,
            params=dict(inv.params) if inv else {},
            param_columns=dict(inv.param_columns) if inv else {},
            lines_from=lines.from_ if lines else None,
            lines_nav=lines.nav if lines else None,
            lines_link=dict(lines.link) if lines else {},
            lines_columns=dict(lines.columns) if lines else {},
            parent_entity=parent.entity if parent else None,
            parent_key_column=parent.key_column if parent else None,
            content_column=content.column if content else None,
            content_field=content.field if content else "attachmentContent",
            content_type=content.content_type if content else "application/octet-stream",
            isolation=getattr(d, "isolation", None),
            if_match=getattr(d, "if_match", None) or "etag",
        )

    @property
    def special(self) -> bool:
        return bool(
            self.service
            or self.invoke
            or self.lines_from
            or self.parent_entity
            or self.content_column
            or self.isolation
        )


def uses_bc_features(d: Any) -> bool:
    return getattr(d, "type", None) == "bc" and (
        Plan.of(d).special or getattr(d, "if_match", "etag") != "etag"
    )


async def entity_of(client: Any, cache: Any, name: str) -> ODataEntity:
    """Entity metadata from the store-backed cache (API pages) or the client's own parsed
    `$metadata` (web services)."""
    from d365tool.connectors.bc.webservice import BCWebServiceClient

    if isinstance(client, BCWebServiceClient) or cache is None:
        return (await load_service(client)).entity(name)
    return await cache.get(name)


async def target(client: Any, cache: Any, d: Any) -> tuple[Any, ODataEntity]:
    """(client, entity) a bc destination or source writes to / reads from."""
    service = getattr(d, "service", None)
    if service:
        ws = client.web_services()
        return ws, await entity_of(ws, None, service)
    return client, await cache.get(d.entity)


def content_bytes(value: Any) -> bytes:
    if value is None:
        raise ODataWriteError("content is empty")
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value)
    try:
        return base64.b64decode(str(value), validate=True)
    except (binascii.Error, ValueError):
        raise ODataWriteError("content is neither bytes nor base64 text") from None


def build_lines(
    entity: ODataEntity,
    line_entity: ODataEntity,
    plan: Plan,
    parents: list[dict[str, Any]],
    select: SelectFn,
) -> list[list[dict[str, Any]] | ODataWriteError]:
    """The deep-insert lines of each parent row (or why they can't be written)."""
    assert plan.lines_from and plan.lines_nav
    if entity.navigation and plan.lines_nav not in entity.navigation:
        lower = {n.lower(): n for n in entity.navigation}
        if plan.lines_nav.lower() not in lower:
            raise ODataWriteError(
                f"{entity.name} has no navigation '{plan.lines_nav}'; it has: "
                f"{', '.join(entity.navigation) or 'none'}"
            )
        plan.lines_nav = lower[plan.lines_nav.lower()]
    if not plan.lines_link:
        raise ODataWriteError("lines need `link` (parent column: line column)")
    names, rows = select(plan.lines_from)
    low = {c.lower(): c for c in names}
    missing = [c for c in plan.lines_link.values() if c.lower() not in low]
    if missing:
        raise ODataWriteError(f"column(s) not in '{plan.lines_from}': {', '.join(missing)}")
    if plan.lines_columns:
        bad = [c for c in plan.lines_columns.values() if c.lower() not in low]
        if bad:
            raise ODataWriteError(f"column(s) not in '{plan.lines_from}': {', '.join(bad)}")
        mapping = {f: low[c.lower()] for f, c in plan.lines_columns.items()}
        for f in mapping:
            if line_entity.prop(f) is None:
                raise ODataWriteError(f"{line_entity.name} has no field '{f}'")
    else:
        link_cols = {c.lower() for c in plan.lines_link.values()}
        mapping = {
            p.name: low[p.name.lower()]
            for p in line_entity.properties
            if p.name.lower() in low and p.name.lower() not in link_cols
        }
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    line_cols = [low[c.lower()] for c in plan.lines_link.values()]
    for r in rows:
        groups.setdefault(tuple(r.get(c) for c in line_cols), []).append(r)
    seq = line_entity.prop("sequence")
    out: list[list[dict[str, Any]] | ODataWriteError] = []
    for parent in parents:
        key = tuple(parent.get(c) for c in plan.lines_link)
        body: list[dict[str, Any]] = []
        try:
            for r in groups.get(key, []):
                line = {}
                for f, c in mapping.items():
                    p = line_entity.prop(f)
                    assert p is not None
                    if r.get(c) is not None:
                        line[p.name] = coerce(p, r.get(c))
                body.append(line)
            # Lines go in source order; when `sequence` is given BC keeps it as the line
            # number, so sort by it to send them in the order they will have.
            if seq is not None and all(seq.name in b for b in body):
                body.sort(key=lambda b: b[seq.name])
            out.append(body)
        except ODataWriteError as e:
            out.append(ODataWriteError(f"{plan.lines_nav}: {e}"))
    return out


class BCWriter(ODataWriter):
    def __init__(self, client: ODataClient, entity: ODataEntity, plan: Plan, **kw: Any):
        super().__init__(client, entity, if_match=plan.if_match, **kw)
        self.plan = plan
        self.params: dict[int, dict[str, Any]] = {}
        self.parents: dict[int, Any] = {}
        self.content: dict[int, bytes] = {}
        # A transactional batch is all or nothing: never resend single parts of it.
        self.resend_parts = plan.isolation != "snapshot"

    def _needs_lookup(self, op: _Op) -> bool:
        if op.action == "invoke":
            return bool(op.keys and not self.direct)
        if self.plan.parent_entity:
            return op.action in ("update", "delete") and not op.etag and self.if_match != "any"
        return super()._needs_lookup(op)

    async def _lookup(self, op: _Op) -> tuple[dict[str, Any] | None, str | None, str | None]:
        if not self.plan.parent_entity:
            return await super()._lookup(op)
        path = await self._base(op) + key_predicate(op.keys, self.types)
        try:
            resp = await self.client.request("GET", path)
        except ODataError as e:
            return (None, None, None) if e.status == 404 else (None, None, str(e))
        rec = resp.json() if resp.content else {}
        return dict(op.keys), rec.get("@odata.etag"), None

    async def _base(self, op: _Op) -> str:
        if not self.plan.parent_entity:
            return await self.client.entity_path(self.entity.name)
        pk = self.parents[op.row]
        ptype = "Edm.Guid" if isinstance(pk, str) and GUID_RE.match(pk) else None
        parent = await self.client.entity_path(self.plan.parent_entity)
        key = key_predicate({"id": pk}, {"id": ptype} if ptype else {})
        return f"{parent}{key}/{self.entity.name}"

    async def _op_path(self, op: _Op) -> str:
        base = await self._base(op)
        if op.action == "create":
            return base
        path = base + key_predicate(op.address or op.keys, self.types)
        if op.action == "invoke":
            assert self.plan.invoke
            return self.client.action_path(path, self.plan.invoke, self._namespace())  # type: ignore[attr-defined]
        return path

    def _namespace(self) -> str | None:
        return self.entity.namespace or None

    def _request(self, op: _Op) -> tuple[str, dict[str, Any] | None, dict[str, str]]:
        if op.action == "invoke":
            return "POST", self.params.get(op.row) or None, {}
        return super()._request(op)

    async def _after(self, chunk: list[_Op], responses: list[BatchResponse]) -> None:
        if not self.plan.content_column:
            return
        for n, (op, r) in enumerate(zip(chunk, responses, strict=True)):
            data = self.content.get(op.row)
            if data is None or not 200 <= r.status < 300 or op.action not in ("create", "update"):
                continue
            body = r.body if isinstance(r.body, dict) else {}
            link = body.get(f"{self.plan.content_field}@odata.mediaEditLink")
            if not link:
                key = {k: body.get(k) for k in self.entity.keys if body.get(k) is not None}
                key = key or op.address or op.keys
                if not key:
                    responses[n] = BatchResponse(
                        0, {"error": {"message": "no record id to upload the content to"}}
                    )
                    continue
                link = (
                    await self._base(op)
                    + key_predicate(key, self.types)
                    + f"/{self.plan.content_field}"
                )
            try:
                await self.client.upload_content(  # type: ignore[attr-defined]
                    link, data, content_type=self.plan.content_type
                )
            except ODataError as e:
                responses[n] = BatchResponse(
                    e.status,
                    {"error": {"code": e.code, "message": f"content not uploaded: {e.message}"}},
                    r.headers,
                )


async def write_rows(
    client: Any,
    entity: ODataEntity,
    rows: list[dict[str, Any]],
    *,
    dest: Any,
    source_rows: list[dict[str, Any]],
    select: SelectFn | None = None,
    cache: Any = None,
    keys: list[str] | None = None,
    batch_size: int = 50,
    errors: str = "fail",
    max_errors: int | None = None,
    etags: list[str | None] | None = None,
    dry_run: bool = False,
    on_result: Any = None,
) -> WriteOutcome:
    """Write `rows` (field -> value, as mapped by the runner) to a bc destination.
    `source_rows` are the same rows with every source column (for action parameters,
    lines links, parent keys and content)."""
    plan = Plan.of(dest)
    invoke = plan.action == "invoke"
    if invoke and not plan.invoke:
        raise ODataWriteError("action invoke needs `invoke: {name: ...}`")
    if plan.lines_from and plan.action != "create":
        raise ODataWriteError("lines (deep insert) go with action create")
    if invoke:
        keyset = {k.lower() for k in (keys or entity.keys)}
        rows = [{f: v for f, v in r.items() if f.lower() in keyset} for r in rows]
    ops, invalid = prepare(
        entity, rows, "delete" if invoke else plan.action, keys or [], etags=etags
    )
    if invoke:
        for o in ops:
            o.action = "invoke"
    results = [invalid.get(i) or RowResult("not_sent") for i in range(len(rows))]
    lows = [{k.lower(): v for k, v in r.items()} for r in source_rows]

    def col(i: int, name: str) -> Any:
        return lows[i].get(name.lower())

    def bad(op: _Op, msg: str) -> None:
        results[op.row] = RowResult("invalid", error=msg)
        op.action = "invalid"

    params: dict[int, dict[str, Any]] = {}
    parents: dict[int, str] = {}
    content: dict[int, bytes] = {}
    for op in ops:
        if plan.param_columns or plan.params:
            params[op.row] = {
                **plan.params,
                **{name: col(op.row, c) for name, c in plan.param_columns.items()},
            }
        if plan.parent_entity:
            assert plan.parent_key_column
            pk = col(op.row, plan.parent_key_column)
            if pk in (None, ""):
                bad(op, f"parent key column {plan.parent_key_column} is empty")
                continue
            parents[op.row] = str(pk).strip("{}")
        if plan.content_column:
            try:
                content[op.row] = content_bytes(col(op.row, plan.content_column))
            except ODataWriteError as e:
                bad(op, str(e))
    if plan.lines_from:
        if select is None:
            raise ODataWriteError("lines need the run's tables")
        assert plan.lines_nav
        line_entity = await entity_of(client, cache, plan.lines_nav)
        built = build_lines(entity, line_entity, plan, source_rows, select)
        for op in ops:
            if op.action == "invalid":
                continue
            got = built[op.row]
            if isinstance(got, ODataWriteError):
                bad(op, str(got))
            else:
                op.body[plan.lines_nav] = got
    ops = [o for o in ops if o.action != "invalid"]
    if dry_run:
        return plan_only(ops, results)
    if any(r.result == "invalid" for r in results) and errors == "fail":
        return WriteOutcome(results, stopped=True)
    writer = BCWriter(
        client,
        entity,
        plan,
        batch_size=batch_size,
        errors=errors,
        max_errors=max_errors,
        on_result=on_result,
    )
    writer.params, writer.parents, writer.content = params, parents, content
    writer.failed = sum(1 for r in results if r.result == "invalid")
    old = getattr(client, "isolation", None)
    client.isolation = plan.isolation
    try:
        return await writer.run(ops, results)
    finally:
        client.isolation = old


def writer_for(dest: Any, source_rows: list[dict[str, Any]], cache: Any, select: SelectFn) -> Any:
    """`write_rows` bound to a destination, called like `odatawrite.write_rows`."""

    async def write(client: Any, entity: ODataEntity, rows: list[dict[str, Any]], **kw: Any) -> Any:
        kw.pop("action", None)
        kw.pop("company", None)
        return await write_rows(
            client,
            entity,
            rows,
            dest=dest,
            source_rows=source_rows,
            select=select,
            cache=cache,
            **kw,
        )

    return write
