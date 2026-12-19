"""MCP tools for jobs (read-only): `validate_job` and `run_status`. No job execution yet."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from d365tool.jobs.io import load_job
from d365tool.jobs.validate import PLACEHOLDER_PROFILE, validate_job
from d365tool.mcp.server import EXTRA_REGISTRARS, ServerContext, audited
from d365tool.metadata.cache import MetadataCache
from d365tool.metadata.models import EntityMeta, UnknownEntityError
from d365tool.oscompat import user_path
from d365tool.store import open_store

MAX_RUNS = 50
TOP_ERRORS = 5


def register(server: MCPServer, ctx: ServerContext) -> None:
    @server.tool()
    async def validate_job(
        path: str, profile: str | None = None, offline: bool = False
    ) -> dict[str, Any]:
        """Check a YAML job file: SQL and mappings offline, then entities, attributes, keys,
        option values and lookups against the profile's metadata. Reads only."""

        async def go() -> dict[str, Any]:
            p = user_path(path)
            job = load_job(p)
            base = p.resolve().parent
            if offline:
                findings = await _validate(job, base, None, None)
                name = None
            else:
                wanted = profile
                if wanted is None and job.profile and job.profile.strip() != PLACEHOLDER_PROFILE:
                    wanted = job.profile
                name, prof = ctx.resolve(wanted)
                with open_store(name) as store:
                    async with ctx.client_factory(prof) as client:
                        cache = MetadataCache(client, store)
                        findings = await _validate(job, base, cache, name)
            return {
                "job": job.job,
                "profile": name,
                "valid": not any(f.level == "error" for f in findings),
                "findings": [f.model_dump() for f in findings],
            }

        return await audited(
            ctx,
            "validate_job",
            profile,
            {"path": path, "profile": profile, "offline": offline},
            go,
        )

    @server.tool()
    async def run_status(
        run_id: int | None = None,
        profile: str | None = None,
        limit: int = 10,
        detail: bool = False,
    ) -> dict[str, Any]:
        """Job runs: the latest ones, or one run's summary: status, counts, reconciliation,
        per-destination results and the top errors. `detail=true` adds the sources, steps
        and every warning and error."""

        async def go() -> dict[str, Any]:
            name, _ = ctx.resolve(profile)
            with open_store(name) as store:
                if run_id is None:
                    runs = store.list_runs_of_kind("job", max(1, min(limit, MAX_RUNS)))
                    return {"profile": name, "runs": [_run_row(r) for r in runs]}
                r = store.get_run(run_id)
                if r is None:
                    raise ValueError(f"No run {run_id} in profile '{name}'.")
                out = _run_row(r)
                report = Path(out.get("log_dir") or "") / "report.json"
                if r["kind"] == "job" and report.is_file():
                    data = json.loads(report.read_text(encoding="utf-8"))
                    out.update(summarize_report(data, detail))
                return {"profile": name, **out}

        return await audited(
            ctx,
            "run_status",
            profile,
            {"run_id": run_id, "profile": profile, "limit": limit, "detail": detail},
            go,
        )


DESTINATION_KEYS = (
    "label",
    "target",
    "action",
    "status",
    "rows_selected",
    "counts",
    "invalid",
    "failed",
    "written",
    "null_keys",
    "placeholders_made",
    "reconciled",
)


def top_messages(messages: list[str], n: int = TOP_ERRORS) -> list[dict[str, Any]]:
    """The most frequent messages (first line each) with how often they occurred."""
    counts: dict[str, int] = {}
    for m in messages:
        first = str(m).strip().splitlines()[0][:300] if str(m).strip() else ""
        if first:
            counts[first] = counts.get(first, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])[:n]
    return [{"message": m, "count": c} for m, c in ranked]


def _guard_summary(d: dict[str, Any], detail: bool) -> dict[str, Any]:
    """A destination's guard results (`jobs.guards`), when it has guards."""
    if not d.get("guards"):
        return {}
    out = {
        "held_by_guard": d.get("held_by_guard", 0),
        "guard_clamped": d.get("guard_clamped", 0),
        "guard_stop": bool(d.get("guard_stop")),
        "guard_failures": sum(int(g.get("failed") or 0) for g in d["guards"]),
    }
    if detail:
        out["guards"] = d["guards"]
    return out


def _write_check_summary(d: dict[str, Any]) -> dict[str, Any]:
    """Numbers with more decimals than their column keeps, and the read-back after a real
    run (`jobs.writecheck_run`), when the destination has them."""
    out: dict[str, Any] = {}
    if d.get("precision"):
        out["precision_stop"] = bool(d.get("precision_stop"))
        out["precision"] = d["precision"]
    rb = d.get("read_back")
    if isinstance(rb, dict):
        out["read_back"] = {k: rb.get(k) for k in ("verified", "differ", "not_found", "error")}
    return out


def summarize_report(data: dict[str, Any], detail: bool) -> dict[str, Any]:
    """A run report (report.json) as a summary: per-destination counts, reconciliation and
    the top errors. `detail` adds sources, steps and every warning and error."""
    dests = data.get("destinations") or []
    errors = list(data.get("errors") or [])
    warnings = list(data.get("warnings") or [])
    for d in dests:
        errors += d.get("errors") or []
        warnings += d.get("warnings") or []
    flags = [d.get("reconciled") for d in dests if d.get("reconciled") is not None]
    out: dict[str, Any] = {
        "reconciled": all(flags) if flags else None,
        "destinations": [
            {
                **{k: d.get(k) for k in DESTINATION_KEYS},
                "warning_count": len(d.get("warnings") or []),
                "error_count": len(d.get("errors") or []),
                **({"warnings": d.get("warnings"), "errors": d.get("errors")} if detail else {}),
                **_guard_summary(d, detail),
                **_write_check_summary(d),
            }
            for d in dests
        ],
        "error_count": len(errors),
        "warning_count": len(warnings),
        "top_errors": top_messages(errors),
    }
    if detail:
        out["sources"] = data.get("sources")
        out["steps"] = data.get("steps")
        out["errors"] = data.get("errors")
        out["warnings"] = data.get("warnings")
        out["reconciliation"] = {
            d.get("label"): d.get("reconciliation") for d in dests if d.get("reconciliation")
        }
    else:
        out["detail"] = "Pass detail=true for sources, steps and every warning and error."
    return out


async def _validate(job: Any, base: Path, cache: MetadataCache | None, name: str | None) -> Any:
    if cache is None:
        return await validate_job(job, base_dir=base)

    async def entity_of(n: str) -> EntityMeta | None:
        try:
            return await cache.get(n)
        except UnknownEntityError:
            return None

    return await validate_job(job, base_dir=base, entity_of=entity_of)


def _run_row(r: dict[str, Any]) -> dict[str, Any]:
    detail: Any = r.get("detail")
    try:
        detail = json.loads(detail) if detail else None
    except ValueError:
        pass
    out = {
        "run_id": r["id"],
        "kind": r["kind"],
        "job": r["target"],
        "status": r["status"],
        "started_at": r["started_at"],
        "finished_at": r["finished_at"],
        "rows_read": r["rows_read"],
        "rows_written": r["rows_written"],
        "rows_failed": r["rows_failed"],
    }
    if isinstance(detail, dict):
        out["dry_run"] = detail.get("dry_run")
        out["log_dir"] = detail.get("log_dir")
        out["totals"] = detail.get("totals")
    return out


def install() -> None:
    if register not in EXTRA_REGISTRARS:
        EXTRA_REGISTRARS.append(register)
