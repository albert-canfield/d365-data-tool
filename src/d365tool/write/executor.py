"""Send batches of records: xMultiple first, split on failure, `$batch` as fallback."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeVar
from urllib.parse import quote, urlparse

from d365tool import trace
from d365tool.client import MAX_RETRY_AFTER, DataverseClient, DataverseError, is_transient
from d365tool.write.aimd import AIMD
from d365tool.write.impersonate import Caller, explain_403
from d365tool.write.multipart import (
    BatchPart,
    PartResponse,
    build_batch,
    entity_id,
    new_boundary,
    parse_batch,
)
from d365tool.write.payloads import (
    MULTIPLE_MESSAGE,
    FileUpload,
    Record,
    Target,
    address,
    batch_request,
    delete_multiple_body,
    multiple_body,
)
from d365tool.write.spec import Action

T = TypeVar("T")
THROTTLE_STATUS = {429, 503}
# `$batch` parts answered with these are sent again (in a smaller `$batch`).
PART_RETRY_STATUS = {408, 429, 502, 503, 504}
BATCH_PART_RETRIES = 3
OP_ORDER = list(Action)
# Files up to this size go in one PATCH; larger ones in 4 MB blocks.
SINGLE_UPLOAD_MAX = 16 * 1024 * 1024
UPLOAD_BLOCK = 4 * 1024 * 1024
RESULT = {
    Action.CREATE: "created",
    Action.UPDATE: "updated",
    Action.UPSERT: "upserted",
    Action.DELETE: "deleted",
    Action.MERGE: "merged",
    Action.ASSIGN: "assigned",
    Action.SETSTATE: "state_set",
    Action.QUALIFY_LEAD: "qualified",
    Action.CONVERT: "converted",
    Action.EXECUTE: "executed",
    Action.BULK_DELETE: "submitted",
    Action.CALCULATE_ROLLUP: "calculated",
    Action.ASSOCIATE: "associated",
    Action.DISASSOCIATE: "disassociated",
    Action.GRANT_ACCESS: "granted",
    Action.REVOKE_ACCESS: "revoked",
    Action.MODIFY_ACCESS: "modified",
    Action.SEND_EMAIL: "sent",
    Action.REVISE_QUOTE: "revised",
}
_RESULT = RESULT
WRITTEN_RESULTS = tuple(RESULT.values())
# Error codes Dataverse answers a create of an id that already exists with.
DUPLICATE_CODES = frozenset({"0x80040237", "0x80040333", "0x80060891"})
ALREADY_CREATED = "already created by an earlier attempt (verified by id)"
# A change-checked write refused because the record changed since it was read (412, or 404
# when it was deleted). Never sent again on its own.
CHANGED = "changed_since_review"
CHANGED_CODE = "CHANGED_SINCE_REVIEW"
ALREADY_WRITTEN = "already holds the planned values (an earlier attempt wrote them)"
EXISTS_CHUNK = 50
# Records refused as changed -> the rows among them that already hold the values planned
# for them (written by an earlier attempt of the same batch).
Recheck = Callable[[list[Record]], Awaitable[set[int]]]
# A duplicate detection rule refused the write (MSCRM.SuppressDuplicateDetection: false).
DUPLICATE_DETECTED = "0x80040333"
DUPLICATE_CODE = "DUPLICATE_RECORD"
DELETE_MULTIPLE = "DeleteMultiple"


def is_duplicate(code: str | None, message: str | None) -> bool:
    if code and code.lower() in DUPLICATE_CODES:
        return True
    msg = (message or "").lower()
    return "duplicate key" in msg or "already exists" in msg


@dataclass
class Outcome:
    rec: Record
    result: str  # created / updated / upserted / deleted / skipped / failed
    record_id: str | None = None
    status: int | None = None
    code: str | None = None
    message: str = ""
    retries: int = 0
    duration_ms: int = 0


@dataclass
class _Reply:
    """One `$batch` part's response, or the error that failed the whole request."""

    part: PartResponse | None
    retries: int
    ms: int
    error: DataverseError | None = None
    missing: bool = False


