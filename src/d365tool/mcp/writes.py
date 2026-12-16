"""Two-step writes for MCP clients: `plan_write` (a dry run with counts, samples and a plan
id that expires) and `execute_plan` (runs it; or, with "require approval in the app", waits
until someone approves it on the Integrations > MCP page). `plan_status` reports progress.

MCP plans are recorded in the MCP store (`mcp_plans`), so execute_plan only runs plans made
through MCP. Status: planned -> (pending_approval -> approved | rejected) -> running ->
executed | failed; planned / pending / approved plans past their expiry become expired.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from sqlglot import exp

from d365tool.client import DataverseClient
from d365tool.config import Profile, ProfileKind, data_dir, load_profiles
from d365tool.mcp import access
from d365tool.mcp.server import ServerContext, audited, friendly_error, require_select
from d365tool.query_runner import parse_sql, run_query
from d365tool.store import open_mcp_store, open_store
from d365tool.write import Action, MatchSpec, WriteOptions, WriteSpec
from d365tool.write import execute_plan as engine_execute
from d365tool.write import plan_write as engine_plan
from d365tool.write.logs import iso

WRITE_ACTIONS = ("create", "update", "upsert", "delete")
OPEN = ("planned", "pending_approval", "approved")
SAMPLES = 5
ISSUES = 10


class PlanError(ValueError):
    pass


def register(server: MCPServer, ctx: ServerContext) -> None:
    @server.tool()
    async def plan_write(
        entity: str,
        action: str,
        rows: list[dict[str, Any]] | None = None,
        source: str | None = None,
        match: dict[str, Any] | None = None,
        columns: dict[str, str] | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Plan a write (dry run; nothing changes): create, update, upsert or delete records.

        Give the input as `rows` (a list of column -> value objects) or as `source`, a T-SQL
        SELECT run on the same environment. `match` says how rows find existing records:
        {"primary_key": "contactid"}, {"alternate_key": ["accountnumber"]} or
        {"fields": ["emailaddress1"]}. `columns` maps input columns to attributes (default:
        same names). Returns counts, samples and a `plan_id` for execute_plan; the plan
        expires after a few minutes and is capped in rows. A delete from `source` needs a
        WHERE clause."""

        async def go() -> dict[str, Any]:
            return await make_plan(ctx, entity, action, rows, source, match, columns or {}, profile)

        args = {
            "entity": entity,
            "action": action,
            "rows": rows,
            "source": source,
            "match": match,
            "columns": columns,
            "profile": profile,
        }
        return await audited(ctx, "plan_write", profile, args, go)

    @server.tool()
    async def execute_plan(plan_id: str) -> dict[str, Any]:
        """Run a plan made by plan_write. Only on environments that allow writes. When the app
        requires approval, returns status "waiting_for_approval"; poll plan_status."""

        async def go() -> dict[str, Any]:
            return await execute(ctx, plan_id)

        return await audited(ctx, "execute_plan", None, {"plan_id": plan_id}, go)

    @server.tool()
    async def plan_status(plan_id: str) -> dict[str, Any]:
        """Status of a plan: planned, pending_approval, approved, rejected, running,
        executed, failed or expired; with the run's counts once it ran."""

        async def go() -> dict[str, Any]:
            entry = _entry(plan_id)
            ctx.resolve(entry["profile"])
            return public(_refresh(entry))

        return await audited(ctx, "plan_status", None, {"plan_id": plan_id}, go)


