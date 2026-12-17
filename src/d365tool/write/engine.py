"""Plan (dry-run) and execute writes, with persisted plans, checkpoints and run logs.

Reliability: every batch's per-row outcomes and its checkpoint are stored in one
transaction (`Store.commit_batch`), so `resume_run` re-sends only batches without a
checkpoint. A batch whose outcome is unknown (the process died or the connection dropped
mid-request) is therefore sent again, and that is safe:

- creates planned with `id_seed` carry a client-side id derived from the seed and the row
  (uuid5), so a repeated create is answered "duplicate key"; the executor then reads which
  of those ids exist and reports them as created ("already created"), sending only the rest;
- update and upsert write the same values again (idempotent);
- a delete answered 404 is reported as skipped ("already deleted").

Not covered: message actions (assign, merge, setstate, ...) whose effect isn't idempotent,
and creates whose primary key comes from the input or that were planned without a seed.

Outages: a batch whose every record failed for want of the service (no reply, 408, 429,
502-504) is sent again after waits of 15 s doubling to 2 min, for up to the client's
`retry.outage_wait` seconds; only then is it held, and three such batches in a row stop the
run (`ServiceUnavailable`, resumable). An unexpected error in a worker stops the other
workers after their batch in flight and leaves the run interrupted (resumable).
"""

from __future__ import annotations

import asyncio
import getpass
import hashlib
import json
import time
import traceback
import uuid
import zlib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel

from d365tool import trace
from d365tool.client import DataverseClient, DataverseError
from d365tool.config import Profile
from d365tool.metadata.cache import MetadataCache
from d365tool.metadata.models import EntityMeta, MetadataProvider
from d365tool.oscompat import safe_name
from d365tool.pacing import describe as describe_pace
from d365tool.pacing import paced_write_options
from d365tool.store import Store
from d365tool.write import parties as partylists
from d365tool.write.actions import build_requests, check_action, related_entities
from d365tool.write.aimd import AIMD
from d365tool.write.coerce import converts_local, is_empty, parse_datetime
from d365tool.write.diff import drop_unchanged
from d365tool.write.duprules import DuplicateRule, check_rule, load_rule, resolve_rule_matches
from d365tool.write.executor import (
    CHANGED,
    RESULT,
    WRITTEN_RESULTS,
    Executor,
    Outcome,
    Recheck,
    make_batches,
    outcome_row,
)
from d365tool.write.impersonate import (
    PRIVILEGE,
    Caller,
    ImpersonationError,
    has_privilege,
    resolve_caller,
)
from d365tool.write.inputkeys import InputKeys
from d365tool.write.logs import RunLogs, iso
from d365tool.write.lookups import LookupCache, resolve_lookup
from d365tool.write.options import apply_new_options, insert_new_options
from d365tool.write.payloads import Record, Target, batch_request, multiple_target
from d365tool.write.prepare import (
    NewOption,
    RowIssue,
    WriteSpecError,
    bind_targets,
    build_records,
    check_writable,
    dedupe,
    lookup_targets,
    party_types,
    resolve_columns,
    resolve_match,
    resolve_pending,
    stats_warnings,
)
from d365tool.write.spec import CRUD_ACTIONS, Action, WriteSpec
from d365tool.write.timezone import (
    InputTimeZone,
    TimeZoneError,
    local_hours,
    parse_time_zone,
    resolve_user_offsets,
)

DEFAULT_PLAN_TTL = 15 * 60.0
PLAN_ISSUES_KEPT = 100
WRITTEN = WRITTEN_RESULTS
# Awaited with the batch index before each batch; raising stops the run.
Gate = Callable[[int], Awaitable[None]]


class WriteGuardError(Exception):
    """A write was refused (read-only profile, expired / unknown plan, invalid rows, ...)."""


class ServiceUnavailable(WriteGuardError):
    """The run stopped because the service can't be reached or used (no replies, 502 / 503
    / 504, throttling that outlasted the retries, no access token). The run is "stopped"
    and resumable; the batches that failed this way are sent again on resume."""


# This many batches in a row failing only for want of the service stop the run.
OUTAGE_BATCHES = 3
OUTAGE_STATUS = {0, 408, 429, 502, 503, 504}


def _outage(outs: list[Outcome]) -> str | None:
    """Why every record of a batch failed for want of the service, if they all did."""
    if not outs or any(o.result != "failed" for o in outs):
        return None
    if any(o.code == "TokenError" for o in outs):
        return "no access token"
    if all((o.status or 0) in OUTAGE_STATUS for o in outs):
        first = outs[0]
        what = f"HTTP {first.status}" if first.status else "no reply"
        return f"{what}: {first.message[:200]}" if first.message else what
    return None


class WritePlan(BaseModel):
    id: str
    profile: str
    entity: str
    entity_set: str
    action: Action
    spec: WriteSpec
    created_at: float
    expires_at: float
    rows_read: int
    counts: dict[str, int]
    batches: int
    invalid_count: int
    skipped_count: int
    invalid: list[RowIssue]
    skipped: list[RowIssue]
    samples: list[dict[str, Any]]
    warnings: list[str]
    fingerprint: str
    uses_xmultiple: bool
    unchanged_count: int = 0
    new_options: list[NewOption] = []
    lookup_requests: int = 0
    # The user the writes are sent on behalf of (options.impersonate).
    caller: Caller | None = None
    # Elastic table: deletes go through DeleteMultiple.
    elastic: bool = False
    # Values changed or left out while preparing rows (see `prepare.stats_warnings`).
    stats: dict[str, int] = {}

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def expired(self, now: float | None = None) -> bool:
        return (now if now is not None else time.time()) >= self.expires_at


