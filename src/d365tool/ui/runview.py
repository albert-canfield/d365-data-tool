"""Runs page helpers: live state and controls (pause / resume / stop) of runs under run
control, resuming stopped, failed or interrupted runs from their checkpoints in a
background thread, and a run's events, checks and per-destination accounting."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from d365tool.config import ConfigError, Profile
from d365tool.jobs import journal
from d365tool.jobs.control import ACTIVE, StoreRunControl, mark_interrupted, read_events
from d365tool.jobs.runstats import RunStats, present
from d365tool.oscompat import is_dataless, request_download
from d365tool.store import Store, open_store
from d365tool.ui.cloud import off_loop
from d365tool.write.changes import CHANGES_DIR

if TYPE_CHECKING:
    from d365tool.ui.app import UI
    from d365tool.ui.designer import Designer

LIVE_STATES = frozenset(s.value for s in ACTIVE)
log = logging.getLogger("d365tool.ui")
CONTROLLED_KINDS = ("job", "flow", "orchestration")
FINISHED = frozenset({"ok", "planned", "completed_with_errors"})
RESUMABLE_STATUS = frozenset({"failed", "stopped", "interrupted"})
EVENTS_PAGE = 100
STATS_RUNS = 32
STATS_PAGE = 5000
STALE_HEARTBEAT_S = 20.0
COMMANDS = ("pause", "resume", "stop", "step")
BADGE = {
    "ok": "ok",
    "planned": "ok",
    "succeeded": "ok",
    "failed": "bad",
    "interrupted": "bad",
    "completed_with_errors": "bad",
    "pausing": "warn",
    "paused": "warn",
    "stopping": "warn",
    "stopped": "warn",
}
EVENT_BADGE = {
    "node_failed": "bad",
    "check_failed": "bad",
    "check_passed": "ok",
    "node_finished": "ok",
    "run_finished": "ok",
    "paused": "warn",
    "breakpoint_hit": "warn",
    "stopping": "warn",
    "stopped": "warn",
    "warning": "warn",
}


def _json(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        out = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


@dataclass
class ResumeTask:
    run_id: int
    kind: str
    profile: str
    force: bool
    status: str = "running"  # running / done / refused / error
    message: str = ""
    started: float = 0.0
    thread: threading.Thread | None = None

    @property
    def done(self) -> bool:
        return self.status != "running"

    def wait(self, timeout: float) -> None:
        if self.thread is not None:
            self.thread.join(timeout)


class Resumes:
    """Resumes started from the UI, one thread each, keyed by (profile, run id)."""

    def __init__(self) -> None:
        self._tasks: dict[tuple[str, int], ResumeTask] = {}
        self._lock = threading.Lock()

    def get(self, profile: str, run_id: int) -> ResumeTask | None:
        return self._tasks.get((profile, run_id))

    def for_profile(self, profile: str) -> list[ResumeTask]:
        return [t for (p, _), t in self._tasks.items() if p == profile]

    def start(
        self, profile: str, run_id: int, kind: str, force: bool, work: Callable[[], str]
    ) -> ResumeTask:
        """Run `work` (returns a short outcome) in a thread; a resume already running for
        the run is returned instead of starting another."""
        with self._lock:
            cur = self._tasks.get((profile, run_id))
            if cur is not None and not cur.done:
                return cur
            task = ResumeTask(run_id, kind, profile, force, started=time.time())
            self._tasks[(profile, run_id)] = task

        def target() -> None:
            try:
                task.message = work() or ""
                task.status = "done"
            except Refused as e:
                task.message = str(e)
                task.status = "refused"
            except BaseException as e:  # noqa: BLE001 - shown on the page
                log.warning("resume of run %s failed", run_id, exc_info=e)
                task.message = f"{type(e).__name__}: {e}"
                task.status = "error"

        task.thread = threading.Thread(target=target, name=f"resume-{run_id}", daemon=True)
        task.thread.start()
        return task


class Refused(Exception):
    """A resume that must not run (the reason is shown on the page)."""


# views


def controls_for(store: Store, ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    cur = store.conn.execute(
        f"SELECT run_id, kind, state, detail, heartbeat FROM run_control WHERE run_id IN ({marks})",
        ids,
    )
    return {
        int(r[0]): {"kind": r[1], "state": r[2], "detail": r[3], "heartbeat": r[4]} for r in cur
    }


OK_STATES = ("ok", "planned", "succeeded")
MARK_TITLES = {
    "dry": "Dry run: nothing was written",
    "readonly": "The environment is read-only, so this ran as a dry run: nothing was written",
    "local": "Local files only: nothing was written to Dynamics",
}


def run_mark(run: dict[str, Any]) -> str | None:
    """'dry', 'readonly' (a dry run because the environment is read-only) or 'local' for a
    run that wrote nothing to Dynamics, else None."""
    d = run.get("detail")
    detail = _json(d) if isinstance(d, str) or d is None else d
    if detail.get("dry_run"):
        return "readonly" if detail.get("dry_reason") == "read_only" else "dry"
    if detail.get("local_only"):
        return "local"
    return None


def run_view(
    run: dict[str, Any], ctl: dict[str, Any] | None, resume: ResumeTask | None = None
) -> dict[str, Any]:
    """A run row with its live state, the commands it takes and whether it can resume."""
    state = ctl["state"] if ctl else None
    live = state in LIVE_STATES
    shown = state if live or state in ("stopped", "interrupted") else run["status"]
    if shown == "succeeded":
        shown = run["status"]
    detail = {**_json(ctl["detail"] if ctl else None), **_json(run.get("detail"))}
    dry = bool(detail.get("dry_run"))
    local = bool(detail.get("local_only"))
    resuming = resume is not None and not resume.done
    resumable = (
        run["kind"] in CONTROLLED_KINDS
        and not live
        and not dry
        and not resuming
        and run["status"] not in FINISHED
        and (run["status"] in RESUMABLE_STATUS or state in ("stopped", "interrupted", "failed"))
    )
    mark = "dry" if dry else "local" if local else None
    if dry and detail.get("dry_reason") == "read_only":
        mark = "readonly"
    quiet_ok = mark is not None and (shown or "") in OK_STATES
    return {
        **run,
        "state": shown or "",
        "badge": "dry" if quiet_ok else BADGE.get(shown or "", ""),
        "badge_title": MARK_TITLES[mark] if mark else "",
        "mark": mark,
        "live": live,
        "controlled": ctl is not None,
        "can_pause": state == "running",
        "can_resume": state in ("paused", "pausing"),
        "can_stop": live and state != "stopping",
        "can_step": state == "paused",
        "resumable": resumable,
        "force_ok": resumable and run["kind"] in ("job", "orchestration"),
        "resuming": resuming,
        "resume": resume,
        "dry_run": dry,
        "dry_reason": detail.get("dry_reason"),
        "local_only": local,
        # A run that wrote a dry run's reviewed plan, and the run whose failed rows it wrote.
        "applied_from": detail.get("applied_from"),
        "retry_of": detail.get("retry_of"),
        # "reverted by run N" / "reverts run M" (`revert.status.mark`).
        "reverted_by": detail.get("reverted_by"),
        "reverts": detail.get("reverts") if run["kind"] == "revert" else None,
    }


# Running stats of runs in the store, fed only the events added since the last poll.
_stats: OrderedDict[tuple[str, int], tuple[int, RunStats]] = OrderedDict()
_stats_lock = threading.Lock()


def store_stats(store: Store, run_id: int, ctl: dict[str, Any] | None) -> dict[str, Any] | None:
    """The Running stats panel of a run from its stored events and run control (None for
    a run with neither)."""
    key = (str(store.path), run_id)
    with _stats_lock:
        cursor, stats = _stats.pop(key, None) or (0, RunStats())
        while True:
            items = read_events(store, run_id, cursor, STATS_PAGE)
            if items:
                cursor = items[-1][0]
                stats.feed_all([e for _, e in items])
            if len(items) < STATS_PAGE:
                break
        _stats[key] = (cursor, stats)
        while len(_stats) > STATS_RUNS:
            _stats.popitem(last=False)
    if not stats.events and ctl is None:
        return None
    state = ctl["state"] if ctl else None
    snap = present(stats.snapshot(state=state if state else None))
    beat = ctl.get("heartbeat") if ctl else None
    age = time.time() - beat if beat and snap["live"] else None
    snap["stale"] = round(age) if age is not None and age > STALE_HEARTBEAT_S else None
    return snap


def stats_context(
    store: Store, run: dict[str, Any], ctl: dict[str, Any] | None, view: dict[str, Any]
) -> dict[str, Any]:
    """The panel and how often it polls: every second while live, every few seconds while
    the run can still be resumed (so a resume shows up), not at all once it is done."""
    stats = store_stats(store, int(run["id"]), ctl)
    live = bool(stats and stats["live"]) or view["live"] or view["resuming"]
    every = "1s" if live else "3s" if view["resumable"] else None
    return {"stats": stats, "stats_every": every}


def list_context(store: Store, profile: str, resumes: Resumes, limit: int = 200) -> dict[str, Any]:
    rows = store.list_runs(limit)
    ctls = controls_for(store, [int(r["id"]) for r in rows])
    views = [run_view(r, ctls.get(int(r["id"])), resumes.get(profile, int(r["id"]))) for r in rows]
    stats = {
        "runs": len(rows),
        "ok": sum(1 for r in rows if r["status"] == "ok"),
        "bad": sum(
            1 for r in rows if r["status"] in ("failed", "interrupted", "completed_with_errors")
        ),
        "written": sum(r["rows_written"] or 0 for r in rows),
        "failed": sum(r["rows_failed"] or 0 for r in rows),
        "active": sum(1 for v in views if v["live"]),
    }
    notices = sorted(
        (t for t in resumes.for_profile(profile) if time.time() - t.started < 600),
        key=lambda t: -t.started,
    )[:3]
    return {
        "runs": views,
        "stats": stats,
        "any_live": any(v["live"] or v["resuming"] for v in views),
        "notices": notices,
    }


def events_page(store: Store, run_id: int, page: int, size: int = EVENTS_PAGE) -> dict[str, Any]:
    """Page `page` of a run's events counted from the newest (1 = latest), oldest first."""
    total = store.conn.execute(
        "SELECT COUNT(*) FROM run_events WHERE run_id=?", (run_id,)
    ).fetchone()[0]
    pages = max(1, -(-total // size))
    page = min(max(1, page), pages)
    offset = max(0, total - page * size)
    count = min(size, total - (page - 1) * size)
    cur = store.conn.execute(
        "SELECT id, ts, kind, node, rows, total, message, data FROM run_events WHERE run_id=?"
        " ORDER BY id LIMIT ? OFFSET ?",
        (run_id, max(0, count), offset),
    )
    items = []
    for r in cur.fetchall():
        data = _json(r[7])
        items.append(
            {
                "id": r[0],
                "ts": r[1],
                "kind": r[2],
                "badge": EVENT_BADGE.get(r[2], ""),
                "node": r[3] or "",
                "rows": r[4],
                "total": r[5],
                "message": r[6] or "",
                "data": data,
            }
        )
    return {"events": items, "ev_total": total, "ev_page": page, "ev_pages": pages}


def _report(log_dir: str | None) -> dict[str, Any] | None:
    if not log_dir:
        return None
    p = Path(log_dir) / "report.json"
    if is_dataless(p):
        request_download(p)
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def review_file(store: Store, run_id: int) -> Path | None:
    """A job or flow run's review workbook (`jobs.review`), in its run folder."""
    from d365tool.jobs.review import REVIEW_FILE

    run = store.get_run(run_id)
    if run is None or run["kind"] not in ("job", "flow"):
        return None
    folder = run_folder(store, run)
    path = folder / REVIEW_FILE if folder is not None else None
    return path if path is not None and path.is_file() else None


def review_context(folder: str | Path | None) -> dict[str, Any] | None:
    """The review workbook's preview of a run folder (`jobs.review.preview_view`)."""
    from d365tool.jobs.review import load_preview, preview_view

    data = load_preview(folder)
    if data is None:
        return None
    revert = (_report(str(folder)) or {}).get("revert")
    return preview_view(data, revert=revert if isinstance(revert, dict) else None)


def change_file(
    store: Store, run_id: int, index: int, rejected: bool, changed: bool = False
) -> Path | None:
    """A job run's change file (or rejected-rows file) of destination `index`, as its report
    names it: the copy in the run folder (`changes/`), which later runs leave alone, else
    the file itself. `changed`: the rows the change check refused (in the run folder)."""
    run = store.get_run(run_id)
    if run is None or run["kind"] != "job":
        return None
    ctl = store.control_get(run_id)
    detail = {**_json(ctl["detail"] if ctl else None), **_json(run.get("detail"))}
    log_dir = detail.get("log_dir")
    report = _report(log_dir)
    if changed:
        d = next(
            (x for x in (report or {}).get("destinations") or [] if x.get("index") == index), None
        )
        name = (d or {}).get("changed_file")
        path = Path(name) if name else None
        if path is None or not log_dir or path.parent != Path(log_dir) / CHANGES_DIR:
            return None
        return path if path.is_file() else None
    if not report or not report.get("change_files"):
        return None
    d = next((x for x in report.get("destinations") or [] if x.get("index") == index), None)
    name = (d or {}).get("rejected_file" if rejected else "change_file")
    if not name or Path(name).suffix.lower() != ".csv":
        return None
    kept = Path(log_dir) / CHANGES_DIR / Path(name).name
    for path in (kept, Path(name)):
        if path.is_file():
            return path
    return None


def output_file(store: Store, run_id: int, index: int) -> Path | None:
    """The local file a job run's file destination `index` wrote (or, in a dry run, its
    preview), as its report names it."""
    run = store.get_run(run_id)
    if run is None or run["kind"] != "job":
        return None
    ctl = store.control_get(run_id)
    detail = {**_json(ctl["detail"] if ctl else None), **_json(run.get("detail"))}
    report = _report(detail.get("log_dir"))
    d = next((x for x in (report or {}).get("destinations") or [] if x.get("index") == index), None)
    name = (d or {}).get("output_file")
    if not name:
        return None
    path = Path(name)
    return path if path.is_file() else None


def report_files(
    report: dict[str, Any], url: str | None, task: str | None = None
) -> list[dict[str, Any]]:
    """Every file a job run left, as its report names them: the review workbook, the change
    files (rejected rows, rows changed since review) and what its file destinations wrote (a
    dry run's: the '(dry run)' copy, else the preview in the run folder). `url`: the run's
    page (`/runs/<id>`) the download links hang off, None for no links. Each file: `task`,
    `kind`, `badge`, `label`, `rows`, `path` (to show in the folder) and `url` (add
    `profile=`)."""
    dry = bool(report.get("dry_run"))
    out: list[dict[str, Any]] = []

    def add(kind: str, badge: str, label: str, link: str, path: str, rows: Any = None) -> None:
        out.append(
            {"task": task, "kind": kind, "badge": badge, "label": label, "rows": rows,
             "path": path, "url": f"{url}/{link}" if url else None}
        )  # fmt: skip

    review = report.get("review_copy") or report.get("review_file")
    if review:
        add("review workbook", "dry" if dry else "", "Review workbook", "review", review)
    for d in _dests(report):
        i, label = d.get("index"), d.get("label") or d.get("target") or ""
        if d.get("change_file"):
            kind, badge = ("proposed changes", "dry") if dry else ("changes sent", "ok")
            add(kind, badge, label, f"changes/{i}", d["change_file"], d.get("change_rows"))
        if d.get("rejected_file"):
            add("rejected", "bad", label, f"changes/{i}?kind=rejected", d["rejected_file"],
                d.get("rejected_rows"))  # fmt: skip
        if d.get("changed_file"):
            add("changed since review", "bad", label, f"changes/{i}?kind=changed",
                d["changed_file"], d.get("changed_since_review"))  # fmt: skip
        if d.get("output_file"):
            preview = bool(d.get("output_preview"))
            rows = sum((d.get("counts") or {}).values()) if preview else d.get("written")
            add("dry-run file" if preview else "file", "dry" if preview else "", label,
                f"output/{i}", d.get("dry_run_copy") or d["output_file"], rows)  # fmt: skip
    return out


def flow_files(store: Store, report: Any) -> list[dict[str, Any]]:
    """Every file a flow run left: its review workbook, then each job task's files
    (`report_files`) in the order they ran. `report`: the flow report (a `FlowReport` or its
    JSON). A job run is read from the folder the flow recorded; its files get download links
    only when `store` has that run (a task may run on another profile's store)."""
    get = report.get if isinstance(report, dict) else lambda k: getattr(report, k, None)
    out: list[dict[str, Any]] = []
    run_id = get("run_id")
    if get("review_file"):
        out.append(
            {"task": None, "kind": "review workbook", "badge": "dry" if get("dry_run") else "",
             "label": "Review workbook (every job task)", "rows": None,
             "path": get("review_file"),
             "url": f"/runs/{run_id}/review" if isinstance(run_id, int) else None}
        )  # fmt: skip
    logs = list(get("job_logs") or [])
    if not logs:
        # Flow runs from before `job_logs`: the job runs of each task, in this store.
        for path, t in (get("tasks") or {}).items():
            runs = t.get("job_runs") if isinstance(t, dict) else getattr(t, "job_runs", None)
            for rid in runs or []:
                run = store.get_run(int(rid))
                folder = run_folder(store, run) if run and run["kind"] == "job" else None
                if folder is not None:
                    logs.append({"task": path, "run_id": int(rid), "log_dir": str(folder)})
    for j in logs:
        rep = _report(j.get("log_dir"))
        if rep is None:
            continue
        rid, url = j.get("run_id"), None
        run = store.get_run(int(rid)) if isinstance(rid, int) else None
        if run and run["kind"] == "job" and run_folder(store, run) == Path(j["log_dir"]):
            url = f"/runs/{rid}"
        out += report_files(rep, url, j.get("task"))
    return out


ACCOUNT_COLS = ("input", "filtered", "written", "unchanged", "skipped", "rejected", "not_sent")


def job_accounting(report: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for d in report.get("destinations") or []:
        rec = d.get("reconciliation") or {}
        out.append(
            {
                "label": d.get("label") or d.get("target") or f"#{d.get('index')}",
                "target": d.get("target") or "",
                "status": d.get("status") or "",
                "badge": BADGE.get(d.get("status") or "", ""),
                "input": rec.get("input", d.get("rows_in", 0)),
                "filtered": rec.get(
                    "filtered", (d.get("rows_in") or 0) - (d.get("rows_selected") or 0)
                ),
                "written": rec.get("written", d.get("written", 0)),
                "unchanged": rec.get("unchanged", d.get("unchanged", 0)),
                "skipped": rec.get("skipped", d.get("skipped", 0)),
                "rejected": rec.get("rejected", d.get("failed", 0)),
                "not_sent": rec.get("not_sent", 0),
                "held_by_guard": rec.get("held_by_guard", d.get("held_by_guard", 0)),
                "reconciled": d.get("reconciled"),
                "verify": d.get("verify"),
                "read_back": d.get("read_back"),
            }
        )
    return out


def _dests(report: dict[str, Any] | None) -> list[dict[str, Any]]:
    return list((report or {}).get("destinations") or [])


def stored_differently(report: dict[str, Any] | None) -> int:
    """Records a real run read back after writing that hold a value other than the one
    sent (`DestinationReport.read_back`)."""
    return sum(int((d.get("read_back") or {}).get("differ") or 0) for d in _dests(report))


def row_usage(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Per source, how many of its rows reached an output (`JobReport.row_usage`), flagged
    sources first; sources no destination reads are left out."""
    out = [
        {"source": name, **e}
        for name, e in (report.get("row_usage") or {}).items()
        if e.get("note") != "no destination reads it"
    ]
    return sorted(out, key=lambda e: not e.get("flagged"))


def reconciled_flag(report: dict[str, Any] | None, detail: dict[str, Any]) -> bool | None:
    if report is not None:
        flags = [d.get("reconciled") for d in report.get("destinations") or []]
        flags = [f for f in flags if f is not None]
        if flags:
            return all(flags)
    flag = detail.get("reconciled")
    return flag if isinstance(flag, bool) else None


def checks_from_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for e in events:
        if e["kind"] in ("check_passed", "check_failed"):
            d = e["data"]
            out.append(
                {
                    "node": e["node"],
                    "table": d.get("table"),
                    "check": d.get("check") or e["node"],
                    "type": d.get("type") or "",
                    "severity": d.get("severity") or "",
                    "passed": e["kind"] == "check_passed",
                    "failing": d.get("failing") or 0,
                    "message": e["message"],
                }
            )
    return out


def detail_context(
    store: Store, run: dict[str, Any], profile: str, resumes: Resumes, ev_page: int
) -> dict[str, Any]:
    run_id = int(run["id"])
    ctl = store.control_get(run_id)
    view = run_view(run, ctl, resumes.get(profile, run_id))
    detail = {**_json(ctl["detail"] if ctl else None), **_json(run.get("detail"))}
    report = _report(detail.get("log_dir")) if run["kind"] in ("job", "flow") else None
    ctx: dict[str, Any] = {"rv": view, "rdetail": detail, "report": report}
    ctx["offer"] = apply_offer(store, run, profile, detail, view)
    ctx.update(revert_context(store, run, detail, report))
    if run["kind"] in ("job", "flow") and report is not None and report.get("review_file"):
        ctx["review"] = review_context(detail.get("log_dir"))
    ctx.update(events_page(store, run_id, ev_page))
    if run["kind"] in ("job", "flow"):
        ctx.update(stats_context(store, run, ctl, view))
    checks: list[dict[str, Any]] = []
    accounting: list[dict[str, Any]] = []
    usage: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    if run["kind"] == "job":
        # A report of a run still going (status running) has only the checks done so far.
        if report is not None and report.get("status") != "running":
            checks = list(report.get("checks") or [])
            accounting = job_accounting(report)
            usage = row_usage(report)
        else:
            checks = checks_from_events(store_events(store, run_id))
    elif run["kind"] == "flow" and report is not None:
        for path, t in (report.get("tasks") or {}).items():
            tasks.append({"path": path, **t, "badge": BADGE.get(_flow_status(t.get("status")), "")})
        files = flow_files(store, report)
    elif run["kind"] == "orchestration":
        for name, o in (detail.get("results") or {}).items():
            entries.append({"name": name, **o, "badge": BADGE.get(o.get("status") or "", "")})
        checks = checks_from_events(store_events(store, run_id))
    ctx.update(
        checks=checks,
        accounting=accounting,
        row_usage=usage,
        unused_flagged=sum(1 for e in usage if e.get("flagged")),
        account_cols=ACCOUNT_COLS
        + (("held_by_guard",) if any(d.get("guards") for d in _dests(report)) else ()),
        guard_dests=[d for d in _dests(report) if d.get("guards")] if run["kind"] == "job" else [],
        reconciled=reconciled_flag(report, detail) if run["kind"] == "job" else None,
        stored_differently=stored_differently(report) if run["kind"] == "job" else 0,
        flow_tasks=tasks,
        run_files=files,
        entries=entries,
        checks_failed=sum(1 for c in checks if not c.get("passed")),
    )
    return ctx


def revert_context(
    store: Store, run: dict[str, Any], detail: dict[str, Any], report: dict[str, Any] | None
) -> dict[str, Any]:
    """The run page's Revert card: whether the run can be reverted (also set as the
    report's `revert` field), and a revert run's own report."""
    from d365tool.revert.service import read_report
    from d365tool.revert.status import REVERTIBLE_KINDS, run_status

    if run["kind"] not in REVERTIBLE_KINDS:
        return {"revert": None, "revert_report": None}
    try:
        st = run_status(store, run)
    except Exception as e:  # noqa: BLE001 - the card says why
        st = {"available": False, "reason": f"revert data unreadable ({e})", "reverted_by": None}
    if report is not None:
        report["revert"] = st
    rr = read_report(detail.get("log_dir")) if run["kind"] == "revert" else None
    return {"revert": st, "revert_report": rr}


def apply_offer(
    store: Store, run: dict[str, Any], profile: str, detail: dict[str, Any], view: dict[str, Any]
) -> dict[str, Any] | None:
    """The run page's part of "Run this reviewed plan for real": for a job dry run whether
    it can be applied (or why not, or the runs that applied it); for a run that applied
    one, the dry run, and whether its failed rows can be written again."""
    from d365tool.config import get_profile
    from d365tool.jobs import reviewed

    if run["kind"] not in ("job", "flow"):
        return None
    run_id = int(run["id"])
    out: dict[str, Any] = {
        "applied_from": detail.get("applied_from"),
        "retry_of": detail.get("retry_of"),
        "applied_in": [],
    }
    if detail.get("dry_run"):
        out["applied_in"] = reviewed.applied_runs(store, run_id)
        if run["kind"] == "job" and run["status"] == "planned" and not detail.get("local_only"):
            why = reviewed.can_apply(store, run, reviewed.DEFAULT_MAX_AGE_HOURS)
            if why is None:
                try:
                    writes = get_profile(profile)[1].allow_writes
                except Exception:  # noqa: BLE001 - offered; the confirmation checks
                    writes = True
                if not writes:
                    why = f"{profile} doesn't allow writes (read-only)"
            out["dry"] = True
            out["why"] = why
    elif out["applied_from"] is not None and run["kind"] == "job" and not view.get("live"):
        chain = reviewed.applied_runs(store, int(out["applied_from"]))
        out["can_retry"] = (
            bool(chain)
            and chain[-1] == run_id
            and run["status"] in ("completed_with_errors", "failed")
            and bool(run.get("rows_failed"))
        )
    if not any(v for v in out.values()):
        return None
    return out


TRACE_FILES = (journal.EVENTS, journal.PROGRESS)
TRACE_LAST = 100


def run_folder(store: Store, run: dict[str, Any]) -> Path | None:
    """A job or flow run's folder (log_dir), if it has one."""
    ctl = store.control_get(int(run["id"]))
    detail = {**_json(ctl["detail"] if ctl else None), **_json(run.get("detail"))}
    return Path(detail["log_dir"]) if detail.get("log_dir") else None


def trace_context(folder: Path | None, errors_only: bool) -> dict[str, Any]:
    """The run page's Trace card: where the run is (progress.json) and its latest journal
    lines (events.jsonl), all or only errors, retries and warnings."""
    if folder is None or not (folder / journal.EVENTS).is_file():
        return {"trace": None}
    events, total = journal.read_events(folder, last=TRACE_LAST, errors_only=errors_only)
    for e in events:
        e["badge"] = (
            "bad"
            if e.get("kind") in ("error", "request_failed", "node_failed")
            else ("warn" if journal.is_problem(e) else EVENT_BADGE.get(str(e.get("kind")), ""))
        )
        e["detail"] = {
            k: v
            for k, v in e.items()
            if k not in ("ts", "run_id", "seq", "kind", "node", "message", "traceback", "badge")
            and v not in (None, "", [], {})
        }
    return {
        "trace": {
            "events": list(reversed(events)),
            "total": total,
            "errors_only": errors_only,
            "progress": journal.read_progress(folder),
            "files": [f for f in TRACE_FILES if (folder / f).is_file()],
        }
    }


def store_events(store: Store, run_id: int) -> list[dict[str, Any]]:
    cur = store.conn.execute(
        "SELECT id, ts, kind, node, rows, total, message, data FROM run_events"
        " WHERE run_id=? AND kind IN ('check_passed', 'check_failed') ORDER BY id",
        (run_id,),
    )
    return [
        {"kind": r[2], "node": r[3] or "", "message": r[6] or "", "data": _json(r[7])}
        for r in cur.fetchall()
    ]


def _flow_status(s: str | None) -> str:
    return {"succeeded": "ok", "done earlier": "ok"}.get(s or "", s or "")


# actions


class RunActions:
    """POST endpoints of the Runs pages (commands and resumes) and their live fragments."""

    def __init__(self, ui: UI, designer: Designer) -> None:
        self.ui = ui
        self.designer = designer
        self.resumes = Resumes()

    def _profile(self, request: Request) -> tuple[str, Profile]:
        try:
            return self.ui.resolve(request.query_params.get("profile"))
        except ConfigError as e:
            raise HTTPException(404, str(e)) from e

    async def _answer(
        self, request: Request, name: str, run_id: int, view: str, error: str | None = None
    ) -> Response:
        if request.headers.get("hx-request") != "true":
            url = f"/runs/{run_id}" if view == "detail" else "/runs"
            return RedirectResponse(f"{url}?profile={name}", status_code=303)
        if view == "detail":
            return await self.detail_fragment(request, name, run_id, error)
        return await self.list_fragment(request, name, error)

    async def list_fragment(
        self, request: Request, name: str, error: str | None = None
    ) -> Response:
        def gather() -> dict[str, Any]:
            with open_store(name) as store:
                mark_interrupted(store)
                return list_context(store, name, self.resumes)

        ctx = await off_loop(gather)
        return self.ui.render(request, "_runs_live.html", profile=name, action_error=error, **ctx)

    async def detail_fragment(
        self, request: Request, name: str, run_id: int, error: str | None = None
    ) -> Response:
        page = _page(request.query_params.get("ev_page"))

        def gather() -> tuple[dict[str, Any], dict[str, Any]]:
            with open_store(name) as store:
                mark_interrupted(store)
                run = store.get_run(run_id)
                if run is None:
                    raise HTTPException(404, f"No run {run_id}")
                return run, detail_context(store, run, name, self.resumes, page)

        run, ctx = await off_loop(gather)
        return self.ui.render(
            request, "_run_live.html", profile=name, run=run, action_error=error, **ctx
        )

    async def live_list(self, request: Request) -> Response:
        name, _ = self._profile(request)
        return await self.list_fragment(request, name)

    async def live_detail(self, request: Request) -> Response:
        name, _ = self._profile(request)
        return await self.detail_fragment(request, name, int(request.path_params["run_id"]))

    async def stats(self, request: Request) -> Response:
        """The Running stats panel of a run (`?format=json` for the numbers)."""
        name, _ = self._profile(request)
        run_id = int(request.path_params["run_id"])

        def gather() -> tuple[dict[str, Any], dict[str, Any]]:
            with open_store(name) as store:
                run = store.get_run(run_id)
                if run is None:
                    raise HTTPException(404, f"No run {run_id}")
                ctl = store.control_get(run_id)
                view = run_view(run, ctl, self.resumes.get(name, run_id))
                return run, stats_context(store, run, ctl, view)

        run, ctx = await off_loop(gather)
        if request.query_params.get("format") == "json":
            return JSONResponse({"run": run_id, **(ctx["stats"] or {})})
        return self.ui.render(request, "_run_stats.html", run=run, profile=name, **ctx)

    async def command(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        name, _ = self._profile(request)
        run_id = int(request.path_params["run_id"])
        cmd = str(form.get("cmd") or "")
        view = str(form.get("view") or "list")
        if cmd not in COMMANDS:
            raise HTTPException(400, f"Unknown command {cmd!r}")

        def send() -> str | None:
            with open_store(name) as store:
                try:
                    StoreRunControl.attach(store, run_id).command(cmd)  # type: ignore[arg-type]
                except KeyError:
                    return f"Run {run_id} can't be controlled (it has no run control)."
            return None

        error = await off_loop(send)
        return await self._answer(request, name, run_id, view, error)

    async def resume(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        name, prof = self._profile(request)
        run_id = int(request.path_params["run_id"])
        force = str(form.get("force") or "") in ("1", "true", "on")
        view = str(form.get("view") or "list")
        try:
            work, kind = await off_loop(self._resume_work, name, prof, run_id, force)
        except Refused as e:
            return await self._answer(request, name, run_id, view, str(e))
        task = self.resumes.start(name, run_id, kind, force, work)
        # A refusal comes back at once; show it with this answer.
        await asyncio.to_thread(task.wait, 1.0)
        error = task.message if task.status in ("refused", "error") else None
        return await self._answer(request, name, run_id, view, error)

    def _resume_work(
        self, name: str, prof: Profile, run_id: int, force: bool
    ) -> tuple[Callable[[], str], str]:
        with open_store(name) as store:
            mark_interrupted(store)
            run = store.get_run(run_id)
            if run is None:
                raise Refused(f"No run {run_id}.")
            ctl = store.control_get(run_id)
        view = run_view(run, ctl, self.resumes.get(name, run_id))
        if not view["resumable"]:
            raise Refused(f"Run {run_id} ({view['state']}) can't be resumed.")
        detail = {**_json(ctl["detail"] if ctl else None), **_json(run.get("detail"))}
        kind = run["kind"]
        if kind == "job":
            return self._job_work(name, prof, run, force), kind
        if kind == "flow":
            return self._flow_work(name, run, detail), kind
        return self._orchestration_work(name, run_id, force), kind

    def _job_work(
        self, name: str, prof: Profile, run: dict[str, Any], force: bool
    ) -> Callable[[], str]:
        from d365tool.jobs import load_job
        from d365tool.jobs.runner import JobRefused, RunOptions, preflight, run_job

        ws = self.designer.ws
        ref = next((j.ref for j in ws.all_jobs() if j.name == run["target"]), None)
        if ref is None:
            raise Refused(
                f"No job named '{run['target']}' in the jobs folder; resume it from the command "
                f"line: d365 run <job file> --resume {run['id']}"
            )
        try:
            job = load_job(ws.resolve(ref))
        except Exception as e:  # noqa: BLE001
            raise Refused(f"{ref}: {e}") from None
        opts = RunOptions(force=force, base_dir=ws.base_dir(ref), log_root=self.designer.logs)
        try:
            preflight(job, name, prof, opts)
        except JobRefused as e:
            raise Refused(f"Refused: {e}") from None
        factory = self.ui.client_factory
        run_id = int(run["id"])

        def work() -> str:
            async def go() -> Any:
                with open_store(name) as store:
                    async with factory(prof) as client:
                        return await run_job(
                            job,
                            profile_name=name,
                            profile=prof,
                            store=store,
                            client=client,
                            options=opts,
                            resume_from=run_id,
                        )

            try:
                rep = asyncio.run(go())
            except JobRefused as e:
                raise Refused(f"Resume refused: {e}") from None
            return rep.status

        return work

    def _flow_work(
        self, name: str, run: dict[str, Any], detail: dict[str, Any]
    ) -> Callable[[], str]:
        from d365tool.jobs.flow_runner import (
            FlowError,
            FlowOptions,
            FlowRun,
            default_launcher,
            execute_flow,
            load_environment,
            load_flow,
        )

        path = Path(detail.get("file") or "")
        if not detail.get("file") or not path.is_file():
            raise Refused(f"Run {run['id']}: its flow file is gone ({path}).")
        try:
            flow = load_flow(path)
            env = detail.get("env") or None
            environment = load_environment(path.parent, env) if env else None
        except Exception as e:  # noqa: BLE001
            raise Refused(f"{path.name}: {e}") from None
        opts = FlowOptions(
            env=env,
            base_dir=path.parent,
            log_root=self.designer.logs,
            profile=environment.profile if environment else None,
            environment=environment,
        )
        run_id = int(run["id"])

        def work() -> str:
            try:
                rep = asyncio.run(
                    execute_flow(
                        flow,
                        FlowRun(
                            path=path,
                            options=opts,
                            profile_name=name,
                            resume=run_id,
                            launcher=default_launcher(),
                        ),
                    )
                )
            except FlowError as e:
                raise Refused(f"Resume refused: {e}") from None
            return rep.status

        return work

    def _orchestration_work(self, name: str, run_id: int, force: bool) -> Callable[[], str]:
        from d365tool.cli.runall import execute_run_all

        logs = self.designer.logs

        def work() -> str:
            try:
                code = execute_run_all(
                    [], profile=name, yes=True, force=force, resume=run_id, logs=logs
                )
            except Exception as e:  # typer.Exit from a refused resume
                code = getattr(e, "exit_code", 1)
                raise Refused(f"Resume of orchestration {run_id} refused (exit {code}).") from None
            return {0: "ok", 2: "completed with errors", 3: "skipped: locked"}.get(code, "failed")

        return work


def _page(v: str | None) -> int:
    try:
        return max(1, int(v)) if v else 1
    except ValueError:
        return 1
