"""Run control contract shared by the job runner, the flow runner, the CLI and the UI.

Engines call `RunControl.gate(node)` before each unit of work (a source page, a step, a
destination batch, a flow task). `gate` returns immediately while the run is running, waits
while it is paused or stopped at a breakpoint, and raises `RunStopped` when a stop was
requested. Engines report what happens through `emit`, and record progress they must not
repeat after a restart through `checkpoint` / `get_checkpoint`.

Commands (pause, resume, stop, step, breakpoints) can come from another process, so the
persistent implementation keeps them in the profile's store; `LocalRunControl` keeps them in
memory for tests and single-process use.

Node ids:
    source:<name>      step:<name>      dest:<name or index>      post:<index>
    task:<path>        flow tasks; containers and loop iterations use "/" and "[i]",
                       e.g. "task:load_all/each_file[3]/import"
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from enum import StrEnum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class RunState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSING = "pausing"  # pause requested; the engine stops at its next gate
    PAUSED = "paused"
    STOPPING = "stopping"
    STOPPED = "stopped"  # stopped by request; resumable
    INTERRUPTED = "interrupted"  # the process died mid-run; resumable
    FAILED = "failed"
    SUCCEEDED = "succeeded"


RESUMABLE = frozenset({RunState.STOPPED, RunState.INTERRUPTED, RunState.FAILED, RunState.PAUSED})

EventKind = Literal[
    "run_started",
    "run_resumed",
    "node_started",
    "node_progress",
    "node_finished",
    "node_skipped",  # already done according to a checkpoint
    "node_failed",
    "check_passed",
    "check_failed",
    "checkpoint",
    "breakpoint_hit",
    "paused",
    "resumed",
    "stopping",
    "stopped",
    "warning",
    "run_finished",
]


class RunEvent(BaseModel):
    run_id: int | str
    kind: EventKind
    ts: float = Field(default_factory=time.time)
    node: str | None = None
    # node_progress: rows done so far and the expected total when known.
    rows: int | None = None
    total: int | None = None
    message: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


Command = Literal["pause", "resume", "stop", "step"]


class RunStopped(Exception):
    """Raised by `gate` after a stop request; the engine unwinds and leaves checkpoints."""


class RunControl(Protocol):
    run_id: int | str

    @property
    def state(self) -> RunState: ...

    async def gate(self, node: str) -> None:
        """Wait while paused or held at a breakpoint on `node`; raise RunStopped on stop."""

    def emit(self, event: RunEvent) -> None: ...

    def checkpoint(self, key: str, data: dict[str, Any]) -> None:
        """Durably record progress under `key` (e.g. "source:people", "dest:load/batch:41")."""

    def get_checkpoint(self, key: str) -> dict[str, Any] | None: ...

    def command(self, cmd: Command) -> None: ...

    def set_breakpoints(self, nodes: Iterable[str]) -> None: ...


class LocalRunControl:
    """In-memory RunControl: one process, nothing survives a restart."""

    def __init__(self, run_id: int | str, breakpoints: Iterable[str] = ()):
        self.run_id = run_id
        self._state = RunState.RUNNING
        self._breakpoints = set(breakpoints)
        self._step_once = False
        self._wake = asyncio.Event()
        self.events: list[RunEvent] = []
        self._checkpoints: dict[str, dict[str, Any]] = {}

    @property
    def state(self) -> RunState:
        return self._state

    async def gate(self, node: str) -> None:
        if node in self._breakpoints and not self._step_once and self._state == RunState.RUNNING:
            self._state = RunState.PAUSED
            self.emit(RunEvent(run_id=self.run_id, kind="breakpoint_hit", node=node))
        self._step_once = False
        if self._state == RunState.PAUSING:
            self._state = RunState.PAUSED
            self.emit(RunEvent(run_id=self.run_id, kind="paused", node=node))
        while self._state == RunState.PAUSED:
            self._wake.clear()
            await self._wake.wait()
        if self._state in (RunState.STOPPING, RunState.STOPPED):
            self._state = RunState.STOPPED
            self.emit(RunEvent(run_id=self.run_id, kind="stopped", node=node))
            raise RunStopped(node)

    def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def checkpoint(self, key: str, data: dict[str, Any]) -> None:
        self._checkpoints[key] = dict(data)

    def get_checkpoint(self, key: str) -> dict[str, Any] | None:
        cp = self._checkpoints.get(key)
        return dict(cp) if cp is not None else None

    def command(self, cmd: Command) -> None:
        if cmd == "pause" and self._state == RunState.RUNNING:
            self._state = RunState.PAUSING
        elif cmd == "resume" and self._state in (RunState.PAUSED, RunState.PAUSING):
            self._state = RunState.RUNNING
            self.emit(RunEvent(run_id=self.run_id, kind="resumed"))
        elif cmd == "step" and self._state == RunState.PAUSED:
            self._step_once = True
            self._state = RunState.RUNNING
        elif cmd == "stop" and self._state not in (RunState.STOPPED, RunState.SUCCEEDED):
            self._state = RunState.STOPPING
            self.emit(RunEvent(run_id=self.run_id, kind="stopping"))
        self._wake.set()

    def set_breakpoints(self, nodes: Iterable[str]) -> None:
        self._breakpoints = set(nodes)
