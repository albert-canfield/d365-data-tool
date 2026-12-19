"""Write a revert plan for real.

Dataverse records go through the write engine as one plan per destination: restores as
updates, deletes and recreates as such, each restore and delete with `If-Match` (the
version the revert plan read), so a record changed since then is refused and listed as
"changed since the run". Recreates carry the record's id. The destination's write options
(bypass headers, batch size) and business-logic switches (plug-ins, workflows, auditing
switched off around the writes) are the original destination's.

F&O / Business Central records are written one request each, with `If-Match` when the
plan has the record's version. Local files are restored or removed only while they still
hold what the run wrote.

The revert keeps revert data of its own (`revert.data`) so it can itself be undone, which
writes the run's values again.
"""

from __future__ import annotations

import shutil
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from d365tool.oscompat import safe_name
from d365tool.revert.data import RevertData, file_hash
from d365tool.write import logic
from d365tool.write.engine import WritePlan, execute_plan, pack_plan_data
from d365tool.write.executor import CHANGED, WRITTEN_RESULTS, make_batches
from d365tool.write.payloads import Record, Target
from d365tool.write.spec import Action, ErrorsSpec, WriteOptions, WriteSpec

CHANGED_SINCE = "changed since the run"
PLAN_TTL = 3600.0
OPS = {"restore": Action.UPDATE, "delete": Action.DELETE, "recreate": Action.CREATE}
CAPTURE_OP = {"restore": "update", "delete": "delete", "recreate": "create"}
RESULT_OF = {"restore": "updated", "delete": "deleted", "recreate": "created"}
# Write options a revert takes from the original destination.
KEPT_OPTIONS = ("batch_size", "concurrency", "max_concurrency", "bypass")


def outcome(result: str) -> str:
    """A write's result as the revert reports it."""
    if result in WRITTEN_RESULTS:
        return "ok"
    if result == CHANGED:
        return CHANGED_SINCE
    return "failed" if result == "failed" else "not sent"


def _options(step: dict[str, Any]) -> WriteOptions:
    raw = (step.get("options") or {}).get("write") or {}
    kept = {k: raw[k] for k in KEPT_OPTIONS if k in raw}
    try:
        return WriteOptions.model_validate(kept)
    except ValueError:
        return WriteOptions()