@dataclass
class _Stats:
    epoch: int
    retries: int = 0
    throttles: int = 0


_current: ContextVar[_Stats | None] = ContextVar("d365_write_request", default=None)


class _NotSupported(Exception):
    pass


class _CallError(Exception):
    def __init__(self, error: DataverseError, stats: _Stats, ms: int):
        self.error = error
        self.stats = stats
        self.ms = ms


def make_batches(records: list[Record], batch_size: int) -> list[list[Record]]:
    """Deterministic: same records and size always give the same batches (needed for resume)."""
    out: list[list[Record]] = []
    for op in OP_ORDER:
        for only in (False, True):
            recs = [r for r in records if r.op == op and r.batch_only == only]
            out.extend(recs[i : i + batch_size] for i in range(0, len(recs), batch_size))
    return out


def _response_id(r: Record, p: PartResponse) -> tuple[str | None, str]:
    """(id, message) taken from a message action's response body."""
    req = r.request
    try:
        data = p.json()
    except ValueError:
        return None, ""
    if not isinstance(data, dict):
        return None, ""
    if r.op == Action.QUALIFY_LEAD:
        made = []
        for e in data.get("value") or []:
            kind = str(e.get("@odata.type", "")).rsplit(".", 1)[-1]
            rid = e.get(f"{kind}id") if kind else None
            made.append(f"{kind} {rid}" if rid else kind)
        return None, ("created " + ", ".join(made)) if made else ""
    if req and req.id_field and data.get(req.id_field):
        return str(data[req.id_field]).lower(), ""
    extra = {k: v for k, v in data.items() if not k.startswith("@")}
    return None, str(extra)[:300] if extra else ""


def not_supported(e: DataverseError, message: str) -> bool:
    msg = (e.message or "").lower()
    name = message.lower()
    if name in msg and any(
        s in msg
        for s in ("does not support", "not supported", "not yet been implemented", "not enabled")
    ):
        return True
    return e.status in (404, 405, 501) and ("segment" in msg or name in msg)


