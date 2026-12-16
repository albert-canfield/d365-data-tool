"""More MCP tools: FetchXML <-> SQL, jobs, flows and runs, run events, the staging-data
viewer, job dry runs, and run control (pause / resume / stop)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from d365tool.config import ProfileKind
from d365tool.jobs.control import StoreRunControl, mark_interrupted, read_events
from d365tool.jobs.mcp_tools import _run_row, top_messages
from d365tool.jobs.validate import PLACEHOLDER_PROFILE
from d365tool.mcp.server import ServerContext, _with_cache, audited, require_select
from d365tool.metadata.cache import MetadataCache
from d365tool.query_runner import fetchxml_sql, load_metadata, table_names
from d365tool.sql import SqlTranslationError, translate
from d365tool.store import open_store

MAX_LIST = 200
MAX_EVENTS = 500
MAX_VIEW_ROWS = 500
MAX_REPORT_CHARS = 20_000


def register(server: MCPServer, ctx: ServerContext) -> None:
    @server.tool()
    async def fetchxml_to_sql(fetchxml: str, profile: str | None = None) -> dict[str, Any]:
        """Translate a FetchXML query to the equivalent T-SQL SELECT (reads metadata only)."""

        async def go() -> dict[str, Any]:
            name, prof = ctx.resolve(profile)
            sql, page_size = await fetchxml_sql(
                name, prof, fetchxml, client_factory=ctx.client_factory
            )
            return {"profile": name, "sql": sql, "page_size": page_size}

        return await audited(
            ctx, "fetchxml_to_sql", profile, {"fetchxml": fetchxml, "profile": profile}, go
        )

    @server.tool()
    async def sql_to_fetchxml(sql: str, profile: str | None = None) -> dict[str, Any]:
        """Translate a T-SQL SELECT to FetchXML (and OData when possible) without running it.

        When part of the query can't run on the server, `local_step` says what runs locally
        after the FetchXML scans."""

        async def go() -> dict[str, Any]:
            require_select(sql)
            name, prof = ctx.resolve(profile)
            if prof.kind != ProfileKind.DATAVERSE:
                raise SqlTranslationError("FetchXML applies to Dataverse environments only.")

            async def inner(cache: MetadataCache) -> dict[str, Any]:
                await load_metadata(cache, table_names(sql))
                q = translate(sql, cache.provider(), allow_local=True)
                out: dict[str, Any] = {"profile": name, "backend": q.backend}
                if q.local_remainder is not None:
                    lr = q.local_remainder
                    out["fetchxml"] = [s.query.pretty_fetchxml() for s in lr.scans]
                    out["local_step"] = {"sql": lr.tsql, "reason": lr.reason}
                else:
                    out["fetchxml"] = q.pretty_fetchxml()
                    if q.odata:
                        out["odata"] = q.odata
                if q.warnings:
                    out["warnings"] = list(q.warnings)
                return out

            return await _with_cache(ctx, name, inner)

        return await audited(ctx, "sql_to_fetchxml", profile, {"sql": sql, "profile": profile}, go)

    @server.tool()
    async def list_jobs(filter: str | None = None) -> dict[str, Any]:
        """Jobs in the jobs folder: file (`ref`), name, description, environment, enabled."""
        return await audited(
            ctx, "list_jobs", None, {"filter": filter}, lambda: _list(ctx, "jobs", filter)
        )

    @server.tool()
    async def list_flows(filter: str | None = None) -> dict[str, Any]:
        """Control flows in the jobs folder: file (`ref`), name, description, environment."""
        return await audited(
            ctx, "list_flows", None, {"filter": filter}, lambda: _list(ctx, "flows", filter)
        )

    @server.tool()
    async def list_runs(
        profile: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Recent runs of an environment, newest first. `kind`: job, flow, load, ...;
        `status`: running, ok, failed, stopped, ..."""

        async def go() -> dict[str, Any]:
            name, _ = ctx.resolve(profile)
            n = max(1, min(limit, MAX_LIST))
            with open_store(name) as store:
                mark_interrupted(store)
                runs = store.list_runs_of_kind(kind, n * 5) if kind else store.list_runs(n * 5)
            if status:
                runs = [r for r in runs if r["status"] == status]
            return {"profile": name, "runs": [_run_row(r) for r in runs[:n]]}

        args = {"profile": profile, "kind": kind, "status": status, "limit": limit}
        return await audited(ctx, "list_runs", profile, args, go)

    @server.tool()
    async def run_events(
        run_id: int, since: int = 0, profile: str | None = None, limit: int = 200
    ) -> dict[str, Any]:
        """Events of a run newer than event id `since` (poll with the returned `last_id`)."""

        async def go() -> dict[str, Any]:
            name, _ = ctx.resolve(profile)
            with open_store(name) as store:
                if store.get_run(run_id) is None:
                    raise ValueError(f"No run {run_id} in environment '{name}'.")
                evs = read_events(store, run_id, max(0, since), max(1, min(limit, MAX_EVENTS)))
                ctl = store.control_get(run_id)
            events = [
                {
                    "id": eid,
                    "kind": ev.kind,
                    "ts": ev.ts,
                    "node": ev.node,
                    "rows": ev.rows,
                    "total": ev.total,
                    "message": ev.message,
                    "data": ev.data or None,
                }
                for eid, ev in evs
            ]
            return {
                "profile": name,
                "run_id": run_id,
                "state": ctl["state"] if ctl else None,
                "events": events,
                "last_id": events[-1]["id"] if events else since,
            }

        args = {"run_id": run_id, "since": since, "profile": profile, "limit": limit}
        return await audited(ctx, "run_events", profile, args, go)

    @server.tool()
    async def data_viewer_rows(
        run_id: int,
        table: str | None = None,
        offset: int = 0,
        limit: int = 100,
        profile: str | None = None,
        columns: list[str] | None = None,
        max_rows: int | None = None,
    ) -> dict[str, Any]:
        """Rows of one table in a job run's staging data (read-only). Without `table`, lists
        the tables. At most 500 rows per call; page with `offset`. `columns` limits the
        columns returned; `max_rows` is the row limit (it overrides `limit`)."""

        async def go() -> dict[str, Any]:
            name, _ = ctx.resolve(profile)
            with open_store(name) as store:
                if store.get_run(run_id) is None:
                    raise ValueError(f"No run {run_id} in environment '{name}'.")
                path = _run_database(store, run_id)
            if path is None:
                raise ValueError(f"Run {run_id} has no staging data (not a job run, or removed).")
            cap = limit if max_rows is None else max_rows
            out = _read_rows(path, table, max(0, offset), max(1, min(cap, MAX_VIEW_ROWS)), columns)
            return {"profile": name, "run_id": run_id, **out}

        args = {
            "run_id": run_id,
            "table": table,
            "offset": offset,
            "limit": limit,
            "profile": profile,
            "columns": columns,
            "max_rows": max_rows,
        }
        return await audited(ctx, "data_viewer_rows", profile, args, go)

    @server.tool()
    async def dry_run_job(
        job: str,
        profile: str | None = None,
        vars: dict[str, Any] | None = None,
        detail: bool = False,
    ) -> dict[str, Any]:
        """Dry-run a job from the jobs folder (`job` is its file, as list_jobs shows it):
        reads the sources, plans every destination and writes nothing. Returns a summary:
        counts per destination, reconciliation and the top errors. `detail=true` adds the
        sources, every warning and error and the full report."""

        async def go() -> dict[str, Any]:
            return await _dry_run(ctx, job, profile, vars or {}, detail)

        args = {"job": job, "profile": profile, "vars": vars, "detail": detail}
        return await audited(ctx, "dry_run_job", profile, args, go)

    for cmd in ("pause", "resume", "stop"):
        _register_command(server, ctx, cmd)


