"""Whether a run can be reverted, and the marks run history shows ("reverted by run N",
"reverts run M")."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from d365tool.revert.data import REVERT_FILE, RevertData

# Outcomes of a written record a revert can undo.
UNDOABLE = frozenset({"created", "updated", "upserted", "deleted"})
REVERTIBLE_KINDS = ("job", "flow", "revert")
UNFINISHED = frozenset({"running", "paused", "pausing", "stopping", "queued"})


def _json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        out = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def detail_of(run: dict[str, Any]) -> dict[str, Any]:
    return _json(run.get("detail"))


def folder_counts(folder: Path | str) -> dict[str, int] | None:
    """(records written, files written, sent) a run folder kept, None without revert data."""
    rd = RevertData.open(folder)
    if rd is None:
        return None
    try:
        marks = ",".join("?" for _ in UNDOABLE)
        got = {
            state: int(n)
            for state, n in rd.db.execute(
                "SELECT t.state, COUNT(*) FROM records r JOIN targets t ON t.dest = r.dest"
                f" WHERE r.result IN ({marks}) GROUP BY t.state",
                tuple(UNDOABLE),
            )
        }
        return {
            "records": got.get("ok", 0),
            "incomplete": sum(n for k, n in got.items() if k != "ok"),
            "files": len(rd.files()),
            "sent": len(rd.sent()),
        }
    finally:
        rd.close()


def _verdict(counts: dict[str, int] | None) -> tuple[bool, str | None]:
    if counts is None:
        return False, (
            "this run kept no revert data (it wrote nothing, or ran before revert was available)"
        )
    if counts["records"] or counts["files"]:
        return True, None
    if counts.get("incomplete"):
        return False, "the values its records had before the run couldn't be kept"
    if counts["sent"]:
        return False, "everything this run did went outside (sent) and can't be recalled"
    return False, "this run wrote nothing that can be reverted"


def status_of_folder(folder: Path | str, *, dry_run: bool, status: str) -> dict[str, Any]:
    """A finished job run's `revert` field, from its folder."""
    if dry_run:
        return {"available": False, "reason": "a dry run writes nothing", "reverted_by": None}
    if status in UNFINISHED:
        return {"available": False, "reason": "the run hasn't finished", "reverted_by": None}
    ok, why = _verdict(folder_counts(folder))
    return {"available": ok, "reason": why, "reverted_by": None}


def job_folders(store: Any, run: dict[str, Any]) -> list[tuple[int | None, Path]]:
    """(job run id, run folder) of the job runs a run made, in the order they ran: the run
    itself for a job or revert run; a flow's job tasks for a flow run."""
    detail = detail_of(run)
    folder = detail.get("log_dir")
    if run["kind"] != "flow":
        return [(int(run["id"]), Path(folder))] if folder else []
    if not folder:
        return []
    try:
        rep = json.loads((Path(folder) / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out: list[tuple[int | None, Path]] = []
    seen: set[str] = set()
    for e in rep.get("job_logs") or []:
        p = e.get("log_dir")
        if p and p not in seen:
            seen.add(p)
            out.append((e.get("run_id"), Path(p)))
    if not out:
        # Older flow reports: the job runs each task made, in task order.
        for t in (rep.get("tasks") or {}).values():
            for rid in t.get("job_runs") or []:
                other = store.get_run(int(rid)) if store is not None else None
                p = detail_of(other).get("log_dir") if other else None
                if p and p not in seen:
                    seen.add(p)
                    out.append((int(rid), Path(p)))
    # The flow's own tasks that sent something (mail, HTTP, file actions) are listed too.
    if has_revert_data(folder):
        out.append((None, Path(folder)))
    return out


def run_status(store: Any, run: dict[str, Any]) -> dict[str, Any]:
    """{available, reason, reverted_by} of a run in history (what the run page and the
    guide show)."""
    detail = detail_of(run)
    by = detail.get("reverted_by")
    out: dict[str, Any] = {"available": False, "reason": None, "reverted_by": by}
    if run["kind"] not in REVERTIBLE_KINDS:
        out["reason"] = "only job and flow runs can be reverted"
        return out
    if detail.get("dry_run"):
        out["reason"] = (
            "a dry run of a revert changes nothing" if run["kind"] == "revert" else
            "a dry run writes nothing"
        )  # fmt: skip
        return out
    if by is not None:
        out["reason"] = f"already reverted by run {by}"
        return out
    if run.get("status") in UNFINISHED:
        out["reason"] = "the run hasn't finished"
        return out
    folders = job_folders(store, run)
    if not folders:
        ok, why = _verdict(None)
        out["reason"] = why
        return out
    total: dict[str, int] | None = None
    for job_id, f in folders:
        if job_id is not None and job_id != run["id"] and store is not None:
            other = store.get_run(int(job_id))
            other_by = detail_of(other).get("reverted_by") if other else None
            if other_by is not None:
                out["reason"] = f"its job run {job_id} was already reverted by run {other_by}"
                return out
        got = folder_counts(f)
        if got is not None:
            total = {k: (total or {}).get(k, 0) + v for k, v in got.items()}
    ok, why = _verdict(total)
    out["available"], out["reason"] = ok, why
    return out


def mark(run: dict[str, Any]) -> dict[str, Any] | None:
    """Run history's revert mark of a run: {"reverted_by": N} or {"reverts": M}."""
    detail = detail_of(run)
    if detail.get("reverted_by") is not None:
        return {"reverted_by": detail["reverted_by"]}
    if run.get("kind") == "revert" and detail.get("reverts") is not None:
        return {"reverts": detail["reverts"], "dry_run": bool(detail.get("dry_run"))}
    return None


def has_revert_data(folder: Path | str) -> bool:
    return (Path(folder) / REVERT_FILE).is_file()
