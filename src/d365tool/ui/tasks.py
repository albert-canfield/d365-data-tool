"""Dry runs and runs started from the UI, each in its own thread; the page polls them."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from d365tool.client import DataverseClient
from d365tool.config import Profile
from d365tool.jobs.execution import RunEvent
from d365tool.jobs.models import Job
from d365tool.jobs.runner import JobRefused, JobReport, RunOptions, run_job
from d365tool.jobs.runstats import RunStats, present
from d365tool.store import open_store

MAX_EVENTS = 400
LOG_LINES = 50
log = logging.getLogger("d365tool.ui")
KEEP_TASKS = 50


@dataclass
class Task:
    id: str
    kind: str  # dryrun / run
    ref: str
    job_name: str
    profile: str
    text_hash: str
    status: str = "running"  # running / done / refused / error
    events: list[str] = field(default_factory=list)
    report: JobReport | None = None
    error: str | None = None
    started: float = field(default_factory=time.time)
    finished: float | None = None
    thread: threading.Thread | None = None
    # The run's id in the profile store once it started (pause / stop / events use it).
    run_id: int | None = None
    # What ran, for the write confirmation after a plan.
    job: Job | None = None
    profile_config: Profile | None = None
    stats: RunStats = field(default_factory=RunStats)
    # Why a run asked for is a dry run ("read_only": the environment doesn't allow writes).
    reason: str | None = None

    @property
    def done(self) -> bool:
        return self.status != "running"

    def event(self, msg: str) -> None:
        self.events.append(msg)
        if len(self.events) > MAX_EVENTS:
            del self.events[: len(self.events) - MAX_EVENTS]

    def wait(self, timeout: float = 30) -> None:
        if self.thread is not None:
            self.thread.join(timeout)


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Tasks:
    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}
        self._lock = threading.Lock()

    def get(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    def running_for(self, ref: str) -> Task | None:
        return next((t for t in self._tasks.values() if t.ref == ref and not t.done), None)

    def latest_for(self, ref: str) -> Task | None:
        ts = [t for t in self._tasks.values() if t.ref == ref]
        return max(ts, key=lambda t: t.started) if ts else None

    def start(
        self,
        *,
        kind: str,
        ref: str,
        job: Job,
        text: str,
        profile_name: str,
        profile: Profile,
        client_factory: Callable[[Profile], DataverseClient],
        options: RunOptions,
        breakpoints: list[str] | None = None,
    ) -> Task:
        with self._lock:
            busy = self.running_for(ref)
            if busy is not None:
                return busy
            task = Task(
                id=secrets.token_hex(8),
                kind=kind,
                ref=ref,
                job_name=job.job,
                profile=profile_name,
                text_hash=text_hash(text),
                job=job,
                profile_config=profile,
                reason=options.dry_reason if options.dry_run else None,
            )
            self._tasks[task.id] = task
            self._prune()

        async def go() -> JobReport:
            with open_store(profile_name) as store:
                control = start_control(store, job.job, breakpoints or [])
                if control is not None:
                    tee_events(control, task.stats)
                    task.run_id = int(control.run_id)
                kw = {"control": control} if control is not None else {}
                async with client_factory(profile) as client:
                    try:
                        return await run_job(
                            job,
                            profile_name=profile_name,
                            profile=profile,
                            store=store,
                            client=client,
                            options=options,
                            on_event=task.event,
                            **kw,
                        )
                    finally:
                        if control is not None:
                            control.close()

        def target() -> None:
            try:
                task.report = asyncio.run(go())
                task.status = "done"
            except JobRefused as e:
                task.error = str(e)
                task.status = "refused"
            except BaseException as e:  # noqa: BLE001 - surfaced on the page
                log.warning("%s of %s failed", kind, ref, exc_info=e)
                task.error = f"{type(e).__name__}: {e}"
                task.status = "error"
            finally:
                task.finished = time.time()

        task.thread = threading.Thread(target=target, name=f"job-{task.id}", daemon=True)
        task.thread.start()
        return task

    def _prune(self) -> None:
        done = sorted((t for t in self._tasks.values() if t.done), key=lambda t: t.started)
        for t in done[: max(0, len(self._tasks) - KEEP_TASKS)]:
            self._tasks.pop(t.id, None)


def tee_events(control: Any, stats: RunStats) -> None:
    """Feed every event the control emits (engine side) to `stats` as well."""
    emit = control.emit

    def both(event: RunEvent) -> None:
        try:
            stats.feed(event)
        except Exception:  # noqa: BLE001 - the panel must never break a run
            log.debug("running stats: event not counted", exc_info=True)
        emit(event)

    control.emit = both


def control_state(profile: str | None, run_id: Any) -> str | None:
    """The run control's state in the profile store (pause / stop come from other
    requests), or None when there is none."""
    if not profile or not isinstance(run_id, int):
        return None
    try:
        with open_store(profile) as store:
            ctl = store.control_get(run_id)
    except Exception:  # noqa: BLE001 - the panel falls back to what the events say
        return None
    return str(ctl["state"]) if ctl else None


def stats_view(stats: RunStats, state: str | None, done: bool) -> dict[str, Any]:
    """The Running stats panel's numbers for an in-process task."""
    snap = stats.snapshot(state=None if done else state)
    if done and snap["live"]:
        snap = stats.snapshot(state="stopped")
    return present(snap)


def start_control(store: Any, job_name: str, breakpoints: list[str]) -> Any:
    """A run (kind job) with a `StoreRunControl`, so the page can pause, step, stop and
    follow it; None when this version's runner takes no control."""
    import inspect

    try:
        from d365tool.jobs.control import StoreRunControl
    except ImportError:  # pragma: no cover
        return None
    if "control" not in inspect.signature(run_job).parameters:
        return None
    return StoreRunControl.start(store, "job", job_name, breakpoints=breakpoints)


def summary(rep: JobReport) -> dict[str, Any]:
    totals = rep.totals()
    return {
        "totals": {k: v for k, v in totals.items() if v},
        "invalid": sum(d.invalid for d in rep.destinations),
        "failed": sum(d.failed for d in rep.destinations),
        "written": sum(d.written for d in rep.destinations),
    }


def dryrun_markdown(rep: JobReport) -> str | None:
    p = Path(rep.log_dir) / "dryrun.md"
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return None
