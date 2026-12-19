"""The safe process on every job and flow page: Validate, Dry run, Run, Revert.

Each step has a one-line explanation, a state badge (not run / OK / warnings / failed /
running / out of date) and its last result. The page doesn't push a next step; the JSON
still names one (`next`): Validate after an edit, Dry run after a clean validation, Run
after a clean dry run.

`facts_for_job` / `facts_for_flow` gather what the guide needs (the last validation, the
latest runs in the profile's store, whether the environment allows writes); `plan` turns
those facts into the four steps. Nothing here starts a run: the guide's buttons use the
designer's own routes, and Revert only links to the run's revert page.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from d365tool.store import Store

KINDS = ("validate", "dryrun", "run", "revert")
BADGES = {
    "none": "not run",
    "ok": "OK",
    "warn": "warnings",
    "failed": "failed",
    "running": "running",
    "stale": "out of date",
}
RUN_STATE = {
    "ok": "ok",
    "planned": "ok",
    "succeeded": "ok",
    "completed_with_errors": "warn",
    "stopped": "warn",
    "failed": "failed",
    "error": "failed",
    "interrupted": "failed",
    "refused": "failed",
    "running": "running",
    "paused": "running",
    "queued": "running",
}
VALIDATE_KEY = "steps.validate"
# The HX-Trigger event that makes the guide fetch its states again.
CHANGED = "steps-changed"


@dataclass
class Step:
    key: str
    n: int
    title: str
    line: str
    state: str = "none"
    badge: str = "not run"
    status: str = ""
    when: float | None = None
    notes: list[str] = field(default_factory=list)
    run_id: int | None = None
    next: bool = False
    here: bool = False


@dataclass
class Facts:
    """What the guide knows about one job or flow on one profile."""

    kind: str = "job"
    ref: str = ""
    name: str = ""
    profile: str | None = None
    # The last validation: {at, errors, warnings, hash, offline}.
    validation: dict[str, Any] | None = None
    file_hash: str | None = None
    # When the file last changed (a job's dry run older than that is out of date).
    changed_at: float | None = None
    # Latest dry run / real run: the run row with its detail parsed (`detail_of`).
    dry: dict[str, Any] | None = None
    real: dict[str, Any] | None = None
    # The latest real run that wrote records, and its report's `revert` field.
    wrote: dict[str, Any] | None = None
    revert: dict[str, Any] | None = None
    # A task of this page still running: "dryrun" or "run".
    running: str | None = None
    writes: bool = False
    local_only: bool = False
    # Why a real run is refused here (environment mismatches).
    blocked: list[str] = field(default_factory=list)
    # A dry run that can be applied as reviewed ({"run": id}) or why not ({"why": text}).
    apply: dict[str, Any] | None = None
    # The folder's last Check environments: {status, errors, warnings, summary, ref}.
    envcheck: dict[str, Any] | None = None
    folder: str | None = None


@dataclass
class Guide:
    kind: str
    ref: str
    profile: str | None
    steps: list[Step]
    next: str | None
    facts: Facts
    poll: bool = False

    def step(self, key: str) -> Step:
        return next(s for s in self.steps if s.key == key)

    def as_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ref": self.ref,
            "profile": self.profile,
            "next": self.next,
            "steps": [
                {
                    "key": s.key,
                    "n": s.n,
                    "title": s.title,
                    "line": s.line,
                    "state": s.state,
                    "badge": s.badge,
                    "status": s.status,
                    "when": s.when,
                    "notes": s.notes,
                    "run_id": s.run_id,
                    "next": s.next,
                    "here": s.here,
                }
                for s in self.steps
            ],
            "apply": self.facts.apply,
            "revert": self.facts.revert,
        }


def detail_of(run: dict[str, Any]) -> dict[str, Any]:
    try:
        d = json.loads(run.get("detail") or "{}")
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


def latest_runs(
    store: Store, kind: str, name: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """(latest dry run, latest real run, latest real run that wrote records) of a job or
    flow; each is the run row with `detail` parsed into `info`."""
    dry = real = wrote = None
    for r in store.runs_of(kind, name, 200):
        info = detail_of(r)
        row = {**r, "info": info}
        if info.get("dry_run"):
            dry = dry or row
        else:
            real = real or row
            if wrote is None and not info.get("local_only") and _wrote(store, r):
                wrote = row
        if dry and real and wrote:
            break
    return dry, real, wrote


def _wrote(store: Store, run: dict[str, Any]) -> bool:
    """The run wrote records: its own count, or for a flow run (which counts nothing itself)
    the job runs its tasks made."""
    if int(run.get("rows_written") or 0) > 0:
        return True
    if run.get("kind") != "flow":
        return False
    from d365tool.revert.status import job_folders

    for rid, _ in job_folders(store, run):
        other = store.get_run(rid) if rid is not None else None
        if other and int(other.get("rows_written") or 0) > 0:
            return True
    return False


def report_of(run: dict[str, Any] | None) -> dict[str, Any] | None:
    folder = (run or {}).get("info", {}).get("log_dir")
    if not folder:
        return None
    try:
        data = json.loads((Path(folder) / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _ago(ts: float | None, now: float) -> str:
    if not ts:
        return ""
    s = max(0, now - ts)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _counts(totals: dict[str, Any] | None) -> str:
    parts = [f"{k} {int(v):,}" for k, v in (totals or {}).items() if v]
    return ", ".join(parts) if parts else "nothing to write"


def _validate(f: Facts, now: float) -> Step:
    env = f"{f.profile}'s" if f.profile else "the environment's"
    what = "flow" if f.kind == "flow" else "job"
    if f.kind == "flow":
        line = "Checks the flow, its job files and connections; never writes."
    else:
        line = f"Checks the job against {env} metadata; never writes."
    s = Step("validate", 1, "Validate", line)
    v = f.validation
    if v:
        s.when = v.get("at")
        errors, warnings = int(v.get("errors") or 0), int(v.get("warnings") or 0)
        if errors:
            s.state = "failed"
            s.status = f"{errors} error{'' if errors == 1 else 's'}"
        elif warnings:
            s.state = "warn"
            s.status = f"{warnings} warning{'' if warnings == 1 else 's'}"
        else:
            s.state, s.status = "ok", "OK"
        if errors and warnings:
            s.status += f", {warnings} warning{'' if warnings == 1 else 's'}"
        s.status += f" · {_ago(s.when, now)}"
        if v.get("offline"):
            s.notes.append("Checked without the environment's metadata.")
        if v.get("hash") and f.file_hash and v["hash"] != f.file_hash:
            s.state = "stale"
            s.status = f"The {what} changed since (last: {s.status})"
    else:
        s.status = "Not validated yet."
    s.badge = BADGES[s.state]
    if f.envcheck:
        ec = f.envcheck
        st = "OK" if not ec.get("errors") and not ec.get("warnings") else ec.get("summary") or ""
        s.notes.append(f"Check environments of the folder: {st}.")
    return s


def _dryrun(f: Facts, now: float) -> Step:
    s = Step(
        "dryrun",
        2,
        "Dry run",
        "Reads and simulates; nothing is written anywhere.",
    )
    d = f.dry
    if f.running == "dryrun":
        s.state, s.status = "running", "Running now…"
    elif d:
        info = d["info"]
        s.run_id = int(d["id"])
        s.when = d.get("finished_at") or d.get("started_at")
        s.state = RUN_STATE.get(str(d.get("status")), "warn")
        what = str(d.get("status") or "").replace("_", " ")
        s.status = f"Run {s.run_id}: {what} · {_ago(s.when, now)}"
        if f.kind == "job" and s.state in ("ok", "warn"):
            s.status += " · " + _counts(info.get("totals"))
        if info.get("dry_reason") == "read_only":
            s.notes.append("Ran dry because the environment is read-only.")
        if _dry_stale(f):
            s.state = "stale"
            s.status = f"The {f.kind} changed since ({s.status})"
    else:
        s.status = "No dry run yet."
    s.badge = BADGES[s.state]
    return s


def _dry_stale(f: Facts) -> bool:
    d = f.dry
    if not d:
        return False
    info = d["info"]
    if f.kind == "flow" and info.get("file_hash") and f.file_hash:
        return info["file_hash"] != f.file_hash
    return bool(f.changed_at and f.changed_at > float(d.get("started_at") or 0) + 1)


def _run(f: Facts, now: float) -> Step:
    s = Step("run", 3, "Run", "Writes to the environment; asks for confirmation first.")
    if f.local_only:
        s.line = "Writes local files only; nothing reaches the environment."
    r = f.real
    if f.running == "run":
        s.state, s.status = "running", "Running now…"
    elif r:
        s.run_id = int(r["id"])
        s.when = r.get("finished_at") or r.get("started_at")
        s.state = RUN_STATE.get(str(r.get("status")), "warn")
        what = str(r.get("status") or "").replace("_", " ")
        s.status = f"Last real run {s.run_id}: {what} · {_ago(s.when, now)}"
        if r.get("rows_written") or r.get("rows_failed"):
            s.status += f" · written {int(r.get('rows_written') or 0):,}"
            if r.get("rows_failed"):
                s.status += f", failed {int(r['rows_failed']):,}"
    else:
        s.status = "No real run yet."
    s.badge = BADGES[s.state]
    env = f.profile or "the environment"
    if f.blocked:
        s.notes.append(f"Refused on {env}: {f.blocked[0]}.")
        if s.state == "none":
            s.badge = "refused"
    elif not f.writes and not f.local_only:
        s.notes.append(
            f"{env} is read-only: Run does a dry run instead. Switch writes on for {env} "
            "to run for real."
        )
        if s.state == "none":
            s.badge = "read-only"
    if f.apply and f.apply.get("run"):
        s.notes.append(
            f"Prefer the reviewed plan: it writes exactly what dry run {f.apply['run']} "
            "planned, each record only if unchanged since."
        )
    return s


def _revert(f: Facts) -> Step:
    s = Step(
        "revert",
        4,
        "Revert",
        "Undoes a real run's changes; asks first.",
    )
    w, rv = f.wrote, f.revert
    if w is None:
        s.badge, s.status = "nothing to revert", "Nothing to revert: no real run wrote records."
        return s
    s.run_id = int(w["id"])
    s.when = w.get("finished_at") or w.get("started_at")
    if not rv:
        s.badge = "nothing to revert"
        s.status = f"Nothing to revert for run {s.run_id}: it kept no record to undo it with."
    elif rv.get("reverted_by"):
        s.state, s.badge = "ok", "reverted"
        s.status = f"Run {s.run_id} was reverted by run {rv['reverted_by']}."
    elif rv.get("available"):
        s.badge = "available"
        s.status = f"Run {s.run_id} can be reverted."
    else:
        s.badge = "not available"
        why = str(rv.get("reason") or "not available").rstrip(".")
        s.status = f"Run {s.run_id} can't be reverted: {why}."
    return s


def suggest(f: Facts, steps: dict[str, Step]) -> str | None:
    """The step to take next: Validate after an edit (or a failed validation), Dry run after
    a clean one, Run after a clean dry run that is newer than the last real run."""
    if f.running:
        return None
    v, d = steps["validate"], steps["dryrun"]
    fresh_dry = d.state in ("ok", "warn")
    if v.state == "failed":
        return "validate"
    if not fresh_dry:
        return "validate" if v.state in ("none", "stale") else "dryrun"
    can_run = not f.blocked and (f.writes or f.local_only)
    real_after = f.real is not None and f.dry is not None and int(f.real["id"]) > int(f.dry["id"])
    if can_run and not real_after and d.state == "ok":
        return "run"
    return None


def plan(f: Facts, here: str | None = None, now: float | None = None) -> Guide:
    now = now if now is not None else time.time()
    steps = {
        "validate": _validate(f, now),
        "dryrun": _dryrun(f, now),
        "run": _run(f, now),
        "revert": _revert(f),
    }
    nxt = suggest(f, steps)
    if nxt:
        steps[nxt].next = True
    if here in steps:
        steps[here].here = True
    return Guide(
        kind=f.kind,
        ref=f.ref,
        profile=f.profile,
        steps=[steps[k] for k in KINDS],
        next=nxt,
        facts=f,
        poll=bool(f.running),
    )


def store_facts(f: Facts, store: Store, *, max_age_hours: float | None = None) -> None:
    """Fill in the runs: the latest dry and real runs, the one to revert and whether the
    latest dry run can be applied as reviewed."""
    from d365tool.jobs import reviewed

    f.dry, f.real, f.wrote = latest_runs(store, f.kind, f.name)
    rep = report_of(f.wrote)
    if rep is not None and isinstance(rep.get("revert"), dict):
        f.revert = rep["revert"]
    elif f.wrote is not None:
        # a report without the field (a flow run): ask the revert data itself
        from d365tool.revert.status import run_status

        try:
            f.revert = run_status(store, {k: v for k, v in f.wrote.items() if k != "info"})
        except Exception:
            f.revert = None
    if f.dry is None or f.local_only or _dry_stale(f):
        return
    if f.kind == "job":
        row = {k: v for k, v in f.dry.items() if k != "info"}
        why = reviewed.can_apply(store, row, max_age_hours or reviewed.DEFAULT_MAX_AGE_HOURS)
        if why is None and not f.writes:
            why = f"{f.profile} doesn't allow writes (read-only)"
        f.apply = {"run": int(f.dry["id"])} if why is None else {"why": why}
    elif f.dry.get("status") in ("ok", "planned", "succeeded") and f.writes:
        if f.dry["info"].get("dry_reason") != "read_only":
            f.apply = {"run": int(f.dry["id"])}


def fill_from_store(
    f: Facts,
    memory: dict[tuple[str, str], dict[str, Any]],
    *,
    max_age_hours: float | None = None,
) -> None:
    """The last validation and the runs, from the profile's store (memory only when the
    profile isn't configured)."""
    from d365tool.config import ConfigError, load_profiles
    from d365tool.store import open_store

    try:
        known = bool(f.profile) and f.profile in load_profiles()
    except ConfigError:
        known = False
    if not known:
        f.validation = recalled_validation(memory, f.kind, f.ref, None)
        return
    assert f.profile is not None
    with open_store(f.profile) as store:
        f.validation = recalled_validation(memory, f.kind, f.ref, store)
        store_facts(f, store, max_age_hours=max_age_hours)