def _register_command(server: MCPServer, ctx: ServerContext, cmd: str) -> None:
    tool = f"{cmd}_run"

    async def command(run_id: int, profile: str | None = None) -> dict[str, Any]:
        async def go() -> dict[str, Any]:
            name, _ = ctx.resolve(profile)
            with open_store(name) as store:
                mark_interrupted(store)
                if store.get_run(run_id) is None:
                    raise ValueError(f"No run {run_id} in environment '{name}'.")
                try:
                    ctl = StoreRunControl.attach(store, run_id)
                except KeyError as e:
                    raise ValueError(f"Run {run_id} can't be controlled: {e.args[0]}") from None
                before = ctl.state.value
                ctl.command(cmd)  # type: ignore[arg-type]
                after = ctl.state.value
            return {
                "profile": name,
                "run_id": run_id,
                "command": cmd,
                "state_before": before,
                "state": after,
                "changed": before != after,
            }

        return await audited(ctx, tool, profile, {"run_id": run_id, "profile": profile}, go)

    docs = {
        "pause": "Pause a running job or flow run at its next step boundary.",
        "resume": "Resume a paused run.",
        "stop": "Stop a run at its next step boundary (it can be resumed later).",
    }
    command.__name__ = tool
    command.__doc__ = docs[cmd]
    server.tool(name=tool)(command)


async def _list(ctx: ServerContext, what: str, filter: str | None) -> dict[str, Any]:
    from d365tool.ui.workspace import Workspace

    ws = Workspace(ctx.jobs_root())
    entries = ws.jobs() if what == "jobs" else ws.flows()
    f = (filter or "").lower()
    items = [
        {
            "ref": e.ref,
            "name": e.name,
            "description": e.description,
            "profile": e.profile,
            "enabled": e.enabled,
            **({"error": e.error} if e.error else {}),
        }
        for e in entries
        if not ws.is_draft(e.ref)
        and (not f or any(f in (x or "").lower() for x in (e.ref, e.name, e.description)))
    ]
    return {"folder": str(ws.root), "total": len(items), what: items[:MAX_LIST]}