class Executor:
    def __init__(
        self,
        client: DataverseClient,
        target: Target,
        aimd: AIMD,
        headers: dict[str, str] | None = None,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        log: Callable[[str], None] = lambda m: None,
        caller: Caller | None = None,
        elastic: bool = False,
        recheck: Recheck | None = None,
    ):
        self.caller = caller
        self.elastic = elastic
        self.recheck = recheck
        self.client = client
        self.target = target
        self.aimd = aimd
        self.headers = headers or {}
        self.sleep = sleep
        self.log = log
        self.api_path = urlparse(client.base_url).path
        self.use_batch: set[Action] = set()
        self.requests = 0
        self.throttled = 0
        self.throttle_wait = 0.0

    def on_retry(self, status: int, delay: float) -> None:
        st = _current.get()
        if st is not None:
            st.retries += 1
        if status in THROTTLE_STATUS:
            self.throttled += 1
            self.throttle_wait += delay
            if st is not None:
                st.throttles += 1
            self.aimd.on_throttle(st.epoch if st else None)
            self.log(f"throttled (HTTP {status}); waiting {delay:.1f}s; limit {self.aimd.limit}")

    async def _call(self, fn: Callable[[], Awaitable[T]]) -> tuple[T, _Stats, int]:
        async with self.aimd.slot() as epoch:
            st = _Stats(epoch=epoch)
            token = _current.set(st)
            t0 = time.perf_counter()
            self.requests += 1
            try:
                res = await fn()
            except DataverseError as e:
                raise _CallError(e, st, int((time.perf_counter() - t0) * 1000)) from e
            finally:
                _current.reset(token)
            if st.throttles == 0:
                self.aimd.on_success()
            return res, st, int((time.perf_counter() - t0) * 1000)

    async def run_batch(self, recs: list[Record]) -> list[Outcome]:
        """Send one batch, then each record's follow-up steps (state, file uploads)."""
        sent: list[Record] = []
        origin: list[int] = []
        for i, r in enumerate(recs):
            for rid in (r.record_id, *r.also_ids) if r.also_ids else (r.record_id,):
                sent.append(r.model_copy(update={"record_id": rid, "also_ids": []}))
                origin.append(i)
        noop = [
            k
            for k, r in enumerate(sent)
            if r.op == Action.UPDATE and not r.body and r.request is None and r.has_followups
        ]
        skip = set(noop)
        todo = [r for k, r in enumerate(sent) if k not in skip]
        outs_by_k: dict[int, Outcome] = {
            k: Outcome(sent[k], RESULT[Action.UPDATE], sent[k].record_id) for k in noop
        }
        if todo:
            got = await self._send(todo)
            await self._recheck(got)
            ks = [k for k in range(len(sent)) if k not in outs_by_k]
            outs_by_k.update(zip(ks, got, strict=True))
        outs = [outs_by_k[k] for k in range(len(sent))]
        await self._followups(outs)
        await self._explain(outs)
        if len(sent) == len(recs):
            return outs
        folded: list[Outcome] = []
        for i, r in enumerate(recs):
            mine = [o for o, j in zip(outs, origin, strict=True) if j == i]
            bad = [o for o in mine if o.result == "failed"]
            o = bad[0] if bad else mine[0]
            o.rec = r
            o.record_id = r.record_id
            n_ok = len(mine) - len(bad)
            if len(mine) > 1:
                o.message = f"{n_ok} of {len(mine)} matched records written" + (
                    f"; {o.message}" if o.message else ""
                )
            folded.append(o)
        return folded

    async def _recheck(self, outs: list[Outcome]) -> None:
        """Writes refused as changed whose record already holds the planned values were made
        by an earlier attempt of the same batch (its reply was lost, or the run stopped
        before the batch was checkpointed): they count as written."""
        changed = [o for o in outs if o.result == CHANGED]
        if not changed or self.recheck is None:
            return
        try:
            done = await self.recheck([o.rec for o in changed])
        except Exception as e:  # noqa: BLE001 - the rows stay "changed since review"
            self.log(f"could not re-read the records refused as changed: {e}")
            return
        for o in changed:
            if o.rec.row in done:
                o.result, o.status, o.code = RESULT[o.rec.op], 200, None
                o.message = ALREADY_WRITTEN

    async def _explain(self, outs: list[Outcome]) -> None:
        """Clearer messages: access errors while impersonating, and duplicates found by a
        duplicate detection rule (with the existing record's id)."""
        for o in outs:
            if o.result != "failed":
                continue
            if o.status == 403 and self.caller is not None:
                o.message = explain_403(o.message, self.caller)
            if (o.code or "").lower() == DUPLICATE_DETECTED and o.rec.op in (
                Action.CREATE,
                Action.UPDATE,
                Action.UPSERT,
            ):
                ids = await self._duplicates(o.rec)
                o.code = DUPLICATE_CODE
                o.message = (
                    f"duplicate of {self.target.logical_name} {', '.join(ids)}"
                    if ids
                    else "duplicate"
                ) + f": {o.message}"

    async def _duplicates(self, rec: Record) -> list[str]:
        """Ids of the records a duplicate detection rule matched, via RetrieveDuplicates."""
        # https://learn.microsoft.com/power-apps/developer/data-platform/webapi/reference/retrieveduplicates
        entity: dict[str, Any] = {
            "@odata.type": f"Microsoft.Dynamics.CRM.{self.target.logical_name}"
        }
        if rec.record_id:
            entity[self.target.primary_id] = rec.record_id
        entity.update(
            {k: v for k, v in rec.body.items() if "@" not in k and not isinstance(v, list | dict)}
        )
        name = self.target.logical_name
        path = (
            "RetrieveDuplicates(BusinessEntity=@b,MatchingEntityName=@m,PagingInfo=@p)"
            f"?@b={quote(json.dumps(entity), safe='')}&@m='{name}'"
            f"&@p={quote(json.dumps({'PageNumber': 1, 'Count': 5}), safe='')}"
        )
        try:
            data, _, _ = await self._call(lambda: self.client.call_function(path))
        except _CallError as ce:
            self.log(f"could not read the duplicates of row {rec.row}: {ce.error.message[:200]}")
            return []
        pk = self.target.primary_id
        return [
            str(r[pk]).lower()
            for r in data.get("value") or []
            if r.get(pk) and str(r[pk]).lower() != (rec.record_id or "").lower()
        ]

    async def _send(self, recs: list[Record]) -> list[Outcome]:
        op = recs[0].op
        # Change-checked deletes are batch_only: If-Match goes on each `$batch` request.
        multiple = not recs[0].batch_only
        if op == Action.DELETE and self.elastic and op not in self.use_batch and multiple:
            try:
                return await self._send_multiple(op, recs)
            except _NotSupported:
                self.use_batch.add(op)
                self.log(f"{DELETE_MULTIPLE} isn't available; using $batch for deletes")
                return await self._send_batch(recs)
        if not op.is_crud or op == Action.DELETE or op in self.use_batch or recs[0].batch_only:
            return await self._send_batch(recs)
        try:
            return await self._send_multiple(op, recs)
        except _NotSupported:
            if op not in self.use_batch:
                self.use_batch.add(op)
                self.log(
                    f"{MULTIPLE_MESSAGE[op]} isn't supported for {self.target.logical_name}; "
                    "using $batch for the rest of this run"
                )
            return await self._send_batch(recs)

    async def _followups(self, outs: list[Outcome]) -> None:
        ok = (RESULT[Action.CREATE], RESULT[Action.UPDATE], RESULT[Action.UPSERT])
        state = [o for o in outs if o.result in ok and o.rec.state]
        if state:
            parts = []
            for o in state:
                addr = address(self.target, o.rec, o.record_id)
                assert addr is not None and o.rec.state is not None
                parts.append(
                    BatchPart(
                        "PATCH",
                        self.api_path + quote(addr, safe="()=',-_.~!$*:@"),
                        {**self.headers, "If-Match": "*"},
                        dict(o.rec.state),
                    )
                )
            for o, rep in zip(state, await self._exchange(parts), strict=True):
                status, code, message = _reply_error(rep)
                if status is not None:
                    self._fail_followup(o, "setting state", status, code, message)
        for o in outs:
            if o.result not in ok or not o.rec.files:
                continue
            rid = o.record_id
            if rid is None:
                self._fail_followup(o, "uploading files", None, "NoRecordId", "record id unknown")
                continue
            for f in o.rec.files:
                try:
                    await self._upload(rid, f)
                except _CallError as ce:
                    e = ce.error
                    self._fail_followup(o, f"uploading {f.attribute}", e.status, e.code, e.message)
                    break
                except OSError as e:
                    self._fail_followup(o, f"uploading {f.attribute}", None, "FileError", str(e))
                    break

    def _fail_followup(
        self, o: Outcome, what: str, status: int | None, code: str | None, message: str
    ) -> None:
        done = o.result
        o.result = "failed"
        o.status = status
        o.code = code
        o.message = f"{done} {o.record_id or ''}, then {what} failed: {message}".replace("  ", " ")

    async def _upload(self, rid: str, f: FileUpload) -> None:
        if f.path is not None:
            with open(f.path, "rb") as fh:
                data = fh.read()
        else:
            data = base64.b64decode(f.data or "")
        es, attr = self.target.entity_set, f.attribute
        if len(data) <= SINGLE_UPLOAD_MAX:
            hdrs = {**self.headers, "Content-Type": "application/octet-stream"}
            params = None
            if f.name.isascii():
                hdrs["x-ms-file-name"] = f.name
            else:
                params = {"x-ms-file-name": f.name}
            await self._call(
                lambda: self.client.request_raw(
                    "PATCH", f"{es}({rid})/{attr}", content=data, headers=hdrs, params=params
                )
            )
            return
        target = {
            "@odata.type": f"Microsoft.Dynamics.CRM.{self.target.logical_name}",
            self.target.primary_id: rid,
        }
        init, _, _ = await self._call(
            lambda: self.client.invoke_action(
                "InitializeFileBlocksUpload",
                {"Target": target, "FileName": f.name, "FileAttributeName": attr},
                self.headers,
            )
        )
        token = init["FileContinuationToken"]
        blocks: list[str] = []
        for n, start in enumerate(range(0, len(data), UPLOAD_BLOCK)):
            # Block ids must all have the same length.
            block_id = base64.b64encode(f"block-{n:08d}".encode()).decode()
            chunk = base64.b64encode(data[start : start + UPLOAD_BLOCK]).decode()
            await self._call(
                lambda block_id=block_id, chunk=chunk: self.client.invoke_action(
                    "UploadBlock",
                    {"BlockId": block_id, "BlockData": chunk, "FileContinuationToken": token},
                    self.headers,
                )
            )
            blocks.append(block_id)
        await self._call(
            lambda: self.client.invoke_action(
                "CommitFileBlocksUpload",
                {
                    "FileName": f.name,
                    "MimeType": f.mime,
                    "BlockList": blocks,
                    "FileContinuationToken": token,
                },
                self.headers,
            )
        )

    async def _send_multiple(self, op: Action, recs: list[Record]) -> list[Outcome]:
        if op == Action.DELETE:
            # Elastic tables only (bulk-operations#deletemultiple).
            message = DELETE_MULTIPLE
            body = delete_multiple_body(self.target, recs)
        else:
            message = MULTIPLE_MESSAGE[op]
            body = multiple_body(self.target, recs)
        try:
            data, st, ms = await self._call(
                lambda: self.client.invoke_bound_action(
                    self.target.entity_set, message, body, self.headers
                )
            )
        except _CallError as ce:
            e = ce.error
            if not_supported(e, message):
                raise _NotSupported from e
            unknown = e.status == 0 or is_duplicate(e.code, e.message)
            if op == Action.CREATE and unknown and any(r.client_id for r in recs):
                done = await self._existing([r.record_id for r in recs if r.client_id])
                if done:
                    rest = [r for r in recs if not (r.client_id and r.record_id in done)]
                    self.log(
                        f"{message}: {len(recs) - len(rest)} of {len(recs)} records already "
                        "exist (an earlier attempt made them); sending the rest"
                    )
                    sent = await self._send_multiple(op, rest) if rest else []
                    by_row = {id(o.rec): o for o in sent}
                    return [
                        by_row[id(r)]
                        if id(r) in by_row
                        else Outcome(r, _RESULT[op], r.record_id, 200, None, ALREADY_CREATED)
                        for r in recs
                    ]
            if op == Action.DELETE and len(recs) == 1 and e.status == 404:
                return [
                    Outcome(
                        recs[0],
                        "skipped",
                        recs[0].record_id,
                        404,
                        e.code,
                        "record not found (already deleted)",
                        ce.stats.retries,
                        ce.ms,
                    )
                ]
            if len(recs) == 1 or e.status in (0, *THROTTLE_STATUS):
                return [
                    Outcome(
                        r,
                        "failed",
                        r.record_id,
                        e.status or None,
                        e.code,
                        e.message,
                        ce.stats.retries,
                        ce.ms,
                    )
                    for r in recs
                ]
            mid = len(recs) // 2
            self.log(
                f"{message} of {len(recs)} failed (HTTP {e.status} {e.code or ''}: "
                f"{e.message[:200]}); splitting into {mid} + {len(recs) - mid}"
            )
            out: list[Outcome] = []
            for half in (recs[:mid], recs[mid:]):
                try:
                    out.extend(await self._send_multiple(op, half))
                except _NotSupported:
                    out.extend(await self._send_batch(half))
            return out
        ids = data.get("Ids") if isinstance(data, dict) else None
        outs = []
        for i, r in enumerate(recs):
            rid = r.record_id
            if op == Action.CREATE and ids and i < len(ids):
                rid = str(ids[i]).lower()
            outs.append(Outcome(r, _RESULT[op], rid, 200 if ids else 204, None, "", st.retries, ms))
        return outs

    def _parts(self, recs: list[Record]) -> list[BatchPart]:
        parts = []
        for r in recs:
            method, path, extra, body = batch_request(self.target, r)
            if r.request is not None and r.request.absolute_ref and body is not None:
                body["@odata.id"] = self.client.base_url + str(body["@odata.id"])
            parts.append(BatchPart(method, self.api_path + path, {**self.headers, **extra}, body))
        return parts

    async def _exchange(self, parts: list[BatchPart]) -> list[_Reply]:
        """Send parts as one `$batch`, retrying throttled parts; one reply per part."""
        results: dict[int, _Reply] = {}
        todo = list(range(len(parts)))
        retries = 0
        for attempt in range(BATCH_PART_RETRIES + 1):
            boundary = new_boundary()
            payload = build_batch([parts[i] for i in todo], boundary)
            try:
                resp, st, ms = await self._call(
                    lambda payload=payload, boundary=boundary: self.client.post_batch(
                        payload, boundary
                    )
                )
            except _CallError as ce:
                for i in todo:
                    results[i] = _Reply(None, retries + ce.stats.retries, ce.ms, ce.error)
                break
            retries += st.retries
            try:
                got = parse_batch(resp.headers.get("content-type", ""), resp.text)
            except ValueError as e:
                got = []
                self.log(f"unreadable $batch response: {e}")
            throttled: list[int] = []
            delay = 0.0
            for pos, i in enumerate(todo):
                if pos >= len(got):
                    results[i] = _Reply(None, retries, ms, missing=True)
                    continue
                p = got[pos]
                if p.status in PART_RETRY_STATUS and attempt < BATCH_PART_RETRIES:
                    throttled.append(i)
                    delay = max(delay, _part_retry_after(p, attempt))
                    continue
                results[i] = _Reply(p, retries, ms)
            if not throttled:
                break
            self.throttled += 1
            self.throttle_wait += delay
            self.aimd.on_throttle(st.epoch)
            self.log(f"{len(throttled)} $batch requests throttled; retrying in {delay:.1f}s")
            trace.record(
                "retry",
                what=f"$batch parts ({len(throttled)} of {len(todo)})",
                status=max(got[todo.index(i)].status for i in throttled),
                attempt=attempt + 1,
                max=BATCH_PART_RETRIES,
                delay_s=delay,
                request_id=trace.request_id(resp),
            )
            await self.sleep(delay)
            retries += 1
            todo = throttled
        return [results[i] for i in range(len(parts))]

    async def _send_batch(self, recs: list[Record]) -> list[Outcome]:
        replies = await self._exchange(self._parts(recs))
        whole = replies[0].error if replies and all(r.error for r in replies) else None
        splittable = whole is not None and whole.status >= 400 and whole.status not in (401, 403)
        if whole is not None and splittable and len(recs) > 1 and not is_transient(whole):
            # The whole `$batch` was refused (not just some of its requests): halve it so
            # one bad request can't sink the rest.
            mid = len(recs) // 2
            self.log(
                f"$batch of {len(recs)} refused (HTTP {whole.status} {whole.code or ''}: "
                f"{whole.message[:200]}); splitting into {mid} + {len(recs) - mid}"
            )
            return [*await self._send_batch(recs[:mid]), *await self._send_batch(recs[mid:])]
        out = []
        for r, rep in zip(recs, replies, strict=True):
            if rep.part is not None:
                out.append(self._part_outcome(r, rep.part, rep.retries, rep.ms))
                continue
            status, code, message = _reply_error(rep)
            out.append(
                Outcome(
                    r, "failed", r.record_id, status or None, code, message, rep.retries, rep.ms
                )
            )
        doubt = [
            o
            for o in out
            if o.result == "failed"
            and o.rec.op == Action.CREATE
            and o.rec.client_id
            and (not o.status or is_duplicate(o.code, o.message))
        ]
        if doubt:
            done = await self._existing([o.rec.record_id for o in doubt])
            for o in doubt:
                if o.rec.record_id in done:
                    o.result, o.status, o.code = RESULT[Action.CREATE], 200, None
                    o.message = ALREADY_CREATED
        return out

    async def _existing(self, ids: list[str | None]) -> set[str]:
        """Which of these record ids exist (lower case); empty when that can't be read."""
        want = [i.lower() for i in ids if i]
        found: set[str] = set()
        pk = self.target.primary_id
        for start in range(0, len(want), EXISTS_CHUNK):
            chunk = want[start : start + EXISTS_CHUNK]
            params = {"$select": pk, "$filter": " or ".join(f"{pk} eq {i}" for i in chunk)}
            try:
                data, _, _ = await self._call(
                    lambda params=params: self.client.get(self.target.entity_set, params)
                )
            except _CallError as ce:
                self.log(f"could not check which records exist: {ce.error.message[:200]}")
                return found
            for rec in data.get("value") or []:
                if rec.get(pk):
                    found.add(str(rec[pk]).lower())
        return found

    def _part_outcome(self, r: Record, p: PartResponse, retries: int, ms: int) -> Outcome:
        if p.status < 300:
            if r.request is not None:
                rid, msg = _response_id(r, p)
                if rid and r.record_id and rid != r.record_id:
                    msg = f"from {r.record_id}" + (f"; {msg}" if msg else "")
                return Outcome(
                    r, RESULT[r.op], rid or r.record_id, p.status, None, msg, retries, ms
                )
            rid = r.record_id or (entity_id(p.headers) if r.op != Action.DELETE else None)
            return Outcome(r, RESULT[r.op], rid, p.status, None, "", retries, ms)
        code, message = p.error()
        if r.checked and r.request is None and p.status in (404, 412):
            if r.op != Action.DELETE or p.status == 412:
                why = (
                    "the record was deleted since it was read"
                    if p.status == 404
                    else "the record was created since it was read"
                    if r.if_none_match and not r.etag
                    else "the record changed since it was read"
                )
                return Outcome(r, CHANGED, r.record_id, p.status, CHANGED_CODE, why, retries, ms)
        if r.op == Action.DELETE and p.status == 404:
            return Outcome(
                r,
                "skipped",
                r.record_id,
                404,
                code,
                "record not found (already deleted)",
                retries,
                ms,
            )
        return Outcome(r, "failed", r.record_id, p.status, code, message, retries, ms)


def _reply_error(rep: _Reply) -> tuple[int | None, str | None, str]:
    """(status, code, message) of a failed reply; status None when it succeeded."""
    if rep.error is not None:
        return rep.error.status or 0, rep.error.code, rep.error.message
    if rep.missing:
        return 0, "NoResponse", "no response for this request in the $batch reply"
    assert rep.part is not None
    if rep.part.status < 300:
        return None, None, ""
    code, message = rep.part.error()
    return rep.part.status, code, message


def _part_retry_after(p: PartResponse, attempt: int) -> float:
    try:
        secs = float(p.headers.get("retry-after", ""))
    except ValueError:
        return min(2.0**attempt, 30.0)
    return min(max(0.0, secs), MAX_RETRY_AFTER) if secs == secs else min(2.0**attempt, 30.0)


def outcome_row(o: Outcome) -> tuple[Any, ...]:
    """Row for Store.commit_batch."""
    msg = f"{o.code}: {o.message}" if o.code and o.message else o.message
    return (o.rec.row, o.rec.op.value, o.rec.match_key, o.record_id, o.result, o.status, msg)
