"""A job run's incident trace: `events.jsonl` and `progress.json` in its run folder.

`events.jsonl` is append-only, one JSON object per line, flushed line by line (and synced
to disk on errors and at the end); a resumed run appends to it. Every line has:

    ts       time, ISO 8601 UTC with milliseconds
    run_id   the run
    seq      line number within this attempt of the run (starts at 1 again on resume)
    kind     what happened (below)
    node     the node it concerns; for requests, the node of the last gate (e.g.
             "source:accounts/page:37", "dest:load/chunk:2/batch:14")

and, depending on `kind`:

    run_started / run_resumed / node_started / node_progress / node_finished /
    node_skipped / node_failed / warning / check_* / paused / stopped / run_finished
             the run's events (`rows`, `total`, `message`, `data`)
    checkpoint      `key` and where the run is (`rows`, `page`, `chunk`, `done`, ...)
    retry           `what` (request), `attempt`, `max`, `delay_s`, `status`, `code`,
                    `message`, `request_id`
    token_refresh   a 401 answered with a new token
    request_failed  a request that failed for good: `what`, `attempts`, `status`, `code`,
                    `message`, `request_id`
    outage_wait     a source page or write batch tried again later: `delay_s`, `reason`
    batch           a write batch committed: `write_run`, `batch`, `ok`, `failed` and the
                    first failure's `status` / `code` / `message`
    error           an exception: `error` (type), `message`, `traceback`, `status`,
                    `code`, `request_id`
    stall           nothing progressed for `idle_s` seconds; `waiting_on`
    stop_requested  a stop asked for by a signal (`reason`)
    interrupted     the process running the run was found gone (written by the next one)

`progress.json` says where the run is ("where we are" after an incident); it is replaced
atomically (temporary file, then rename) at every gate (page, batch, step), at node
boundaries and otherwise at most once a second.

A flow run keeps the same two files in its run folder: its events are the tasks' (`node` is
the task's node id; a job task also gets a `job_run` line naming the job run it started,
a failed task an `error` line with the traceback), and `progress.json` adds `tasks` (done /
failed / skipped / pending counts, the tasks running now) and `kind: "flow"`.
"""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from d365tool.jobs.execution import RunEvent
from d365tool.jobs.runstats import RunStats
from d365tool.oscompat import atomic_write_text

EVENTS = "events.jsonl"
PROGRESS = "progress.json"
PROGRESS_EVERY_S = 1.0
# Checkpoint fields worth a line in the journal (the rest can be large).
_CP_FIELDS = (
    "done",
    "rows",
    "page",
    "text",
    "last",
    "chunk",
    "plan_id",
    "write_run_id",
    "status",
    "item",
    "offset",
)
# Events that mean the run moved on (the stall watchdog's clock).
_IDLE_KINDS = frozenset({"retry", "token_refresh", "request_failed", "outage_wait", "stall"})
# Client events also written to run.log.
_LOGGED = frozenset({"retry", "token_refresh", "request_failed", "outage_wait"})


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _clean(v: Any) -> Any:
    if isinstance(v, str) and len(v) > 4000:
        return v[:4000] + "..."
    return v


def exception_fields(e: BaseException) -> dict[str, Any]:
    """What the journal keeps of an exception: type, message, traceback and, for a
    service error, the HTTP status, error code and request id."""
    out: dict[str, Any] = {
        "error": type(e).__name__,
        "message": str(e) or type(e).__name__,
        "traceback": "".join(traceback.format_exception(e)).rstrip(),
    }
    for attr, key in (("status", "status"), ("code", "code"), ("request_id", "request_id")):
        v = getattr(e, attr, None)
        if v is not None and isinstance(v, int | str):
            out[key] = v
    return out


def _fmt_s(s: float) -> str:
    s = int(s)
    return f"{s} s" if s < 60 else f"{s // 60} min {s % 60:02d} s"