def _run_database(store: Any, run_id: int) -> Path | None:
    from d365tool.ui.debugger import run_database

    return run_database(store, run_id)


def pick_columns(available: list[str], wanted: list[str] | None, where: str) -> list[str]:
    """`wanted` matched to `available` ignoring case, in the order asked (all when empty)."""
    if not wanted:
        return list(available)
    low = {c.lower(): c for c in available}
    missing = [w for w in wanted if str(w).lower() not in low]
    if missing:
        raise ValueError(
            f"No column {', '.join(map(str, missing))} in {where}. Columns: {available}"
        )
    return list(dict.fromkeys(low[str(w).lower()] for w in wanted))


def _qi(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _read_rows(
    path: Path,
    table: str | None,
    offset: int,
    limit: int,
    columns: list[str] | None = None,
) -> dict[str, Any]:
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
    try:
        con.execute("PRAGMA query_only = 1")
        tables = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
                " AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        if not table:
            return {"tables": tables}
        found = {t.lower(): t for t in tables}.get(table.lower())
        if found is None:
            raise ValueError(f"No table '{table}' in the run's staging data. Tables: {tables}")
        all_cols = [c[1] for c in con.execute(f"PRAGMA table_info({_qi(found)})")]
        cols = pick_columns(all_cols, columns, f"table '{found}'")
        total = int(con.execute(f"SELECT count(*) FROM {_qi(found)}").fetchone()[0])
        cur = con.execute(
            f"SELECT {', '.join(_qi(c) for c in cols)} FROM {_qi(found)} LIMIT ? OFFSET ?",
            (limit, offset),
        )
        rows = [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
        for r in rows:
            for k, v in r.items():
                if isinstance(v, bytes):
                    r[k] = f"<{len(v)} bytes>"
        return {
            "table": found,
            "columns": cols,
            "total": total,
            "offset": offset,
            "rows": rows,
            "more": offset + len(rows) < total,
        }
    finally:
        con.close()


async def _dry_run(
    ctx: ServerContext, ref: str, profile: str | None, vars: dict[str, Any], detail: bool = False
) -> dict[str, Any]:
    from d365tool.jobs.io import load_job
    from d365tool.jobs.runner import JobRefused, RunOptions, preflight, run_job
    from d365tool.ui.workspace import Workspace

    ws = Workspace(ctx.jobs_root())
    path = ws.resolve(ref)
    if not path.is_file():
        raise ValueError(f"No job file '{ref}' in the jobs folder.")
    job = load_job(path)
    wanted = profile
    if wanted is None and job.profile and job.profile.strip() != PLACEHOLDER_PROFILE:
        wanted = job.profile
    name, prof = ctx.resolve(wanted)
    opts = RunOptions(dry_run=True, vars=vars, base_dir=path.parent, log_root=ctx.run_root())
    try:
        preflight(job, name, prof, opts)
    except JobRefused as e:
        raise ValueError(f"Refused: {e}") from None
    with open_store(name) as store:
        async with ctx.client_factory(prof) as client:
            rep = await run_job(
                job, profile_name=name, profile=prof, store=store, client=client, options=opts
            )
    errors = list(rep.errors) + [e for d in rep.destinations for e in d.errors]
    warnings = list(rep.warnings) + [w for d in rep.destinations for w in d.warnings]
    out: dict[str, Any] = {
        "profile": name,
        "job": rep.job,
        "run_id": rep.run_id,
        "status": rep.status,
        "reconciled": rep.reconciled,
        "destinations": [_destination_summary(d, detail) for d in rep.destinations],
        "error_count": len(errors),
        "warning_count": len(warnings),
        "top_errors": top_messages(errors),
    }
    if rep.checks:
        out["checks"] = {
            "failed": [c.check for c in rep.checks if not c.passed],
            "total": len(rep.checks),
        }
    if not detail:
        out["detail"] = (
            "Pass detail=true for the sources, every warning and error, and the full report."
        )
        return out
    try:
        md = (Path(rep.log_dir) / "dryrun.md").read_text(encoding="utf-8")
    except OSError:
        md = None
    if md and len(md) > MAX_REPORT_CHARS:
        md = md[:MAX_REPORT_CHARS] + "\n\n(report shortened)"
    out["sources"] = json.loads(json.dumps(rep.sources, default=str))
    out["warnings"] = rep.warnings
    out["errors"] = rep.errors
    out["report"] = md
    return out


def _destination_summary(d: Any, detail: bool) -> dict[str, Any]:
    out = {
        "label": d.label,
        "type": d.type,
        "target": d.target,
        "action": d.action,
        "status": d.status,
        "rows_in": d.rows_in,
        "rows_selected": d.rows_selected,
        "counts": d.counts,
        "invalid": d.invalid,
        "skipped": d.skipped,
        "reconciled": d.reconciled,
        "warning_count": len(d.warnings),
        "error_count": len(d.errors),
    }
    if detail:
        out["warnings"] = d.warnings
        out["errors"] = d.errors
    return out
