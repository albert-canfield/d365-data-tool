"""Running statistics of a job or flow run, built from its `RunEvent`s (pure, no I/O).

`RunStats.feed` takes events as they arrive (from a task's control in the UI process, or
read from the store a page at a time); `snapshot` answers what the Running stats panel
shows: the run's state, elapsed time, current stage, rows read / processed / planned /
written / failed / skipped so far, throughput over the last `WINDOW_S` seconds, an ETA
when the running node knows its total, and one line per node in pipeline order.

`ProgressThrottle` is the engine side: it lets through at most one `node_progress` per
node every `PROGRESS_EVERY_S` seconds, plus phase changes and the last batch.

Event data the engines add (all optional):
    run_started.data.nodes    node ids in pipeline order (shown as waiting until they start)
    run_started.data.labels   {node id: label} for nodes whose id is not a good label
    node_started.data.file    a destination that writes a file
    node_progress.data.phase  read / plan / write
    node_progress.data.estimate  the total is an estimate (shown with "≈")
    node_progress.data.unit   "iterations" for flow loops (not counted as rows)
    node_progress.data.failed rows failed so far (destinations)
    node_finished.data        destinations: planned, written, failed, skipped, invalid,
                              planned_only
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from d365tool.jobs.execution import RunEvent

WINDOW_S = 10.0
PROGRESS_EVERY_S = 0.25
MAX_NODES = 60
FINAL_STATES = frozenset({"succeeded", "failed", "stopped", "interrupted"})
_STATE_OF = {
    "run_started": "running",
    "run_resumed": "running",
    "resumed": "running",
    "breakpoint_hit": "paused",
    "paused": "paused",
    "stopping": "stopping",
    "stopped": "stopped",
}


class ProgressThrottle:
    """Whether a node_progress is worth emitting: the first one of a node, a new phase, a
    forced one (the last batch), or `every` seconds after the last one let through."""

    def __init__(self, every: float | None = None, clock: Callable[[], float] = time.monotonic):
        self.every = PROGRESS_EVERY_S if every is None else every
        self.clock = clock
        self._last: dict[str, tuple[float, Any]] = {}

    def due(self, node: str, phase: Any = None, *, force: bool = False) -> bool:
        now = self.clock()
        last = self._last.get(node)
        if force or last is None or last[1] != phase or now - last[0] >= self.every:
            self._last[node] = (now, phase)
            return True
        return False


class _Series:
    """A counter sampled over time; its rate over the last `WINDOW_S` seconds."""

    def __init__(self) -> None:
        self.pts: deque[tuple[float, float]] = deque()

    def add(self, ts: float, value: float) -> None:
        if self.pts and ts < self.pts[-1][0]:
            ts = self.pts[-1][0]
        if self.pts and self.pts[-1][1] == value:
            return
        self.pts.append((ts, value))
        cut = ts - WINDOW_S
        while len(self.pts) > 2 and self.pts[1][0] <= cut:
            self.pts.popleft()

    def _at(self, t: float) -> float:
        best = self.pts[0][1]
        for ts, v in self.pts:
            if ts > t:
                break
            best = v
        return best

    def rate(self, now: float, since: float) -> float | None:
        """Change per second over min(WINDOW_S, now - since); None in the first second."""
        if not self.pts:
            return None
        span = min(WINDOW_S, now - since)
        if span < 1.0:
            return None
        return max(0.0, (self.pts[-1][1] - self._at(now - span)) / span)


@dataclass
class _Node:
    id: str
    order: int
    status: str = "waiting"  # waiting / running / done / failed / skipped / stopped
    rows: int = 0
    total: int | None = None
    estimate: bool = False
    phase: str | None = None
    unit: str = "rows"
    started: float | None = None
    # When the current phase began: rates and ETAs measure that phase only.
    since: float | None = None
    finished: float | None = None
    file: bool = False
    # Whether any count arrived yet (a SQL step reports its rows only when it ends).
    counted: bool = False
    planned: int = 0
    written: int = 0
    failed: int = 0
    skipped: int = 0
    phases: dict[str, int] = field(default_factory=dict)
    series: _Series = field(default_factory=_Series)


def node_parts(node: str) -> tuple[str, str, str]:
    """(kind, name, parent) of a node id: "source:people" -> ("source", "people", "");
    "task:load/import/dest:accounts" -> ("dest", "accounts", "load/import")."""
    head, _, rest = node.partition(":")
    if head == "task" and rest:
        segs = rest.split("/")
        for i in range(len(segs) - 1, 0, -1):
            kind, sep, name = segs[i].partition(":")
            if sep and kind in ("source", "step", "dest", "post"):
                return kind, name, "/".join(segs[:i])
        return "task", segs[-1], "/".join(segs[:-1])
    return head, rest, ""


class RunStats:
    """Aggregates a run's events (thread-safe: one thread feeds, others take snapshots)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._nodes: dict[str, _Node] = {}
        self._labels: dict[str, str] = {}
        self._work = 0
        self._series = _Series()
        self.started: float | None = None
        self.finished: float | None = None
        self.state = "queued"
        self.status: str | None = None
        self.dry_run = False
        self.local_only = False
        self.events = 0

    # feeding

    def feed(self, e: RunEvent) -> None:
        with self._lock:
            self._feed(e)

    def feed_all(self, events: list[RunEvent]) -> None:
        with self._lock:
            for e in events:
                self._feed(e)

    def _node(self, nid: str) -> _Node:
        n = self._nodes.get(nid)
        if n is None:
            n = self._nodes[nid] = _Node(nid, len(self._nodes))
        return n

    def _set_phase_rows(self, n: _Node, phase: str, rows: int, ts: float) -> None:
        if n.unit != "rows":
            return
        old = n.phases.get(phase, 0)
        if rows != old:
            n.phases[phase] = rows
            self._work += rows - old
            self._series.add(ts, self._work)
        n.series.add(ts, sum(n.phases.values()))

    def _feed(self, e: RunEvent) -> None:
        self.events += 1
        ts = e.ts
        k = e.kind
        if k in ("run_started", "run_resumed"):
            self.started = ts
            self.finished = None
            self.status = None
            self.dry_run = bool(e.data.get("dry_run"))
            self.local_only = bool(e.data.get("local_only"))
            self._labels.update(e.data.get("labels") or {})
            for nid in e.data.get("nodes") or []:
                self._node(str(nid))
            self._series = _Series()
            self._series.add(ts, self._work)
        elif self.started is None:
            self.started = ts
        if k in _STATE_OF:
            self.state = _STATE_OF[k]
        if k == "run_finished":
            self.finished = ts
            self.status = str(e.data.get("status") or e.message or "finished")
            self.state = "finished"
            for n in self._nodes.values():
                if n.status == "running":
                    n.status = "stopped"
                    n.finished = ts
            return
        if not e.node:
            return
        n = self._node(e.node)
        if k == "node_started":
            n.status, n.started, n.finished, n.since = "running", ts, None, None
            n.file = bool(e.data.get("file")) or n.file
            n.series = _Series()
            n.series.add(ts, sum(n.phases.values()))
            if self.state == "queued":
                self.state = "running"
        elif k == "node_progress":
            if n.status in ("waiting", "stopped"):
                n.status, n.started = "running", n.started or ts
            n.unit = str(e.data.get("unit") or n.unit)
            phase = str(e.data.get("phase") or n.phase or _default_phase(n.id))
            if n.phase is not None and phase != n.phase:
                n.since = ts
                n.series = _Series()
                n.series.add(ts, sum(n.phases.values()))
            n.phase = phase
            rows = int(e.rows or 0)
            n.rows, n.counted = rows, True
            n.total = e.total
            n.estimate = bool(e.data.get("estimate")) and e.total is not None
            if phase == "plan":
                n.planned = rows
            elif phase == "write" and _kind(n.id) == "dest":
                n.written = rows
            if e.data.get("failed") is not None:
                n.failed = int(e.data["failed"])
            self._set_phase_rows(n, phase, rows, ts)
        elif k == "node_finished":
            n.status, n.finished, n.counted = "done", ts, True
            n.started = n.started or ts
            d = e.data
            if _kind(n.id) == "dest":
                n.planned = int(d.get("planned", n.planned) or 0)
                n.written = int(d.get("written", e.rows if e.rows is not None else n.written) or 0)
                n.failed = int(d.get("failed", n.failed) or 0)
                n.skipped = int(d.get("skipped", n.skipped) or 0)
                planned_only = bool(d.get("planned_only"))
                n.rows = n.planned if planned_only else n.written
                n.phase = "plan" if planned_only else "write"
                self._set_phase_rows(n, n.phase, max(n.rows, n.phases.get(n.phase, 0)), ts)
            elif e.rows is not None and n.unit == "rows":
                n.rows = int(e.rows)
                phase = n.phase or _default_phase(n.id)
                self._set_phase_rows(n, phase, max(n.rows, n.phases.get(phase, 0)), ts)
            elif e.rows is not None:
                n.rows = int(e.rows)
            if n.total is not None and not n.estimate:
                n.total = max(n.total, n.rows)
            elif n.estimate:
                n.total, n.estimate = n.rows, False
        elif k == "node_failed":
            n.status, n.finished = "failed", ts
        elif k in ("check_passed", "check_failed"):
            # A table can carry several checks; one that fails (and isn't only a warning) sticks.
            failed = k == "check_failed" and e.data.get("severity") != "warn"
            if failed or n.status != "failed":
                n.status = "failed" if failed else "done"
            n.started, n.finished = n.started or ts, ts
        elif k == "node_skipped":
            n.status = "skipped"
            if e.rows is not None:
                n.rows, n.counted = int(e.rows), True

    # reading

    def snapshot(self, now: float | None = None, state: str | None = None) -> dict[str, Any]:
        """What the panel shows. `state` (from the run control, when known) wins over the
        state the events imply while the run is live."""
        now = time.time() if now is None else now
        with self._lock:
            return self._snapshot(now, state)

    def _snapshot(self, now: float, state: str | None) -> dict[str, Any]:
        finished = self.finished is not None
        run_state = self.state
        if state and not finished:
            run_state = "running" if state == "queued" else state
            if state in FINAL_STATES:
                finished = True
        end = self.finished if self.finished is not None else now
        if finished and self.finished is None:
            done = [n.finished for n in self._nodes.values() if n.finished]
            end = max(done) if done else now
        elapsed = max(0.0, end - self.started) if self.started is not None else 0.0
        nodes = sorted(self._nodes.values(), key=lambda n: n.order)
        by_kind: dict[str, list[_Node]] = {"source": [], "step": [], "dest": []}
        for n in nodes:
            if n.unit == "rows":
                by_kind.setdefault(_kind(n.id), []).append(n)
        running = [n for n in nodes if n.status == "running"]
        cur = max(running, key=lambda n: (n.started or 0, n.order)) if running else None
        live = not finished and run_state not in FINAL_STATES
        rate = self._series.rate(now, self.started) if live and self.started is not None else None
        cur_rate = None
        if cur is not None and live:
            cur_rate = cur.series.rate(now, cur.since or cur.started or now)
        eta = None
        if cur is not None and cur.total and cur_rate and cur.rows < cur.total:
            eta = (cur.total - cur.rows) / cur_rate
        step = next((n for n in reversed(by_kind["step"]) if n.status == "running"), None)
        dests = by_kind["dest"]
        out_rows = sum(n.written for n in dests) or sum(n.planned for n in dests)
        read = sum(n.rows for n in by_kind["source"])
        shown = [n for n in nodes if n.status != "waiting" or not _nested(n.id)]
        hidden = 0
        if len(shown) > MAX_NODES:
            # Many loop iterations: every top-level node, then the latest nested ones.
            nested = [n for n in shown if _nested(n.id)]
            room = max(0, MAX_NODES - (len(shown) - len(nested)))
            drop = {n.id for n in nested[: len(nested) - room]}
            hidden = len(drop)
            shown = [n for n in shown if n.id not in drop]
        return {
            "state": "finished" if finished else run_state,
            "status": self.status,
            "live": live,
            "finished": finished,
            "elapsed": elapsed,
            "stage": _stage(cur, self._labels) if cur is not None and live else None,
            "rows_read": read,
            "step": _kind_name(step.id) if step is not None else None,
            "step_rows": step.rows if step is not None and step.counted else None,
            # Planned changes are what Dataverse/F&O/BC would receive; file outputs are counted
            # separately so a local-only run doesn't double its total.
            "planned": sum(n.planned for n in dests if not n.file),
            "written": sum(n.written for n in dests if not n.file),
            "files_written": sum(n.written for n in dests if n.file),
            "failed": sum(n.failed for n in dests),
            "skipped": sum(n.skipped for n in dests),
            "has_dests": bool(dests),
            "rate": rate,
            "eta": eta,
            "eta_estimate": bool(cur is not None and cur.estimate),
            "avg_rate": (out_rows or read) / elapsed if finished and elapsed > 0 else None,
            "dry_run": self.dry_run,
            "local_only": self.local_only,
            "nodes": [self._node_view(n, now, live) for n in shown],
            "hidden_nodes": hidden,
            "events": self.events,
        }

    def _node_view(self, n: _Node, now: float, live: bool) -> dict[str, Any]:
        kind, name, parent = node_parts(n.id)
        end = n.finished if n.finished is not None else (now if n.started else None)
        duration = end - n.started if end is not None and n.started is not None else None
        if n.status == "running" and live:
            rate = n.series.rate(now, n.since or n.started or now) if n.counted else None
        elif duration and duration > 0 and n.status in ("done", "stopped", "failed"):
            rate = n.rows / duration if n.unit == "rows" else None
        else:
            rate = None
        pct = None
        if n.total:
            pct = max(0.0, min(100.0, 100.0 * n.rows / n.total))
        return {
            "id": n.id,
            "kind": kind,
            "name": self._labels.get(n.id) or name,
            "parent": parent,
            "status": n.status,
            "rows": n.rows if n.counted or n.status != "running" else None,
            "total": n.total,
            "estimate": n.estimate,
            "pct": pct,
            "phase": n.phase,
            "unit": n.unit,
            "rate": rate if n.unit == "rows" else None,
            "duration": duration,
            "file": n.file,
        }