async def _dataverse_step(
    n: int,
    step: dict[str, Any],
    *,
    conns: Any,
    folder: Path,
    run_id: int,
    capture: RevertData,
    log: Callable[[str], None],
) -> list[dict[str, Any]]:
    client, store, profile_name, profile = await conns.dataverse_write(step["profile"])
    target = Target(
        logical_name=step["entity"],
        entity_set=step["entity_set"],
        primary_id=step["primary_id"],
    )
    records: list[Record] = []
    rows: list[dict[str, Any]] = []
    for k, a in enumerate(step["actions"], start=1):
        op = OPS[a["op"]]
        records.append(
            Record(
                row=k,
                op=op,
                body=dict(a.get("body") or {}),
                record_id=a["record_id"],
                state=dict(a["state"]) if a.get("state") else None,
                etag=a.get("etag") if op != Action.CREATE else None,
                batch_only=bool(a.get("etag")) and op != Action.CREATE,
                client_id=op == Action.CREATE,
                partition_id=a.get("partition_id"),
                match_key=str(a["record_id"]),
            )
        )
        rows.append({"revert": a["op"], step["primary_id"]: a["record_id"]})
    options = _options(step)
    spec = WriteSpec(
        entity=step["entity"],
        action=Action.UPDATE,
        options=options,
        errors=ErrorsSpec(mode="redirect"),
        job=f"revert {run_id} {step['label']}",
    )
    now = time.time()
    counts: dict[str, int] = {}
    for r in records:
        counts[r.op.value] = counts.get(r.op.value, 0) + 1
    plan = WritePlan(
        id=uuid.uuid4().hex,
        profile=profile_name,
        entity=step["entity"],
        entity_set=step["entity_set"],
        action=Action.UPDATE,
        spec=spec,
        created_at=now,
        expires_at=now + PLAN_TTL,
        rows_read=len(rows),
        counts=counts,
        batches=len(make_batches(records, options.batch_size)),
        invalid_count=0,
        skipped_count=0,
        invalid=[],
        skipped=[],
        samples=[],
        warnings=[],
        fingerprint="",
        uses_xmultiple=False,
    )
    data = {
        "target": target.model_dump(),
        "columns": ["revert", step["primary_id"]],
        "rows": rows,
        "records": [r.model_dump(mode="json") for r in records],
        "invalid": [],
        "skipped": [],
        "new_options": [],
    }
    store.put_plan(
        plan.id,
        profile_name,
        plan.entity,
        plan.action.value,
        plan.created_at,
        plan.expires_at,
        plan.model_dump_json(),
        pack_plan_data(data),
    )
    capture.add_target(
        n,
        label=f"revert of {step['label']}",
        kind="dataverse",
        profile=profile_name,
        url=step.get("url") or "",
        entity=step["entity"],
        entity_set=step["entity_set"],
        primary_id=step["primary_id"],
        options=step.get("options") or {},
        meta=step.get("meta"),
    )
    capture.add_records(
        n,
        0,
        [
            {
                "row": rec.row,
                "op": CAPTURE_OP[a["op"]],
                "record_id": a["record_id"],
                "written": rec.model_dump(mode="json"),
                "before": a.get("now"),
                "found": a["op"] != "recreate",
                "etag_before": a.get("etag"),
            }
            for rec, a in zip(records, step["actions"], strict=True)
        ],
    )
    log(f"{step['label']}: writing {len(records)} record(s) back on {profile_name}")
    opts = step.get("options") or {}
    toggles: list[Any] = []
    if opts.get("plugins") or opts.get("workflows") or opts.get("auditing"):
        seen: set[tuple[str, str]] = set()
        for op in sorted({r.op.value for r in records}):
            got, _ = await logic.find_toggles(
                client,
                step["entity"],
                op,
                plugins=bool(opts.get("plugins")),
                workflows=bool(opts.get("workflows")),
                auditing=bool(opts.get("auditing")),
            )
            for t in got:
                if (t.kind, t.object_id) not in seen:
                    seen.add((t.kind, t.object_id))
                    toggles.append(t)
    log_dir = folder / "writes" / f"{n + 1:02d}-{safe_name(step['label'], strict=True, max_len=60)}"
    if toggles:
        async with logic.switched_off(
            client, store, toggles, owner=f"revert run {run_id}, {step['label']}", run_id=run_id
        ) as sw:
            log(f"{step['label']}: switched off {logic.describe(sw.off)}")
            res = await execute_plan(
                plan.id,
                client=client,
                store=store,
                profile_name=profile_name,
                profile=profile,
                log_dir=log_dir,
            )
    else:
        res = await execute_plan(
            plan.id,
            client=client,
            store=store,
            profile_name=profile_name,
            profile=profile,
            log_dir=log_dir,
        )
    ops = {int(o["row_index"]): o for o in store.write_ops(res.run_id)}
    capture.set_results(
        n,
        0,
        [(row, o["result"], o["record_id"], o["message"], None) for row, o in ops.items()],
    )
    out = []
    for rec, a in zip(records, step["actions"], strict=True):
        o = ops.get(rec.row)
        result = outcome(o["result"]) if o else "not sent"
        out.append(
            {
                "op": a["op"],
                "record_id": a["record_id"],
                "result": result,
                "error": (o or {}).get("message") if result != "ok" else None,
            }
        )
    return out


async def _odata_step(
    n: int,
    step: dict[str, Any],
    *,
    conns: Any,
    capture: RevertData,
    log: Callable[[str], None],
) -> list[dict[str, Any]]:
    import json

    from d365tool.connectors.odata import ODataError, key_predicate
    from d365tool.metadata.odata import ODataEntity

    client = await conns.odata(step["profile"], write=True)
    entity = ODataEntity.model_validate(step["meta"])
    types = entity.types()
    base = await client.entity_path(entity.name)
    capture.add_target(
        n,
        label=f"revert of {step['label']}",
        kind=step["kind"],
        profile=step["profile"],
        url=step.get("url") or "",
        entity=entity.name,
        entity_set=entity.name,
        primary_id=step.get("primary_id"),
        options=step.get("options") or {},
        meta=step.get("meta"),
    )
    log(f"{step['label']}: writing {len(step['actions'])} record(s) back on {step['profile']}")
    out = []
    kept = []
    results = []
    for k, a in enumerate(step["actions"], start=1):
        keys = a.get("keys") or {}
        headers = {"If-Match": a["etag"]} if a.get("etag") else {}
        try:
            if a["op"] == "restore":
                await client.request(
                    "PATCH", base + key_predicate(keys, types), json_body=a["body"], headers=headers
                )
            elif a["op"] == "delete":
                await client.request("DELETE", base + key_predicate(keys, types), headers=headers)
            else:
                await client.request("POST", base, json_body=a["body"])
            result, error = "ok", None
        except ODataError as e:
            result = CHANGED_SINCE if e.status == 412 else "failed"
            error = str(e)
        out.append({"op": a["op"], "record_id": a.get("key"), "result": result, "error": error})
        kept.append(
            {
                "row": k,
                "op": CAPTURE_OP[a["op"]],
                "record_id": json.dumps(keys, default=str),
                "key_path": a.get("key"),
                "written": {"values": {**keys, **(a.get("body") or {})}},
                "before": a.get("now"),
                "found": a["op"] != "recreate",
                "etag_before": a.get("etag"),
            }
        )
        results.append((k, RESULT_OF[a["op"]] if result == "ok" else "failed", None, error, None))
    capture.add_records(n, 0, kept)
    capture.set_results(n, 0, results)
    return out