async def make_plan(
    ctx: ServerContext,
    entity: str,
    action: str,
    rows: list[dict[str, Any]] | None,
    source: str | None,
    match: dict[str, Any] | None,
    columns: dict[str, str],
    profile: str | None,
) -> dict[str, Any]:
    act = (action or "").strip().lower()
    if act not in WRITE_ACTIONS:
        raise PlanError(f"action must be one of {', '.join(WRITE_ACTIONS)}")
    if (rows is None) == (source is None):
        raise PlanError("Give either `rows` or `source` (a SELECT), not both.")
    name, prof = ctx.resolve(profile)
    if prof.kind != ProfileKind.DATAVERSE:
        raise PlanError("MCP writes go to Dataverse environments only.")
    s = access.settings()
    cap = s.plan_row_cap
    if source is not None:
        require_select(source)
        if act == "delete" and not _has_where(source):
            raise PlanError(
                "A delete needs a WHERE clause in `source`; deleting a whole table is blocked."
            )
        res = await run_query(
            name, prof, source, max_rows=cap + 1, client_factory=ctx.client_factory
        )
        if res.truncated or len(res.rows) > cap:
            raise PlanError(f"`source` returns more than {cap} rows, the cap per plan.")
        cols = list(res.header)
        data = [dict(zip(cols, r, strict=False)) for r in res.rows]
    else:
        assert rows is not None
        if not rows:
            raise PlanError("`rows` is empty; nothing to plan.")
        if len(rows) > cap:
            raise PlanError(f"{len(rows)} rows is more than {cap}, the cap per plan.")
        if not all(isinstance(r, dict) for r in rows):
            raise PlanError("`rows` must be a list of objects (column -> value).")
        cols = list(dict.fromkeys(k for r in rows for k in r))
        data = [{c: r.get(c) for c in cols} for r in rows]
    spec = WriteSpec(
        entity=entity,
        action=Action(act),
        match=MatchSpec.model_validate(match or {}),
        columns=columns,
        options=WriteOptions(max_records=cap),
        job="mcp",
    )
    ttl = s.plan_ttl_minutes * 60.0
    with open_store(name) as store:
        async with ctx.client_factory(prof) as client:
            plan = await engine_plan(
                data,
                spec,
                store=store,
                profile_name=name,
                client=client,
                columns=cols,
                ttl_seconds=ttl,
                id_seed=f"mcp-{uuid.uuid4()}",
            )
    summary = {
        "rows_read": plan.rows_read,
        "counts": plan.counts,
        "total": plan.total,
        "invalid_count": plan.invalid_count,
        "skipped_count": plan.skipped_count,
        "unchanged_count": plan.unchanged_count,
        "invalid": [i.model_dump() for i in plan.invalid[:ISSUES]],
        "skipped": [i.model_dump() for i in plan.skipped[:ISSUES]],
        "samples": plan.samples[:SAMPLES],
        "warnings": plan.warnings,
        "match": match or {},
        "columns": columns,
        "input": "source" if source is not None else "rows",
        "source": source,
    }
    with open_mcp_store() as ms:
        ms.put_mcp_plan(
            {
                "plan_id": plan.id,
                "profile": name,
                "entity": plan.entity,
                "action": plan.action.value,
                "total": plan.total,
                "summary_json": json.dumps(summary, default=str),
                "client": access.current_client.get(),
                "created_at": plan.created_at,
                "expires_at": plan.expires_at,
                "status": "planned",
            }
        )
    out = {
        "plan_id": plan.id,
        "profile": name,
        "entity": plan.entity,
        "action": plan.action.value,
        "expires_at": iso(plan.expires_at),
        "row_cap": cap,
        **{k: v for k, v in summary.items() if k not in ("match", "columns", "source")},
        "requires_approval": s.require_approval,
        "next": "Call execute_plan with this plan_id to write"
        + (" (someone must approve it in the app first)." if s.require_approval else "."),
    }
    return out


def _has_where(sql: str) -> bool:
    tree = parse_sql(sql)
    selects = [tree] if isinstance(tree, exp.Select) else list(tree.find_all(exp.Select))
    return bool(selects) and all(s.args.get("where") is not None for s in selects)


def _entry(plan_id: str) -> dict[str, Any]:
    with open_mcp_store() as ms:
        entry = ms.get_mcp_plan(str(plan_id))
    if entry is None:
        raise PlanError(f"No plan '{plan_id}' made through MCP. Call plan_write first.")
    return entry