def remember_validation(
    memory: dict[tuple[str, str], dict[str, Any]],
    kind: str,
    ref: str,
    profile: str | None,
    *,
    errors: int,
    warnings: int,
    file_hash: str | None,
    offline: bool,
) -> dict[str, Any]:
    """Keep a validation's result for the guide: in memory, and in the profile's store so
    it outlives the app."""
    v = {
        "at": time.time(),
        "errors": errors,
        "warnings": warnings,
        "hash": file_hash,
        "offline": offline,
        "profile": profile,
    }
    memory[(kind, ref)] = v
    if profile:
        from d365tool.store import open_store

        try:
            with open_store(profile) as store:
                store.kv_set(f"{VALIDATE_KEY}.{kind}:{ref}", json.dumps(v))
        except Exception:  # noqa: BLE001 - the guide only; the validation stands
            pass
    return v


def recalled_validation(
    memory: dict[tuple[str, str], dict[str, Any]], kind: str, ref: str, store: Store | None
) -> dict[str, Any] | None:
    v = memory.get((kind, ref))
    if v is not None or store is None:
        return v
    raw = store.kv_get(f"{VALIDATE_KEY}.{kind}:{ref}")
    try:
        got = json.loads(raw) if raw else None
    except ValueError:
        return None
    return got if isinstance(got, dict) else None