def _files(
    plan: dict[str, Any], capture: RevertData, base: int, log: Callable[[str], None]
) -> list[dict[str, Any]]:
    out = []
    for k, f in enumerate(plan["files"]):
        path = Path(f["path"])
        now = file_hash(path) or ""
        entry = {"path": str(path), "op": f["op"], "label": f.get("label") or ""}
        if now != f["hash"]:
            out.append({**entry, "result": CHANGED_SINCE, "error": "the file changed"})
            continue
        dest = base + k
        try:
            capture.file_before(dest, f"revert of {entry['label']}", path)
            if f["op"] == "restore":
                tmp = path.with_name(f".{path.name}.revert-{uuid.uuid4().hex[:8]}")
                shutil.copy2(f["backup"], tmp)
                tmp.replace(path)
            else:
                path.unlink()
            capture.file_after(dest, path)
        except OSError as e:
            capture.drop_file(dest, path)
            out.append({**entry, "result": "failed", "error": str(e)})
            continue
        log(f"{'restored' if f['op'] == 'restore' else 'removed'} {path}")
        out.append({**entry, "result": "ok", "error": None})
    return out


async def apply_plan(
    plan: dict[str, Any],
    *,
    conns: Any,
    folder: Path,
    run_id: int,
    log: Callable[[str], None] = lambda m: None,
) -> dict[str, Any]:
    """Write `plan`; returns each step's per-record results and the files' results."""
    capture = RevertData(folder)
    capture.set_info(
        format=1,
        run_id=run_id,
        kind="revert",
        job=plan.get("name") or "",
        reverts=plan["run_id"],
        started_at=time.time(),
    )
    steps: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        for n, step in enumerate(plan["steps"]):
            if not step["actions"]:
                steps.append({"results": []})
                continue
            try:
                if step["kind"] == "dataverse":
                    got = await _dataverse_step(
                        n, step, conns=conns, folder=folder, run_id=run_id, capture=capture,
                        log=log,
                    )  # fmt: skip
                else:
                    got = await _odata_step(n, step, conns=conns, capture=capture, log=log)
            except Exception as e:  # noqa: BLE001 - reported; the steps after don't run
                msg = f"{step['label']}: {type(e).__name__}: {e}"
                errors.append(msg)
                log(f"error: {msg}")
                steps.append(
                    {
                        "results": [
                            {
                                "op": a["op"],
                                "record_id": a.get("record_id"),
                                "result": "not sent",
                                "error": str(e),
                            }  # fmt: skip
                            for a in step["actions"]
                        ]
                    }
                )
                break
            steps.append({"results": got})
        while len(steps) < len(plan["steps"]):
            steps.append(
                {
                    "results": [
                        {
                            "op": a["op"],
                            "record_id": a.get("record_id"),
                            "result": "not sent",
                            "error": "the revert stopped before this table",
                        }  # fmt: skip
                        for a in plan["steps"][len(steps)]["actions"]
                    ]
                }
            )
        if errors:
            files = [
                {
                    "path": f["path"],
                    "op": f["op"],
                    "label": f.get("label") or "",
                    "result": "not done",
                    "error": "the revert stopped before the files",
                }  # fmt: skip
                for f in plan["files"]
            ]
        else:
            files = _files(plan, capture, 1000, log)
    finally:
        capture.close()
    return {"steps": steps, "files": files, "errors": errors}