def _refresh(entry: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Mark an open plan past its expiry as expired."""
    now = time.time() if now is None else now
    if entry["status"] in OPEN and now >= entry["expires_at"]:
        with open_mcp_store() as ms:
            ms.update_mcp_plan(entry["plan_id"], expect=OPEN, status="expired")
            entry = ms.get_mcp_plan(entry["plan_id"]) or entry
    return entry


def public(entry: dict[str, Any]) -> dict[str, Any]:
    summary = json.loads(entry.get("summary_json") or "{}")
    out: dict[str, Any] = {
        "plan_id": entry["plan_id"],
        "status": entry["status"],
        "profile": entry["profile"],
        "entity": entry["entity"],
        "action": entry["action"],
        "total": entry["total"],
        "counts": summary.get("counts"),
        "expires_at": iso(entry["expires_at"]),
    }
    if entry.get("decided_at"):
        out["decided_at"] = iso(entry["decided_at"])
    if entry.get("run_id"):
        out["run_id"] = entry["run_id"]
    if entry.get("result_json"):
        out["result"] = json.loads(entry["result_json"])
    if entry.get("error"):
        out["error"] = entry["error"]
    if entry["status"] == "pending_approval":
        out["message"] = "Waiting for approval in the app (Integrations > MCP)."
    return out


async def execute(ctx: ServerContext, plan_id: str) -> dict[str, Any]:
    entry = _refresh(_entry(plan_id))
    name, prof = ctx.resolve(entry["profile"])
    status = entry["status"]
    if status == "expired":
        raise PlanError(f"Plan {plan_id} expired at {iso(entry['expires_at'])}; plan again.")
    if status == "rejected":
        raise PlanError(f"Plan {plan_id} was rejected in the app; nothing was written.")
    if status in ("executed", "failed", "running"):
        return public(entry)
    if status == "pending_approval":
        return {**public(entry), "status": "waiting_for_approval"}
    if status == "planned" and access.settings().require_approval:
        with open_mcp_store() as ms:
            ms.update_mcp_plan(
                plan_id,
                expect=("planned",),
                status="pending_approval",
                requested_at=time.time(),
            )
        return {**public(_entry(plan_id)), "status": "waiting_for_approval"}
    return await run_plan(entry, name, prof, ctx.client_factory, ctx.run_root())


async def run_plan(
    entry: dict[str, Any],
    name: str,
    prof: Profile,
    client_factory: Callable[[Profile], DataverseClient],
    log_root: Path | None = None,
) -> dict[str, Any]:
    """Execute a planned or approved MCP plan once (the write engine re-checks writes)."""
    plan_id = entry["plan_id"]
    with open_mcp_store() as ms:
        if not ms.update_mcp_plan(plan_id, expect=("planned", "approved"), status="running"):
            current = ms.get_mcp_plan(plan_id) or entry
            return public(current)
    try:
        with open_store(name) as store:
            async with client_factory(prof) as client:
                res = await engine_execute(
                    plan_id,
                    client=client,
                    store=store,
                    profile_name=name,
                    profile=prof,
                    log_root=log_root or data_dir() / "mcp-runs",
                )
    except Exception as e:
        with open_mcp_store() as ms:
            ms.update_mcp_plan(plan_id, status="failed", error=friendly_error(e))
        raise
    result = {
        "status": res.status,
        "counts": res.counts,
        "written": res.written,
        "failed": res.failed,
        "log_dir": res.log_dir,
    }
    with open_mcp_store() as ms:
        ms.update_mcp_plan(
            plan_id,
            status="executed" if res.status != "failed" else "failed",
            run_id=res.run_id,
            result_json=json.dumps(result),
        )
        return public(ms.get_mcp_plan(plan_id) or entry)


def pending_plans() -> list[dict[str, Any]]:
    """Plans waiting for approval (expired ones are marked and left out)."""
    with open_mcp_store() as ms:
        rows = ms.list_mcp_plans(("pending_approval",))
    out = []
    for r in rows:
        r = _refresh(r)
        if r["status"] == "pending_approval":
            r["summary"] = json.loads(r.get("summary_json") or "{}")
            out.append(r)
    return out


def recent_plans(limit: int = 10) -> list[dict[str, Any]]:
    with open_mcp_store() as ms:
        rows = ms.list_mcp_plans((), limit)
    return [_refresh(r) for r in rows]


async def approve(
    plan_id: str,
    client_factory: Callable[[Profile], DataverseClient],
    decided_by: str | None,
    log_root: Path | None = None,
) -> dict[str, Any]:
    """Approve a pending plan in the app and run it (switches are checked again first)."""
    entry = _refresh(_entry(plan_id))
    if entry["status"] != "pending_approval":
        raise PlanError(f"Plan {plan_id} is {entry['status'].replace('_', ' ')}, not pending.")
    profiles = load_profiles()
    name = entry["profile"]
    if name not in profiles:
        raise PlanError(f"Environment '{name}' no longer exists.")
    prof = profiles[name]
    access.check_env("execute_plan", name, prof)
    with open_mcp_store() as ms:
        if not ms.update_mcp_plan(
            plan_id,
            expect=("pending_approval",),
            status="approved",
            decided_at=time.time(),
            decided_by=decided_by,
        ):
            raise PlanError(f"Plan {plan_id} changed meanwhile; reload the page.")
        entry = ms.get_mcp_plan(plan_id) or entry
    return await run_plan(entry, name, prof, client_factory, log_root)


def reject(plan_id: str, decided_by: str | None) -> None:
    with open_mcp_store() as ms:
        if not ms.update_mcp_plan(
            plan_id,
            expect=("pending_approval",),
            status="rejected",
            decided_at=time.time(),
            decided_by=decided_by,
        ):
            raise PlanError(f"Plan {plan_id} is no longer pending.")