def _kind(nid: str) -> str:
    return node_parts(nid)[0]


def _kind_name(nid: str) -> str:
    return node_parts(nid)[1]


def _nested(nid: str) -> bool:
    return bool(node_parts(nid)[2])


def _default_phase(nid: str) -> str:
    return {"source": "read", "dest": "write"}.get(_kind(nid), "run")


def _stage(n: _Node, labels: dict[str, str]) -> str:
    kind, name, parent = node_parts(n.id)
    name = labels.get(n.id) or name
    where = f" ({parent})" if parent else ""
    if kind == "source":
        return f"Reading source {name}{where}"
    if kind == "step":
        return f"Running step {name}{where}"
    if kind == "dest":
        if n.phase == "plan":
            return f"Planning destination {name}{where}"
        if n.file:
            return f"Writing file {name}{where}"
        return f"Writing to destination {name}{where}"
    if kind == "post":
        return f"After the job: action {name}{where}"
    return f"Running task {'/'.join(x for x in (parent, name) if x)}"


# display helpers (used by the panel; numbers stay numbers in the JSON)


def fmt_int(v: int | float | None) -> str:
    return "—" if v is None else f"{round(v):,}"


def fmt_rate(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v:,.1f}/s" if v < 10 else f"{round(v):,}/s"