class Journal:
    """Writes a run's `events.jsonl` and `progress.json`; the `trace.Sink` of the run."""

    def __init__(
        self,
        run_dir: Path,
        run_id: int,
        *,
        job: str,
        profile: str,
        log: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        from d365tool.write.logs import trim_partial_line

        self.run_dir = run_dir
        self.run_id = run_id
        self.job = job
        self.profile = profile
        self.path = run_dir / EVENTS
        self.progress_path = run_dir / PROGRESS
        self._log = log
        self._clock = clock
        self._lock = threading.RLock()
        trim_partial_line(self.path)
        self._fh: Any = self.path.open("a", encoding="utf-8", newline="\n")
        self.seq = 0
        self.node: str | None = None
        self.stats = RunStats()
        self.started = clock()
        self.status = "running"
        self.retries = 0
        self.last_retry: dict[str, Any] | None = None
        self.last_error: dict[str, Any] | None = None
        self.last_checkpoint: dict[str, Any] | None = None
        self._waits: dict[int, tuple[str, float, str | None]] = {}
        self._next_wait = 0
        self._last_progress = clock()
        self._last_stall = 0.0
        self._last_write = 0.0
        # Extra fields for progress.json (a flow run's task counts).
        self.extra: Callable[[], dict[str, Any]] | None = None

    # writing

    def _line(self, kind: str, fields: dict[str, Any], *, sync: bool = False) -> None:
        with self._lock:
            if self._fh is None:
                return
            self.seq += 1
            now = self._clock()
            rec: dict[str, Any] = {
                "ts": _iso(now),
                "run_id": self.run_id,
                "seq": self.seq,
                "kind": kind,
                "node": fields.pop("node", None) or self.node,
            }
            rec.update({k: _clean(v) for k, v in fields.items() if v is not None})
            try:
                self._fh.write(json.dumps(rec, default=str, ensure_ascii=False) + "\n")
                self._fh.flush()
                if sync:
                    os.fsync(self._fh.fileno())
            except (OSError, ValueError):
                pass
            if kind not in _IDLE_KINDS:
                self._last_progress = now

    def event(self, e: RunEvent) -> None:
        """One of the run's events (also fed to the running stats)."""
        fields: dict[str, Any] = {"node": e.node, "rows": e.rows, "total": e.total}
        if e.message:
            fields["message"] = e.message
        if e.data:
            fields["data"] = {k: v for k, v in e.data.items() if k not in ("nodes", "labels")}
        self.stats.feed(e)
        sync = e.kind in ("node_failed", "run_finished", "stopped")
        self._line(e.kind, fields, sync=sync)
        boundary = e.kind in ("node_started", "node_finished", "node_failed", "node_skipped")
        self.write_progress(force=boundary or sync)

    def record(self, kind: str, **fields: Any) -> None:
        """A retry, a failed request, a write batch... (`trace.record`)."""
        if kind == "retry":
            self.retries += 1
            self.last_retry = {"ts": _iso(self._clock()), **fields}
        elif kind == "request_failed":
            self.last_error = {"ts": _iso(self._clock()), "kind": kind, **fields}
        self._line(kind, dict(fields), sync=kind == "request_failed")
        if kind in _LOGGED and self._log is not None:
            self._log(_describe(kind, fields))
        self.write_progress()

    def at(self, node: str) -> None:
        """The run reached a gate (a page, a batch, a step)."""
        self.node = node
        self.write_progress(force=True)

    def checkpoint(self, key: str, data: dict[str, Any]) -> None:
        brief = {k: data[k] for k in _CP_FIELDS if k in data and data[k] is not None}
        self.last_checkpoint = {"key": key, "ts": _iso(self._clock()), **brief}
        self._line("checkpoint", {"key": key, **brief})
        self.write_progress(force=bool(data.get("done")))

    def error(self, where: str, e: BaseException, node: str | None = None) -> None:
        fields = exception_fields(e)
        self.last_error = {
            "ts": _iso(self._clock()),
            "where": where,
            **{k: v for k, v in fields.items() if k != "traceback"},
        }
        self._line("error", {"node": node, "where": where, **fields}, sync=True)
        self.write_progress(force=True)

    def note(self, kind: str, **fields: Any) -> None:
        self._line(kind, fields, sync=True)
        self.write_progress(force=True)

    # waiting (trace.Sink) and the stall watchdog

    def wait_begin(self, what: str) -> int:
        with self._lock:
            self._next_wait += 1
            self._waits[self._next_wait] = (what, self._clock(), self.node)
            return self._next_wait

    def wait_end(self, token: int) -> None:
        with self._lock:
            self._waits.pop(token, None)

    def waiting_on(self) -> list[dict[str, Any]]:
        now = self._clock()
        with self._lock:
            waits = sorted(self._waits.values(), key=lambda w: w[1])
        return [
            {"what": what, "for_s": round(now - since, 1), "node": node}
            for what, since, node in waits
        ]

    def stalled(self, after: float) -> str | None:
        """A warning when nothing progressed for `after` seconds (once per `after`)."""
        now = self._clock()
        idle = now - self._last_progress
        if after <= 0 or idle < after or now - self._last_stall < after:
            return None
        self._last_stall = now
        waits = self.waiting_on()
        if waits:
            w = waits[0]
            more = f" (and {len(waits) - 1} more)" if len(waits) > 1 else ""
            msg = (
                f"no progress for {_fmt_s(idle)}; waiting on {w['what']} for "
                f"{_fmt_s(w['for_s'])}{more}"
            )
        else:
            msg = (
                f"no progress for {_fmt_s(idle)}; no request outstanding, still in "
                f"{self.node or 'the run'}"
            )
        self._line("stall", {"idle_s": round(idle, 1), "waiting_on": waits, "message": msg})
        self.write_progress(force=True)
        return msg

    # progress.json

    def progress(self) -> dict[str, Any]:
        now = self._clock()
        snap = self.stats.snapshot(now)
        out: dict[str, Any] = {
            "run_id": self.run_id,
            "job": self.job,
            "profile": self.profile,
            "status": self.status,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "started_at": _iso(self.started),
            "updated_at": _iso(now),
            "current_node": self.node,
            "stage": snap.get("stage"),
            "last_checkpoint": self.last_checkpoint,
            "rows_read": snap.get("rows_read", 0),
            "rows_planned": snap.get("planned", 0),
            "rows_written": snap.get("written", 0),
            "rows_failed": snap.get("failed", 0),
            "rows_skipped": snap.get("skipped", 0),
            "retries": self.retries,
            "last_retry": self.last_retry,
            "last_error": self.last_error,
            "waiting_on": self.waiting_on(),
            "events": self.seq,
        }
        if self.extra is not None:
            try:
                out.update(self.extra())
            except Exception:  # noqa: BLE001 - progress must not break the run
                pass
        return out

    def write_progress(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_write < PROGRESS_EVERY_S:
            return
        self._last_write = now
        try:
            text = json.dumps(self.progress(), indent=2, default=str)
            atomic_write_text(self.progress_path, text)
        except (OSError, ValueError):
            pass

    def close(self, status: str) -> None:
        self.status = status
        self.write_progress(force=True)
        with self._lock:
            fh, self._fh = self._fh, None
        if fh is not None:
            try:
                fh.flush()
                os.fsync(fh.fileno())
            except (OSError, ValueError):
                pass
            fh.close()


def _describe(kind: str, f: dict[str, Any]) -> str:
    what = f.get("what") or "request"
    status = f.get("status")
    why = f"HTTP {status}" if status else (f.get("error") or "no reply")
    if f.get("code"):
        why += f" {f['code']}"
    msg = f.get("message") or f.get("reason") or ""
    rid = f" (request id {f['request_id']})" if f.get("request_id") else ""
    if kind == "retry":
        return (
            f"retry {f.get('attempt')}/{f.get('max')} of {what} in {f.get('delay_s')}s: "
            f"{why}{': ' + msg if msg else ''}{rid}"
        )
    if kind == "token_refresh":
        return f"{what}: HTTP 401, signing in again{rid}"
    if kind == "outage_wait":
        where = f"write batch {f['batch']}" if "batch" in f else what
        return f"{where}: service unavailable ({msg}); trying again in {f.get('delay_s')}s"
    return f"{what} failed after {f.get('attempts')} attempt(s): {why}: {msg}{rid}"


def read_events(
    run_dir: Path, *, last: int = 200, errors_only: bool = False
) -> tuple[list[dict[str, Any]], int]:
    """(the last `last` journal lines, oldest first, and how many lines matched)."""
    path = run_dir / EVENTS
    tail: deque[str] = deque(maxlen=max(1, last))
    total = 0
    try:
        fh = path.open(encoding="utf-8", errors="replace")
    except OSError:
        return [], 0
    with fh:
        for line in fh:
            if not line.strip():
                continue
            if errors_only and not _PROBLEM.search(line):
                continue
            total += 1
            tail.append(line)
    out = []
    for line in tail:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and (not errors_only or is_problem(rec)):
            out.append(rec)
    return out, total


PROBLEM_KINDS = (
    "error",
    "request_failed",
    "node_failed",
    "check_failed",
    "retry",
    "token_refresh",
    "outage_wait",
    "stall",
    "interrupted",
    "stop_requested",
    "warning",
)
_PROBLEM = re.compile(
    r'"kind": "(?:' + "|".join(PROBLEM_KINDS) + r')"|"kind": "batch".*"failed": [1-9]'
)


def is_problem(rec: dict[str, Any]) -> bool:
    """Errors, retries and warnings (the journal's "errors only" view)."""
    if rec.get("kind") in PROBLEM_KINDS:
        return True
    return rec.get("kind") == "batch" and bool(rec.get("failed"))


def read_progress(run_dir: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((run_dir / PROGRESS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def mark_folder_interrupted(run_dir: Path, run_id: int, why: str) -> None:
    """The process of a run was found gone: say so in its journal, and in its progress and
    report files when they still say it is running."""
    if not run_dir.is_dir():
        return
    now = time.time()
    rec = {
        "ts": _iso(now),
        "run_id": run_id,
        "kind": "interrupted",
        "node": None,
        "message": why,
    }
    prog = read_progress(run_dir)
    if prog is not None:
        rec["node"] = prog.get("current_node")
    try:
        from d365tool.write.logs import trim_partial_line

        trim_partial_line(run_dir / EVENTS)
        with (run_dir / EVENTS).open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
    except OSError:
        pass
    if prog is not None and prog.get("status") == "running":
        prog.update(status="interrupted", updated_at=_iso(now), interrupted=why)
        try:
            atomic_write_text(run_dir / PROGRESS, json.dumps(prog, indent=2, default=str))
        except OSError:
            pass
    report = run_dir / "report.json"
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict) and data.get("status") == "running":
        data["status"] = "interrupted"
        data["interrupted"] = why
        try:
            atomic_write_text(report, json.dumps(data, indent=2, default=str))
        except OSError:
            pass