class RunResult(BaseModel):
    run_id: int
    plan_id: str
    profile: str
    entity: str
    action: Action
    status: str  # ok / completed_with_errors / failed / interrupted
    rows_read: int
    counts: dict[str, int]
    log_dir: str
    started_at: float
    finished_at: float
    requests: int
    throttled_requests: int
    throttle_wait_s: float
    peak_concurrency: int
    fallback_to_batch: list[str]
    # The user the writes acted as (`{"id", "name"}`): options.impersonate or Run as.
    acting_as: dict[str, str] | None = None
    # The pace in effect ("pace: auto from 4 up to 8 parallel, batches of 200, ...") and the
    # parallelism Dataverse last recommended (x-ms-dop-hint).
    pace: str | None = None
    dop_hint: int | None = None

    @property
    def written(self) -> int:
        return sum(self.counts.get(k, 0) for k in WRITTEN)

    @property
    def failed(self) -> int:
        return self.counts.get("failed", 0)

    @property
    def changed_since_review(self) -> int:
        """Change-checked writes refused because the record changed since it was read."""
        return self.counts.get(CHANGED, 0)


ID_NAMESPACE = uuid.UUID("6f1c2b0e-3d5a-5e8f-9b47-d365d365d365")


def deterministic_id(seed: str, row: int) -> str:
    """The id a create of input row `row` gets under `seed` (same inputs, same id)."""
    return str(uuid.uuid5(ID_NAMESPACE, f"{seed}:{row}"))


def fingerprint(rows: list[dict[str, Any]]) -> str:
    h = hashlib.sha256()
    for r in rows:
        h.update(json.dumps(r, sort_keys=True, default=str).encode())
    return h.hexdigest()


def _pack(data: dict[str, Any]) -> bytes:
    return zlib.compress(json.dumps(data, default=str).encode("utf-8"))


def _unpack(blob: bytes) -> dict[str, Any]:
    return json.loads(zlib.decompress(blob).decode("utf-8"))