def fmt_duration(s: float | None) -> str:
    if s is None:
        return "—"
    s = int(round(s))
    if s < 60:
        return f"{s} s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} min {s:02d} s"
    h, m = divmod(m, 60)
    return f"{h} h {m:02d} min"


def present(snap: dict[str, Any]) -> dict[str, Any]:
    """The snapshot with display strings added (`*_text`)."""
    out = dict(snap)
    out["elapsed_text"] = fmt_duration(snap["elapsed"])
    out["rate_text"] = fmt_rate(snap["rate"])
    out["avg_rate_text"] = fmt_rate(snap["avg_rate"])
    eta = fmt_duration(snap["eta"]) if snap["eta"] is not None else "—"
    out["eta_text"] = ("≈ " + eta) if snap["eta"] is not None and snap["eta_estimate"] else eta
    for k in ("rows_read", "step_rows", "planned", "written", "files_written", "failed", "skipped"):
        out[f"{k}_text"] = fmt_int(snap[k])
    nodes = []
    for n in snap["nodes"]:
        v = dict(n)
        v["rows_text"] = fmt_int(n["rows"])
        v["total_text"] = (
            ("≈ " if n["estimate"] else "") + fmt_int(n["total"]) if n["total"] is not None else ""
        )
        v["rate_text"] = fmt_rate(n["rate"]) if n["rate"] is not None else ""
        v["duration_text"] = fmt_duration(n["duration"]) if n["duration"] is not None else ""
        nodes.append(v)
    out["nodes"] = nodes
    return out
