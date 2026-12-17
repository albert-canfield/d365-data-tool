"""Persistent run control: `StoreRunControl` keeps a run's state, commands, breakpoints,
heartbeat, checkpoints and events in the profile's store, so another process (the CLI, the
UI) can pause, resume, step or stop a run and follow its events.

Tables (store migration 4):

- `run_control`: one row per run: `state` (a `RunState` value), `step_once`, `breakpoints`
  (JSON list of node ids), `pid` / `host` / `heartbeat` of the process running it, `detail`
  (JSON: job name, job file, run folder, staging database).
- `run_checkpoints`: (run_id, key) -> JSON; written immediately, read on resume.
- `run_events`: append-only (`id` increases); poll with `read_events(store, run_id, since)`.

The engine process creates the control with `StoreRunControl(store, run_id)` (or
`StoreRunControl.start(store, kind, target)` to make the `runs` row too); other processes
use `StoreRunControl.attach(store, run_id)` and only call `command`, `set_breakpoints`,
`state` and `events`. Commands change `state` in one transaction (the same transitions as
`LocalRunControl`); the engine sees them at its next `gate`, which polls the store at most
every `POLL_S` seconds while running and sleeps in `PAUSED_POLL_S` steps while paused.

A background thread refreshes the heartbeat every `HEARTBEAT_S` seconds (so a long
SQLite step does not look dead) and flushes buffered events. `mark_interrupted(store)`
marks runs whose heartbeat is older than `STALE_S` and whose process is gone as
INTERRUPTED; `d365 runs`, the UI and the next run call it.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import threading
import time
from collections.abc import Iterable
from typing import Any

from d365tool.jobs.execution import Command, RunEvent, RunState, RunStopped
from d365tool.oscompat import pid_alive
from d365tool.store import Store

POLL_S = 0.5
PAUSED_POLL_S = 0.25
HEARTBEAT_S = 5.0
STALE_S = 30.0
FLUSH_EVERY = 50
FLUSH_S = 0.5
ACTIVE = frozenset(
    {RunState.QUEUED, RunState.RUNNING, RunState.PAUSING, RunState.PAUSED, RunState.STOPPING}
)
FINAL = frozenset({RunState.SUCCEEDED, RunState.FAILED, RunState.STOPPED, RunState.INTERRUPTED})
# Events written at once rather than with the next batch.
_URGENT = frozenset(
    {
        "run_started",
        "run_resumed",
        "paused",
        "resumed",
        "stopping",
        "stopped",
        "breakpoint_hit",
        "node_failed",
        "check_failed",
        "run_finished",
    }
)
# (store path, run id) of runs this process is executing right now.
_LIVE: set[tuple[str, int]] = set()
_HOST = socket.gethostname()


def _event_row(e: RunEvent) -> tuple[Any, ...]:
    return (
        int(e.run_id),
        e.ts,
        e.kind,
        e.node,
        e.rows,
        e.total,
        e.message,
        json.dumps(e.data, default=str) if e.data else None,
    )


def read_events(
    store: Store, run_id: int, since: int = 0, limit: int = 1000
) -> list[tuple[int, RunEvent]]:
    """(event id, event) pairs of a run newer than `since`, oldest first."""
    out = []
    for r in store.run_events(run_id, since, limit):
        out.append(
            (
                int(r["id"]),
                RunEvent(
                    run_id=r["run_id"],
                    kind=r["kind"],
                    ts=r["ts"],
                    node=r["node"],
                    rows=r["rows"],
                    total=r["total"],
                    message=r["message"],
                    data=json.loads(r["data"]) if r["data"] else {},
                ),
            )
        )
    return out


def mark_interrupted(store: Store, stale_after: float = STALE_S) -> list[int]:
    """Mark active runs whose engine is gone as INTERRUPTED; returns their ids.

    A run counts as gone when its heartbeat is older than `stale_after` and its process no
    longer exists (on another machine only the heartbeat can tell), or when it belongs to
    this process but no engine in it is executing the run any more."""
    now = time.time()
    gone = []
    for r in store.active_controls():
        run_id = int(r["run_id"])
        if (store.path, run_id) in _LIVE:
            continue
        same_host = r["host"] == _HOST
        if same_host and r["pid"] == os.getpid():
            dead = True
        elif now - (r["heartbeat"] or 0) <= stale_after:
            dead = False
        else:
            dead = not (same_host and pid_alive(r["pid"]))
        if dead:
            gone.append(run_id)
    why = "the process running this run is gone; marked interrupted"
    for run_id in gone:
        store.control_update(run_id, state=RunState.INTERRUPTED.value)
        run = store.get_run(run_id)
        if run is not None and run["status"] in ("running", "paused"):
            store.set_run_status(run_id, RunState.INTERRUPTED.value)
        _mark_folder(store, run_id, why)
        store.add_events(
            [
                _event_row(
                    RunEvent(
                        run_id=run_id,
                        kind="warning",
                        message=why,
                    )
                )
            ]
        )
    return gone


def _mark_folder(store: Store, run_id: int, why: str) -> None:
    """Say so in the run folder too (journal, progress.json, report.json)."""
    from pathlib import Path

    from d365tool.jobs.journal import mark_folder_interrupted

    row = store.control_get(run_id)
    try:
        log_dir = json.loads((row or {}).get("detail") or "{}").get("log_dir")
    except ValueError:
        return
    if log_dir:
        try:
            mark_folder_interrupted(Path(log_dir), run_id, why)
        except OSError:
            pass


class StoreRunControl:
    """RunControl backed by the profile store (see the module docstring)."""

    def __init__(
        self,
        store: Store,
        run_id: int,
        *,
        kind: str = "job",
        breakpoints: Iterable[str] | None = None,
        detail: dict[str, Any] | None = None,
        owner: bool = True,
        heartbeat: bool = True,
    ):
        self.store = store
        self.run_id = run_id
        self.owner = owner
        self._lock = threading.RLock()
        self._buffer: list[RunEvent] = []
        self._last_flush = time.monotonic()
        self._last_poll = 0.0
        self._cached: dict[str, Any] = {}
        self._closed = False
        self._thread: threading.Thread | None = None
        self._stop_thread = threading.Event()
        if not owner:
            self._refresh(force=True)
            return
        bps = json.dumps(sorted(set(breakpoints))) if breakpoints is not None else None
        prev = store.control_get(run_id)
        if prev is not None and prev["state"] in ACTIVE and (store.path, run_id) in _LIVE:
            raise RuntimeError(f"run {run_id} is already running in this process")
        store.control_init(
            run_id,
            kind=kind,
            state=RunState.RUNNING.value,
            pid=os.getpid(),
            host=_HOST,
            detail=json.dumps(detail) if detail is not None else None,
            breakpoints=bps,
        )
        run = store.get_run(run_id)
        if run is not None and run["status"] != "running":
            store.reopen_run(run_id)
        _LIVE.add((store.path, run_id))
        self._refresh(force=True)
        if heartbeat and store.path != ":memory:":
            self._thread = threading.Thread(
                target=self._beat, name=f"d365-run-{run_id}-heartbeat", daemon=True
            )
            self._thread.start()

    @classmethod
    def start(
        cls, store: Store, kind: str, target: str | None = None, **kw: Any
    ) -> StoreRunControl:
        """A new `runs` row (status running) and its control."""
        return cls(store, store.start_run(kind, target), kind=kind, **kw)

    @classmethod
    def attach(cls, store: Store, run_id: int) -> StoreRunControl:
        """Control an existing run from another process (commands, state, events)."""
        if store.control_get(run_id) is None:
            raise KeyError(f"run {run_id} has no run control (not started by this version?)")
        return cls(store, run_id, owner=False)

    # state

    def _refresh(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if force or now - self._last_poll >= POLL_S or not self._cached:
            row = self.store.control_get(self.run_id)
            self._cached = row or {"state": RunState.RUNNING.value, "breakpoints": "[]"}
            self._last_poll = now
        return self._cached

    @property
    def state(self) -> RunState:
        return RunState(self._refresh(force=not self.owner)["state"])

    @property
    def breakpoints(self) -> set[str]:
        return set(json.loads(self._refresh()["breakpoints"] or "[]"))

    @property
    def detail(self) -> dict[str, Any]:
        raw = self._refresh(force=True).get("detail")
        return json.loads(raw) if raw else {}

    def heartbeat_age(self) -> float | None:
        hb = self._refresh(force=True).get("heartbeat")
        return time.time() - hb if hb else None

    def _set_state(self, state: RunState, **extra: Any) -> None:
        self.store.control_update(self.run_id, state=state.value, **extra)
        self._refresh(force=True)
        run = self.store.get_run(self.run_id)
        if run is None:
            return
        if state == RunState.PAUSED and run["status"] == "running":
            self.store.set_run_status(self.run_id, "paused")
        elif state == RunState.RUNNING and run["status"] == "paused":
            self.store.set_run_status(self.run_id, "running")

    # engine side

    def _transition(self, before: Iterable[RunState], after: RunState) -> bool:
        """Change the state only if it still is one of `before` (a command may have raced)."""
        names = [s.value for s in before]
        with self.store.tx() as c:
            cur = c.execute(
                f"UPDATE run_control SET state=?, updated_at=? WHERE run_id=?"
                f" AND state IN ({','.join('?' for _ in names)})",
                (after.value, time.time(), self.run_id, *names),
            )
            changed = cur.rowcount == 1
            if changed and after == RunState.PAUSED:
                c.execute(
                    "UPDATE runs SET status='paused' WHERE id=? AND status='running'",
                    (self.run_id,),
                )
        self._refresh(force=True)
        return changed

    async def gate(self, node: str) -> None:
        """Wait while paused or held at a breakpoint on `node`; raise RunStopped on stop."""
        self._maybe_flush()
        row = self._refresh()
        state = RunState(row["state"])
        bps = set(json.loads(row["breakpoints"] or "[]"))
        if state == RunState.RUNNING and node in bps:
            row = self._refresh(force=True)
            if not row["step_once"] and self._transition([RunState.RUNNING], RunState.PAUSED):
                self.emit(RunEvent(run_id=self.run_id, kind="breakpoint_hit", node=node))
            row = self._cached
            state = RunState(row["state"])
        if row.get("step_once"):
            self.store.control_update(self.run_id, step_once=0)
            row = self._refresh(force=True)
        if state == RunState.PAUSING:
            if self._transition([RunState.PAUSING], RunState.PAUSED):
                self.emit(RunEvent(run_id=self.run_id, kind="paused", node=node))
            state = RunState(self._cached["state"])
        while state == RunState.PAUSED:
            self.flush()
            await asyncio.sleep(PAUSED_POLL_S)
            state = RunState(self._refresh(force=True)["state"])
        if state in (RunState.STOPPING, RunState.STOPPED):
            self._transition([RunState.STOPPING, RunState.PAUSED], RunState.STOPPED)
            self.emit(RunEvent(run_id=self.run_id, kind="stopped", node=node))
            raise RunStopped(node)

    def emit(self, event: RunEvent) -> None:
        with self._lock:
            self._buffer.append(event)
        if event.kind in _URGENT:
            self.flush()
        else:
            self._maybe_flush()

    def _maybe_flush(self) -> None:
        if len(self._buffer) >= FLUSH_EVERY or time.monotonic() - self._last_flush >= FLUSH_S:
            self.flush()

    def flush(self, store: Store | None = None) -> None:
        with self._lock:
            pending, self._buffer = self._buffer, []
            self._last_flush = time.monotonic()
            if pending:
                (store or self.store).add_events([_event_row(e) for e in pending])

    def checkpoint(self, key: str, data: dict[str, Any]) -> None:
        """Durably record progress under `key` (written before this returns)."""
        self.store.put_checkpoint(self.run_id, key, json.dumps(data, default=str))

    def get_checkpoint(self, key: str) -> dict[str, Any] | None:
        raw = self.store.get_checkpoint(self.run_id, key)
        return json.loads(raw) if raw is not None else None

    def checkpoints(self, prefix: str = "") -> dict[str, dict[str, Any]]:
        return {k: json.loads(v) for k, v in self.store.checkpoints(self.run_id, prefix).items()}

    def clear_checkpoints(self, prefix: str) -> None:
        self.store.delete_checkpoints(self.run_id, prefix)

    def events(self, since: int = 0, limit: int = 1000) -> list[tuple[int, RunEvent]]:
        self.flush()
        return read_events(self.store, self.run_id, since, limit)

    def finish(self, state: RunState) -> None:
        """Record the run's final state (engine side) and stop the heartbeat."""
        self._set_state(state)
        self.close()

    def close(self) -> None:
        """Stop the heartbeat and flush events. An engine that exits while the run is still
        active (cancelled, crashed) leaves it INTERRUPTED, so it can be resumed."""
        if self._closed:
            return
        self._closed = True
        self._stop_thread.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self.owner:
            try:
                if RunState(self._refresh(force=True)["state"]) in ACTIVE:
                    self._set_state(RunState.INTERRUPTED)
                    run = self.store.get_run(self.run_id)
                    if run is not None and run["status"] in ("running", "paused"):
                        self.store.set_run_status(self.run_id, RunState.INTERRUPTED.value)
            finally:
                _LIVE.discard((self.store.path, self.run_id))
        self.flush()

    def _beat(self) -> None:
        try:
            conn_store = Store(self.store.path)
        except sqlite3.Error:
            return
        try:
            while not self._stop_thread.wait(HEARTBEAT_S if not self._buffer else FLUSH_S):
                try:
                    conn_store.control_update(self.run_id, heartbeat=time.time())
                    self.flush(conn_store)
                except sqlite3.Error:
                    pass
        finally:
            conn_store.close()

    # commands (any process)

    def command(self, cmd: Command) -> None:
        events: list[RunEvent] = []
        with self.store.tx() as c:
            row = c.execute(
                "SELECT state FROM run_control WHERE run_id=?", (self.run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"run {self.run_id} has no run control")
            state = RunState(row[0])
            new: RunState | None = None
            step = 0
            if cmd == "pause" and state == RunState.RUNNING:
                new = RunState.PAUSING
            elif cmd == "resume" and state in (RunState.PAUSED, RunState.PAUSING):
                new = RunState.RUNNING
                events.append(RunEvent(run_id=self.run_id, kind="resumed"))
            elif cmd == "step" and state == RunState.PAUSED:
                new, step = RunState.RUNNING, 1
            elif cmd == "stop" and state in ACTIVE and state != RunState.STOPPING:
                new = RunState.STOPPING
                events.append(RunEvent(run_id=self.run_id, kind="stopping"))
            if new is not None:
                c.execute(
                    "UPDATE run_control SET state=?, step_once=?, updated_at=? WHERE run_id=?",
                    (new.value, step, time.time(), self.run_id),
                )
                if new == RunState.RUNNING:
                    c.execute(
                        "UPDATE runs SET status='running' WHERE id=? AND status='paused'",
                        (self.run_id,),
                    )
        self._refresh(force=True)
        for e in events:
            self.emit(e)
        self.flush()

    def set_breakpoints(self, nodes: Iterable[str]) -> None:
        self.store.control_update(self.run_id, breakpoints=json.dumps(sorted(set(nodes))))
        self._refresh(force=True)