async def plan_write(
    rows: list[dict[str, Any]],
    spec: WriteSpec,
    *,
    store: Store,
    profile_name: str,
    client: DataverseClient | None = None,
    columns: list[str] | None = None,
    metadata: MetadataProvider | None = None,
    ttl_seconds: float = DEFAULT_PLAN_TTL,
    sample_size: int = 5,
    now: Callable[[], float] = time.time,
    base_dir: Path | None = None,
    lookup_cache: LookupCache | None = None,
    id_seed: str | None = None,
    row_offset: int = 0,
    input_keys: InputKeys | None = None,
    chunk: int = 0,
) -> WritePlan:
    """Validate and resolve every row, persist the result as a plan and return its summary.

    Reads metadata and runs read-only queries (match lookups, text lookups, current values
    for ignore_unchanged, FetchXML conversion) but writes nothing to Dataverse. Raises
    WriteSpecError when the spec doesn't fit the entity or input.

    `id_seed`: creates without a mapped primary key get the id
    `deterministic_id(id_seed, row_offset + row)` (see the module docstring).

    `input_keys`: when the input is planned in chunks, duplicate rows are also detected
    against the earlier chunks (`chunk` is this one's index; see `write.inputkeys`).
    """
    columns = columns if columns is not None else list(rows[0].keys()) if rows else []
    # Batch size and concurrency the spec leaves unset come from the profile's pacing.
    pacing = getattr(getattr(client, "profile", None), "pacing", None)
    if pacing is not None:
        spec = spec.model_copy(update={"options": paced_write_options(spec.options, pacing)})
    cache = MetadataCache(client, store) if metadata is None else None

    async def entity_meta(name: str) -> EntityMeta:
        if cache is not None:
            return await cache.get(name)
        assert metadata is not None
        return metadata.get_entity(name)

    async def ensure(names: set[str]) -> MetadataProvider:
        if cache is not None:
            await cache.ensure(names)
            return cache.provider()
        assert metadata is not None
        for n in names:
            metadata.get_entity(n)
        return metadata

    async def query(entity_set: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert client is not None
        return [r async for r in client.iter_records(entity_set, params)]

    entity = await entity_meta(spec.entity)
    bindings = resolve_columns(spec, entity, columns)
    warnings = check_action(spec, entity)
    extra_requests = 0
    try:
        tz = parse_time_zone(spec.options.input_time_zone)
    except TimeZoneError as e:
        raise WriteSpecError(str(e)) from None
    caller: Caller | None = None
    if spec.options.impersonate:
        caller = await _impersonation(spec.options.impersonate, client, query, warnings)
        extra_requests += 2
    rule: DuplicateRule | None = None
    if spec.match.duplicate_rule:
        if client is None:
            raise WriteSpecError("Matching on a duplicate detection rule needs a connection")
        rule = await load_rule(spec.match.duplicate_rule, query)
        warnings += check_rule(rule, entity)
        extra_requests += 2
    parties = party_types(bindings, rows)
    needed = lookup_targets(bindings) | parties | related_entities(spec, entity)
    needed |= {b.lookup.entity for b in bindings if b.lookup}
    provider = await ensure(needed)
    bind_targets(bindings, provider)
    match = resolve_match(spec, entity, bindings, rule)
    warnings += check_writable(spec, match, bindings, entity)
    if tz is not None and tz.kind == "user":
        extra_requests += await _user_offsets(tz, bindings, rows, client, caller)
    lookups: dict[str, dict[int, tuple[str, Any]]] = {}
    lcache = lookup_cache if lookup_cache is not None else LookupCache()
    before = lcache.requests
    for b in bindings:
        if b.lookup is not None:
            try:
                lookups[b.name] = await resolve_lookup(
                    b.lookup, rows, provider, query if client else None, lcache
                )
            except ValueError as e:
                raise WriteSpecError(str(e)) from None
    party_sets = {t: provider.get_entity(t).entity_set_name for t in parties}
    built = build_records(
        spec,
        entity,
        match,
        bindings,
        rows,
        lookups=lookups,
        party_sets=party_sets,
        base_dir=base_dir,
        to_utc=tz.to_utc if tz is not None else None,
        rule=rule,
    )
    records, invalid, pending, skipped = built.records, built.invalid, built.pending, built.skipped
    dupes: list[RowIssue] = []
    if spec.action in CRUD_ACTIONS:
        records, dupes, dup_skipped = dedupe(records, pending, match.on_duplicate_input, row_offset)
        skipped += dup_skipped
        if input_keys is not None:
            records, more_dupes, dup_skipped = input_keys.check(
                records, pending, match.on_duplicate_input, chunk=chunk, row_offset=row_offset
            )
            dupes += more_dupes
            skipped += dup_skipped
    if pending:
        if client is None:
            raise WriteSpecError("Matching on fields needs a connection for the lookup query")
        if rule is not None:
            records, not_found, more, n = await resolve_rule_matches(
                rule, entity, match, bindings, records, pending, query
            )
            extra_requests += n
        else:
            records, not_found, more = await resolve_pending(
                spec, entity, match, bindings, records, pending, query
            )
        invalid += not_found
        skipped += more
    if any(partylists.needs_merge(r) for r in records):
        if client is None:
            raise WriteSpecError("Updating party lists needs a connection to read current parties")
        current, n = await partylists.read_parties(records, query)
        extra_requests += n
        kinds = partylists.party_types(current)
        sets_provider = await ensure(kinds)
        sets = {k: sets_provider.get_entity(k).entity_set_name for k in kinds}
        warnings += partylists.merge(entity, records, current, sets)
    unchanged: list[RowIssue] = []
    if spec.options.ignore_unchanged and spec.action in (Action.UPDATE, Action.UPSERT):
        if client is None:
            raise WriteSpecError("ignore_unchanged needs a connection to read current values")
        records, unchanged, _ = await drop_unchanged(entity, bindings, records, query)
        skipped += unchanged
    if not spec.action.is_crud:

        async def to_query_expression(fetchxml: str) -> dict[str, Any]:
            assert client is not None
            lit = quote("'" + fetchxml.replace("'", "''") + "'", safe="")
            data = await client.call_function(f"FetchXmlToQueryExpression(FetchXml=@p)?@p={lit}")
            q = data.get("Query") or {}
            return {k: v for k, v in q.items() if not k.startswith("@")}

        records, bad, more = await build_requests(
            spec, entity, records, rows, provider, to_query_expression if client else None
        )
        invalid += bad
        skipped += more
    empty = [r for r in records if r.op == Action.UPDATE and not r.body and not r.has_followups]
    if empty:
        records = [r for r in records if not any(r is e for e in empty)]
        skipped += [
            RowIssue(
                row=r.row, code="NO_CHANGES", message="no columns to update", match_key=r.match_key
            )
            for r in empty
        ]
    skipped.sort(key=lambda i: i.row)
    invalid = sorted(invalid + dupes, key=lambda i: i.row)
    warnings += stats_warnings(built.stats)
    if built.new_options:
        warnings.append(
            f"{len(built.new_options)} new option(s) will be added: "
            + ", ".join(f"{n.attribute}='{n.label}'" for n in built.new_options[:10])
        )

    if spec.options.duplicate_detection:
        # Duplicate detection is documented for single create / update requests, so these
        # go through $batch rather than CreateMultiple / UpdateMultiple.
        for r in records:
            if r.op in (Action.CREATE, Action.UPDATE, Action.UPSERT) and r.request is None:
                r.batch_only = True
    if id_seed is not None:
        for r in records:
            if r.op == Action.CREATE and r.record_id is None and r.request is None:
                r.record_id = deterministic_id(id_seed, row_offset + r.row)
                r.client_id = True
    if spec.options.max_records is not None and len(records) > spec.options.max_records:
        raise WriteSpecError(
            f"{len(records)} records exceeds max_records={spec.options.max_records}; "
            "split the input or raise the cap"
        )
    target = Target(
        logical_name=entity.logical_name,
        entity_set=entity.entity_set_name,
        primary_id=entity.primary_id_attribute,
    )
    counts = {a.value: 0 for a in CRUD_ACTIONS}
    if not spec.action.is_crud:
        counts[spec.action.value] = 0
    for r in records:
        counts[r.op.value] += 1
    samples: list[dict[str, Any]] = []
    for r in records[:sample_size]:
        sample: dict[str, Any] = {"op": r.op.value, "row": r.row}
        if r.op == Action.DELETE or r.request is not None or r.batch_only:
            method, path, _, body = batch_request(target, r)
            sample["request"] = f"{method} {path}"
            if body is not None:
                sample["body"] = body
        else:
            sample["target"] = multiple_target(target, r)
        if r.state:
            sample["then_state"] = r.state
        if r.files:
            sample["then_upload"] = [f"{f.attribute}: {f.name}" for f in r.files]
        if r.also_ids:
            sample["also"] = r.also_ids
        samples.append(sample)
    created = now()
    plan = WritePlan(
        id=uuid.uuid4().hex,
        profile=profile_name,
        entity=entity.logical_name,
        entity_set=entity.entity_set_name,
        action=spec.action,
        spec=spec,
        created_at=created,
        expires_at=created + ttl_seconds,
        rows_read=len(rows),
        counts=counts,
        batches=len(make_batches(records, spec.options.batch_size)),
        invalid_count=len(invalid),
        skipped_count=len(skipped),
        invalid=invalid[:PLAN_ISSUES_KEPT],
        skipped=skipped[:PLAN_ISSUES_KEPT],
        samples=samples,
        warnings=warnings,
        fingerprint=fingerprint(rows),
        uses_xmultiple=any(
            r.op.is_crud and r.op != Action.DELETE and not r.batch_only for r in records
        ),
        unchanged_count=len(unchanged),
        new_options=built.new_options,
        lookup_requests=lcache.requests - before + extra_requests,
        caller=caller,
        elastic=entity.is_elastic,
        stats=built.stats,
    )
    blob = _pack(
        {
            "target": target.model_dump(),
            "columns": columns,
            "rows": rows,
            "records": [r.model_dump(mode="json") for r in records],
            "invalid": [i.model_dump() for i in invalid],
            "skipped": [i.model_dump() for i in skipped],
            "new_options": [n.model_dump() for n in built.new_options],
        }
    )
    store.prune_plans(created - 86400)
    store.put_plan(
        plan.id,
        profile_name,
        plan.entity,
        plan.action.value,
        plan.created_at,
        plan.expires_at,
        plan.model_dump_json(),
        blob,
    )
    return plan


async def _impersonation(
    text: str,
    client: DataverseClient | None,
    query: Callable[[str, dict[str, Any]], Awaitable[list[dict[str, Any]]]],
    warnings: list[str],
) -> Caller:
    """Resolve options.impersonate and check the signed-in user may act for others."""
    if client is None:
        raise WriteSpecError("impersonate needs a connection to find the user")
    try:
        caller = await resolve_caller(text, query)
    except ImpersonationError as e:
        raise WriteSpecError(str(e)) from None
    me = await client.whoami(act_as=False)
    uid = str(me.get("UserId") or "")
    if uid:
        try:
            ok = await has_privilege(client.call_function, uid)
        except DataverseError as e:
            warnings.append(f"could not check {PRIVILEGE} for the signed-in user: {e.message}")
        else:
            if not ok:
                raise WriteSpecError(
                    f"impersonate: the signed-in user lacks the {PRIVILEGE} privilege (the "
                    "Delegate role or a role granting Act on Behalf of Another User) needed "
                    f"to write as {caller.label}"
                )
    warnings.append(f"writes are sent as {caller.label}")
    return caller


async def _user_offsets(
    tz: InputTimeZone,
    bindings: list[Any],
    rows: list[dict[str, Any]],
    client: DataverseClient | None,
    caller: Caller | None,
) -> int:
    values = []
    for b in bindings:
        if b.source is None or not converts_local(b.attr):
            continue
        for r in rows:
            raw = r.get(b.source)
            if is_empty(raw):
                continue
            try:
                values.append(parse_datetime(raw))
            except ValueError:
                continue
    hours = local_hours(values)
    if not hours:
        return 0
    if client is None:
        raise WriteSpecError("input_time_zone: user needs a connection")
    uid = caller.systemuserid if caller else str((await client.whoami()).get("UserId") or "")
    try:
        return await resolve_user_offsets(tz, client.call_function, uid, hours)
    except (TimeZoneError, DataverseError) as e:
        raise WriteSpecError(f"input_time_zone: user: {e}") from None


def load_plan(store: Store, plan_id: str) -> WritePlan:
    row = store.get_plan(plan_id)
    if row is None:
        raise WriteGuardError(f"No plan '{plan_id}'. Run a dry-run (plan_write) first.")
    return WritePlan.model_validate_json(row["plan_json"])


def load_plan_data(store: Store, plan_id: str) -> dict[str, Any]:
    """The full stored plan: input rows, records, invalid and skipped rows (not truncated)."""
    row = store.get_plan(plan_id)
    if row is None:
        raise WriteGuardError(f"No plan '{plan_id}'.")
    return _unpack(row["records"])


def pack_plan_data(data: dict[str, Any]) -> bytes:
    """A plan's records in the stored form (`load_plan_data` reads it back)."""
    return _pack(data)


def unpack_plan_data(blob: bytes) -> dict[str, Any]:
    return _unpack(blob)


def save_plan_data(store: Store, plan_id: str, data: dict[str, Any]) -> None:
    """Replace the records of an unexecuted plan (e.g. with the versions read for the
    change check); its summary stays."""
    row = store.get_plan(plan_id)
    if row is None:
        raise WriteGuardError(f"No plan '{plan_id}'.")
    if row["executed_run_id"] is not None:
        raise WriteGuardError(f"Plan {plan_id} already ran as run {row['executed_run_id']}")
    store.update_plan(plan_id, row["plan_json"], _pack(data))


def import_plan(
    store: Store,
    plan: WritePlan,
    data: dict[str, Any],
    *,
    ttl_seconds: float,
    now: Callable[[], float] = time.time,
) -> WritePlan:
    """Store a copy of a plan made elsewhere (a reviewed dry run's) as a new, unexecuted
    plan with its own id, and return it. Counts follow `data`'s records and rows."""
    records = [Record.model_validate(r) for r in data["records"]]
    counts = {a.value: 0 for a in CRUD_ACTIONS}
    if not plan.action.is_crud:
        counts[plan.action.value] = 0
    for r in records:
        counts[r.op.value] = counts.get(r.op.value, 0) + 1
    invalid = [RowIssue.model_validate(i) for i in data["invalid"]]
    skipped = [RowIssue.model_validate(i) for i in data["skipped"]]
    created = now()
    copy = plan.model_copy(
        update={
            "id": uuid.uuid4().hex,
            "created_at": created,
            "expires_at": created + ttl_seconds,
            "rows_read": len(data["rows"]),
            "counts": counts,
            "batches": len(make_batches(records, plan.spec.options.batch_size)),
            "invalid_count": len(invalid),
            "skipped_count": len(skipped),
            "invalid": invalid[:PLAN_ISSUES_KEPT],
            "skipped": skipped[:PLAN_ISSUES_KEPT],
            "unchanged_count": sum(1 for i in skipped if i.code == "UNCHANGED"),
        }
    )
    store.put_plan(
        copy.id,
        copy.profile,
        copy.entity,
        copy.action.value,
        copy.created_at,
        copy.expires_at,
        copy.model_dump_json(),
        _pack(data),
    )
    return copy


def retract_rows(
    store: Store,
    plan_id: str,
    issues: list[RowIssue],
    *,
    keep_as: str | None = None,
    keep_rows: set[int] | None = None,
) -> dict[str, int]:
    """Drop the records of rows (1-based in the plan's input) from an unexecuted plan,
    recording them as skipped with the given issues; returns the records dropped by
    operation. Rows with no record (already invalid or skipped) are left as they are.
    `keep_as`: the dropped records of `keep_rows` (default: all) are kept, not sent, in the
    plan data under that key (e.g. rows a guard held back, for the review)."""
    row = store.get_plan(plan_id)
    if row is None:
        raise WriteGuardError(f"No plan '{plan_id}'.")
    if row["executed_run_id"] is not None:
        raise WriteGuardError(f"Plan {plan_id} already ran as run {row['executed_run_id']}")
    plan = WritePlan.model_validate_json(row["plan_json"])
    data = _unpack(row["records"])
    by_row = {i.row: i for i in issues}
    kept: list[dict[str, Any]] = []
    dropped: dict[str, int] = {}
    hits: list[RowIssue] = []
    for rec in data["records"]:
        issue = by_row.get(rec["row"])
        if issue is None:
            kept.append(rec)
            continue
        op = str(rec["op"])
        dropped[op] = dropped.get(op, 0) + 1
        hits.append(issue)
        if keep_as is not None and (keep_rows is None or rec["row"] in keep_rows):
            data.setdefault(keep_as, []).append(rec)
    if not hits:
        return {}
    data["records"] = kept
    skipped = [*data["skipped"], *(i.model_dump() for i in hits)]
    skipped.sort(key=lambda i: i["row"])
    data["skipped"] = skipped
    records = [Record.model_validate(r) for r in kept]
    for op, n in dropped.items():
        plan.counts[op] = plan.counts.get(op, 0) - n
    plan.skipped_count += len(hits)
    plan.skipped = [RowIssue.model_validate(i) for i in skipped[:PLAN_ISSUES_KEPT]]
    gone = {i.row for i in hits}
    plan.samples = [s for s in plan.samples if s.get("row") not in gone]
    plan.batches = len(make_batches(records, plan.spec.options.batch_size))
    store.update_plan(plan_id, plan.model_dump_json(), _pack(data))
    return dropped


def require_writes(profile_name: str, profile: Profile) -> None:
    if not profile.allow_writes:
        raise WriteGuardError(
            f"Profile '{profile_name}' is read-only. Set `allow_writes: true` on it in "
            "profiles.yaml to allow writes (keep production profiles read-only)."
        )


async def execute_plan(
    plan_id: str,
    *,
    client: DataverseClient,
    store: Store,
    profile_name: str,
    profile: Profile,
    log_root: Path | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    now: Callable[[], float] = time.time,
    gate: Gate | None = None,
    log_dir: Path | None = None,
    failed_before: int = 0,
    recheck: Recheck | None = None,
) -> RunResult:
    """Run a plan made by `plan_write`. Refuses read-only profiles and expired or used plans.

    Records carrying a version (`Record.etag`, `if_none_match`) are written only when their
    record is unchanged; a refused one ends `changed_since_review` and is not sent again.
    `recheck` (see `executor.Recheck`) tells which of those already hold the planned values
    (an earlier attempt of the same batch wrote them): they count as written.

    `gate(batch_index)` is awaited before each batch is sent; when it raises, batches in
    flight finish and are checkpointed, nothing more is sent, the run is recorded as
    "stopped" (resumable with `resume_run`) and the exception propagates. `log_dir` puts the
    logs in that folder (appending) instead of `<log_root>/<job>/<run id>`.
    `failed_before`: rows of the same input that already failed in earlier runs (the
    chunks of a job before this one), counted against `max_errors`."""
    plan = load_plan(store, plan_id)
    require_writes(profile_name, profile)
    if plan.profile != profile_name:
        raise WriteGuardError(f"Plan {plan_id} was made for profile '{plan.profile}'")
    if plan.expired(now()):
        raise WriteGuardError(f"Plan {plan_id} expired at {iso(plan.expires_at)}; plan again")
    row = store.get_plan(plan_id)
    assert row is not None
    if row["executed_run_id"] is not None:
        raise WriteGuardError(f"Plan {plan_id} already ran as run {row['executed_run_id']}")
    if plan.invalid_count and plan.spec.errors.mode == "fail":
        raise WriteGuardError(
            f"{plan.invalid_count} invalid rows; fix them or use errors mode 'redirect'"
        )
    max_errors = plan.spec.errors.max_errors
    if max_errors is not None and plan.invalid_count + failed_before > max_errors:
        raise WriteGuardError(
            f"{plan.invalid_count + failed_before} invalid rows exceeds "
            f"max_errors={max_errors}; nothing written"
        )
    data = _unpack(row["records"])
    # A Run as user that is gone or disabled fails here, before a run is recorded.
    await client.run_as()
    run_id = store.start_run("load", plan.entity)
    if not store.claim_plan(plan_id, run_id):
        store.finish_run(run_id, "failed", detail="plan already claimed")
        raise WriteGuardError(f"Plan {plan_id} is already running")
    folder = log_dir or (
        (log_root or Path("logs")).resolve()
        / safe_name(plan.spec.job or plan.entity, default="load", max_len=60)
        / str(run_id)
    )
    records = [Record.model_validate(r) for r in data["records"]]
    batches = make_batches(records, plan.spec.options.batch_size)
    store.start_write_run(
        run_id, plan_id, profile_name, plan.entity, plan.action.value, str(folder), len(batches)
    )
    return await _run(
        store,
        client,
        plan,
        data,
        run_id,
        folder,
        resume=False,
        on_progress=on_progress,
        sleep=sleep,
        gate=gate,
        failed_before=failed_before,
        recheck=recheck,
    )


async def resume_run(
    run_id: int,
    *,
    client: DataverseClient,
    store: Store,
    profile_name: str,
    profile: Profile,
    on_progress: Callable[[int, int], None] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    gate: Gate | None = None,
    failed_before: int = 0,
    recheck: Recheck | None = None,
) -> RunResult:
    """Continue a run, skipping batches whose checkpoint was committed; a batch that was
    in flight when the run stopped is sent again (see the module docstring)."""
    require_writes(profile_name, profile)
    wr = store.get_write_run(run_id)
    run = store.get_run(run_id)
    if wr is None or run is None:
        raise WriteGuardError(f"No load run {run_id} in profile '{profile_name}'")
    if run["status"] in ("ok", "completed_with_errors"):
        raise WriteGuardError(f"Run {run_id} already finished ({run['status']})")
    plan = load_plan(store, wr["plan_id"])
    row = store.get_plan(wr["plan_id"])
    assert row is not None
    await client.run_as()
    store.reopen_run(run_id)
    return await _run(
        store,
        client,
        plan,
        _unpack(row["records"]),
        run_id,
        Path(wr["log_dir"]),
        resume=True,
        on_progress=on_progress,
        sleep=sleep,
        gate=gate,
        failed_before=failed_before,
        recheck=recheck,
    )


async def _run(
    store: Store,
    client: DataverseClient,
    plan: WritePlan,
    data: dict[str, Any],
    run_id: int,
    folder: Path,
    *,
    resume: bool,
    on_progress: Callable[[int, int], None] | None,
    sleep: Callable[[float], Awaitable[None]],
    gate: Gate | None = None,
    failed_before: int = 0,
    recheck: Recheck | None = None,
) -> RunResult:
    spec = plan.spec
    target = Target.model_validate(data["target"])
    rows: list[dict[str, Any]] = data["rows"]
    records = [Record.model_validate(r) for r in data["records"]]
    batches = make_batches(records, spec.options.batch_size)
    started = time.time()
    logs = RunLogs(folder, run_id, plan.profile, plan.entity, data["columns"])
    aimd = AIMD.from_option(spec.options.concurrency, spec.options.max_concurrency)
    headers = spec.bypass_headers()
    # options.impersonate, else the profile's Run as; batch parts carry it too.
    caller = plan.caller or await client.run_as()
    if caller is not None:
        headers.update(caller.headers())
    ex = Executor(
        client,
        target,
        aimd,
        headers,
        sleep=sleep,
        log=logs.log,
        caller=caller,
        elastic=plan.elastic,
        recheck=recheck,
    )
    prev_hook = client.on_retry
    client.on_retry = ex.on_retry
    limiter = getattr(client, "limiter", None)
    rpm = limiter.per_minute if limiter is not None else None

    def pace_line() -> str:
        return describe_pace(
            concurrency=spec.options.concurrency,
            max_concurrency=aimd.configured_max if aimd.adaptive else None,
            batch_size=spec.options.batch_size,
            requests_per_minute=rpm,
            dop_hint=aimd.hint,
        )

    def on_dop_hint(hint: int) -> None:
        if aimd.set_hint(hint):
            logs.log(
                f"Dataverse recommends {hint} parallel requests (x-ms-dop-hint); "
                f"concurrency now at most {aimd.maximum}"
            )

    prev_hint = getattr(client, "on_dop_hint", None)
    client.on_dop_hint = on_dop_hint
    if getattr(client, "dop_hint", None):
        aimd.set_hint(client.dop_hint)
    status = "interrupted"
    redirect = spec.errors.mode != "ignore"
    max_errors = spec.errors.max_errors
    try:
        new_options = [NewOption.model_validate(n) for n in data.get("new_options") or []]
        if new_options:
            values = await insert_new_options(
                client,
                store,
                plan.id,
                plan.entity,
                new_options,
                spec.options.language_code,
                logs.log,
            )
            apply_new_options(records, values)
        batches = make_batches(records, spec.options.batch_size)
        if resume:
            done = store.completed_batches(run_id)
            logs.log(f"resuming run {run_id}: {len(done)} of {len(batches)} batches already done")
            logs.log(pace_line())
        else:
            done = set()
            logs.log(
                f"run {run_id} plan {plan.id}: {plan.action} {plan.entity}, {len(records)} records "
                f"in {len(batches)} batches, batch size {spec.options.batch_size}, "
                f"concurrency {spec.options.concurrency}, errors {spec.errors.mode}"
            )
            logs.log(pace_line())
            if caller is not None:
                logs.log(f"writing as {caller.label}")
            _log_issues(store, logs, run_id, rows, data, spec.action, redirect)
        total = sum(len(b) for b in batches)
        progress = sum(len(b) for i, b in enumerate(batches) if i in done)
        if on_progress:
            on_progress(progress, total)
        queue: asyncio.Queue[tuple[int, list[Record]]] = asyncio.Queue()
        for i, b in enumerate(batches):
            if i not in done:
                queue.put_nowait((i, b))
        stop = asyncio.Event()
        halted: list[Exception] = []
        if max_errors is not None:
            already = store.write_result_counts(run_id).get("failed", 0) + failed_before
            if already > max_errors:
                logs.log(f"stopping: {already} failed rows exceeds max_errors")
                stop.set()

        # Batches that failed only for want of the service, not yet recorded: recorded as
        # failed once a batch gets through, left for a resume when the run stops.
        held: list[tuple[int, list[Record], list[Outcome]]] = []
        # Unexpected errors of a worker: the run ends interrupted (resumable).
        crashed: list[Exception] = []
        policy = getattr(client, "retry", None)
        outage_waits = policy.outage_delays() if policy is not None else []
        # Waits left in this outage, shared by the workers (so it lasts `outage_wait` in all).
        budget = list(outage_waits)
        pause = getattr(client, "pause", None) or sleep

        def settle(i: int, batch: list[Record], outs: list[Outcome]) -> None:
            nonlocal progress
            store.commit_batch(run_id, i, [outcome_row(o) for o in outs])
            _log_outcomes(logs, rows, outs, redirect)
            failed = sum(1 for o in outs if o.result == "failed")
            logs.log(
                f"batch {i}: {len(outs) - failed} ok, {failed} failed; "
                f"concurrency limit {aimd.limit}"
            )
            logs.flush()
            first = next((o for o in outs if o.result == "failed"), None)
            trace.record(
                "batch",
                write_run=run_id,
                batch=i,
                rows=len(outs),
                ok=len(outs) - failed,
                failed=failed,
                retries=max((o.retries for o in outs), default=0),
                **(
                    {
                        "status": first.status,
                        "code": first.code,
                        "message": first.message[:300],
                        "row": first.rec.row,
                    }
                    if first is not None
                    else {}
                ),
            )
            progress += len(batch)
            if on_progress:
                on_progress(progress, total)
            if failed and spec.errors.mode == "fail":
                logs.log("stopping: errors mode is 'fail'")
                stop.set()
            elif max_errors is not None and failed:
                total_failed = store.write_result_counts(run_id).get("failed", 0)
                total_failed += failed_before
                if total_failed > max_errors:
                    logs.log(f"stopping: {total_failed} failed rows exceeds max_errors")
                    stop.set()

        async def worker() -> None:
            while not stop.is_set():
                try:
                    i, batch = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                if gate is not None:
                    try:
                        await gate(i)
                    except Exception as e:
                        halted.append(e)
                        stop.set()
                        return
                    if stop.is_set():
                        return
                try:
                    outs = await ex.run_batch(batch)
                    why = _outage(outs)
                    while why is not None and why != "no access token" and not stop.is_set():
                        if not budget:
                            break
                        delay = budget.pop(0)
                        logs.log(
                            f"batch {i}: every record failed ({why}); the service looks "
                            f"unavailable, trying the batch again in {delay:.0f}s"
                        )
                        logs.flush()
                        trace.record(
                            "outage_wait", write_run=run_id, batch=i, delay_s=delay, reason=why
                        )
                        with trace.waiting(f"write batch {i}: service unavailable ({why})"):
                            await pause(delay)
                        if gate is not None:
                            try:
                                await gate(i)
                            except Exception as e:
                                halted.append(e)
                                stop.set()
                                return
                        outs = await ex.run_batch(batch)
                        why = _outage(outs)
                except Exception as e:
                    crashed.append(e)
                    logs.log(
                        f"batch {i}: unexpected error {type(e).__name__}: {e}\n"
                        + traceback.format_exc().rstrip()
                    )
                    logs.flush()
                    stop.set()
                    return
                if why is not None:
                    held.append((i, batch, outs))
                    logs.log(f"batch {i}: every record failed ({why})")
                    logs.flush()
                    if len(held) >= OUTAGE_BATCHES or why == "no access token":
                        if not halted:
                            halted.append(
                                ServiceUnavailable(
                                    f"stopped: {len(held)} batch(es) in a row failed because "
                                    f"Dataverse could not be used ({why}); resume the run "
                                    "when it is reachable again"
                                )
                            )
                        stop.set()
                    continue
                # The service answers again: a later outage gets the whole wait again.
                budget[:] = outage_waits
                while held:
                    settle(*held.pop(0))
                settle(i, batch, outs)

        n_workers = max(1, min(aimd.maximum, queue.qsize()))
        await asyncio.gather(*(worker() for _ in range(n_workers)))
        if crashed:
            raise crashed[0]
        if not halted:
            while held:
                settle(*held.pop(0))
        counts = store.write_result_counts(run_id)
        if halted:
            status = "stopped"
            logs.log(f"stopped before sending more batches: {halted[0]}")
        elif stop.is_set():
            status = "failed"
        elif counts.get("failed") or counts.get(CHANGED):
            status = "completed_with_errors"
        else:
            status = "ok"
    finally:
        client.on_retry = prev_hook
        client.on_dop_hint = prev_hint
        counts = store.write_result_counts(run_id)
        finished = time.time()
        result = RunResult(
            run_id=run_id,
            plan_id=plan.id,
            profile=plan.profile,
            entity=plan.entity,
            action=plan.action,
            status=status,
            rows_read=plan.rows_read,
            counts=counts,
            log_dir=str(folder),
            started_at=started,
            finished_at=finished,
            requests=ex.requests,
            throttled_requests=ex.throttled,
            throttle_wait_s=round(ex.throttle_wait, 3),
            peak_concurrency=aimd.peak,
            fallback_to_batch=sorted(a.value for a in ex.use_batch),
            acting_as={"id": caller.systemuserid, "name": caller.fullname or caller.systemuserid}
            if caller is not None
            else None,
            pace=pace_line(),
            dop_hint=aimd.hint,
        )
        summary = {
            "job": spec.job or plan.entity,
            "profile": plan.profile,
            "user": _user(),
            "start": iso(started),
            "end": iso(finished),
            "rows_read": plan.rows_read,
            **{k: counts.get(k, 0) for k in (*WRITTEN, "skipped", "failed", "unchanged")},
            **({CHANGED: counts[CHANGED]} if counts.get(CHANGED) else {}),
            "executed": sum(counts.get(RESULT[a], 0) for a in Action if not a.is_crud),
            "throttling_waits_s": result.throttle_wait_s,
            "throttled_requests": ex.throttled,
            "requests": ex.requests,
            "peak_concurrency": aimd.peak,
            "status": status,
            "run_id": run_id,
            "plan_id": plan.id,
            "entity": plan.entity,
            "action": plan.action.value,
        }
        if caller is not None:
            summary["impersonated_user"] = caller.label
        logs.log(f"finished: {status}; {json.dumps({k: v for k, v in counts.items()})}")
        logs.write_summary(summary)
        logs.close()
        store.set_write_summary(run_id, result.model_dump_json())
        store.finish_run(
            run_id,
            status,
            rows_read=plan.rows_read,
            rows_written=result.written,
            rows_failed=result.failed,
            detail=json.dumps({"log_dir": str(folder), "plan_id": plan.id}),
        )
    if halted:
        raise halted[0]
    return result


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return ""


def _log_issues(
    store: Store,
    logs: RunLogs,
    run_id: int,
    rows: list[dict[str, Any]],
    data: dict[str, Any],
    action: Action,
    redirect: bool = True,
) -> None:
    ops: list[tuple[Any, ...]] = []
    for kind, result in (("invalid", "failed"), ("skipped", "skipped")):
        for raw in data[kind]:
            issue = RowIssue.model_validate(raw)
            res = "unchanged" if issue.code == "UNCHANGED" else result
            msg = f"{issue.code}: {issue.message}"
            rid = issue.record_id
            ops.append((issue.row, action.value, issue.match_key, rid, res, None, msg))
            logs.op(action.value, issue.match_key, rid, res, None, 0, 0, msg)
            if res == "failed" and redirect:
                logs.rejected(rows[issue.row - 1], issue.code, issue.message)
    if ops:
        store.commit_batch(run_id, None, ops)
        logs.log(f"{len(ops)} rows rejected or skipped before sending")


def _log_outcomes(
    logs: RunLogs, rows: list[dict[str, Any]], outs: list[Outcome], redirect: bool = True
) -> None:
    for o in outs:
        msg = f"{o.code}: {o.message}" if o.code and o.message else o.message
        logs.op(
            o.rec.op.value,
            o.rec.match_key,
            o.record_id,
            o.result,
            o.status,
            o.retries,
            o.duration_ms,
            msg,
        )
        if o.result == "failed" and redirect:
            logs.rejected(rows[o.rec.row - 1], o.code or f"HTTP{o.status or ''}", o.message)
