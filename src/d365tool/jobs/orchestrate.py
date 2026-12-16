"""Run several jobs (and flows) in dependency order (`after:`), with resume.

The ordering and bookkeeping here are pure; `run_orchestration` takes a callable that
actually runs one entry, so it can be tested without Dataverse.

Flow files (top-level `flow:`) are entries too, named by their flow name; a job's `after:`
may name a flow. Flows themselves have no `after:`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from d365tool.jobs import Job, load_job
from d365tool.jobs.execution import Command, RunControl, RunEvent, RunState, RunStopped
from d365tool.store import Store

OK = "ok"
PLANNED = "planned"
WITH_ERRORS = "completed_with_errors"
FAILED = "failed"
SKIPPED = "skipped"
DISABLED = "disabled"
RESUMED = "done earlier"
STOPPED = "stopped"

GOOD = {OK, PLANNED}
PASSING = GOOD | {DISABLED, RESUMED}


class OrchestrationError(Exception):
    pass


@dataclass
class JobEntry:
    name: str
    path: Path
    job: Job | None
    after: list[str] = field(default_factory=list)
    # A flow entry (`flow_models.Flow`); `job` is None then.
    flow: Any = None

    @property
    def kind(self) -> str:
        return "flow" if self.flow is not None else "job"

    @property
    def enabled(self) -> bool:
        item = self.flow if self.flow is not None else self.job
        return bool(getattr(item, "enabled", True))

    @property
    def node(self) -> str:
        """Run-control node id of the entry: `job:<name>` or `flow:<name>`."""
        return f"{self.kind}:{self.name}"


@dataclass
class JobOutcome:
    status: str
    run_id: int | None = None
    profile: str | None = None
    message: str = ""
    seconds: float = 0.0
    totals: dict[str, int] = field(default_factory=dict)


JobRunner = Callable[[JobEntry], Awaitable[JobOutcome]]


def discover(sources: list[Path]) -> list[Path]:
    """Expand directories to their *.yaml / *.yml files (sorted); keep files as given."""
    out: list[Path] = []
    for src in sources:
        if src.is_dir():
            found = sorted(
                p
                for p in [*src.glob("*.yaml"), *src.glob("*.yml")]
                if p.name != "d365-project.yaml"
            )
            if not found:
                raise OrchestrationError(f"{src}: no .yaml or .yml job files")
            out.extend(found)
        elif src.is_file():
            out.append(src)
        else:
            raise OrchestrationError(f"{src}: no such file or folder")
    seen: set[Path] = set()
    unique = []
    for p in out:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            unique.append(p)
    return unique


def is_flow_file(path: Path) -> bool:
    """Whether a YAML file holds a flow (top-level `flow:`, no `job:`)."""
    from d365tool.jobs.flow_models import is_flow_data
    from d365tool.jobs.io import yaml_load

    try:
        return is_flow_data(yaml_load(path.read_text(encoding="utf-8")))
    except Exception:
        return False


def load_entries(paths: list[Path]) -> list[JobEntry]:
    entries: dict[str, JobEntry] = {}
    for p in paths:
        if is_flow_file(p):
            from d365tool.jobs.flow_runner import load_flow

            try:
                flow = load_flow(p)
            except Exception as e:
                raise OrchestrationError(f"{p}: {e}") from None
            if flow.flow in entries:
                raise OrchestrationError(
                    f"two files define '{flow.flow}': {entries[flow.flow].path} and {p}"
                )
            entries[flow.flow] = JobEntry(flow.flow, p, None, [], flow=flow)
            continue
        try:
            job = load_job(p)
        except Exception as e:
            raise OrchestrationError(f"{p}: {e}") from None
        if job.job in entries:
            raise OrchestrationError(
                f"two files define job '{job.job}': {entries[job.job].path} and {p}"
            )
        entries[job.job] = JobEntry(job.job, p, job, list(job.after))
    return list(entries.values())


def order(entries: list[JobEntry]) -> list[JobEntry]:
    """Topological order (stable: file order breaks ties). Rejects unknown names and cycles."""
    by_name = {e.name: e for e in entries}
    for e in entries:
        for dep in e.after:
            if dep not in by_name:
                raise OrchestrationError(
                    f"job '{e.name}' runs after '{dep}', which is not among the jobs given"
                )
    done: list[JobEntry] = []
    state: dict[str, int] = {}

    def visit(e: JobEntry, trail: list[str]) -> None:
        if state.get(e.name) == 2:
            return
        if state.get(e.name) == 1:
            cycle = " -> ".join([*trail[trail.index(e.name) :], e.name])
            raise OrchestrationError(f"dependency cycle: {cycle}")
        state[e.name] = 1
        for dep in e.after:
            visit(by_name[dep], [*trail, e.name])
        state[e.name] = 2
        done.append(e)

    for e in entries:
        visit(e, [])
    return done


async def run_orchestration(
    entries: list[JobEntry],
    run_one: JobRunner,
    *,
    continue_on_error: bool = False,
    already_done: set[str] | None = None,
    on_update: Callable[[dict[str, JobOutcome]], None] | None = None,
    prior: dict[str, JobOutcome] | None = None,
    control: RunControl | None = None,
) -> dict[str, JobOutcome]:
    """Run jobs in order. A job whose dependency did not pass is skipped; without
    `continue_on_error` the first failure skips everything after it.

    `control` (see `jobs.execution`) pauses or stops the whole run-all: it is gated before
    each job (node `job:<name>`) and gets node_started / node_finished / node_skipped
    events. After a stop the remaining jobs are recorded as skipped ("stopped"), so a
    later `--resume` of the orchestration runs them. Pass the same control to `run_one`'s
    `run_job(control=...)` calls to pause inside a job too."""
    results: dict[str, JobOutcome] = dict(prior or {})
    already_done = already_done or set()
    halted = False
    stopped = False
    for e in order(entries):
        if control is not None and not stopped and e.name not in already_done:
            try:
                await control.gate(e.node)
            except RunStopped:
                stopped = True
        if stopped:
            results[e.name] = JobOutcome(SKIPPED, message=STOPPED)
            if on_update:
                on_update(results)
            continue
        if e.name in already_done:
            results[e.name] = JobOutcome(RESUMED, **_keep(results.get(e.name)))
            continue
        if not e.enabled:
            results[e.name] = JobOutcome(DISABLED, message="enabled: false")
            continue
        blocked = [d for d in e.after if results.get(d, JobOutcome(SKIPPED)).status not in PASSING]
        if halted or blocked:
            why = f"after {', '.join(blocked)} did not pass" if blocked else "an earlier job failed"
            results[e.name] = JobOutcome(SKIPPED, message=why)
        else:
            start = time.monotonic()
            _emit(control, "node_started", e.node)
            try:
                out = await run_one(e)
            except Exception as ex:
                out = JobOutcome(FAILED, message=str(ex))
            out.seconds = time.monotonic() - start
            results[e.name] = out
            kind = "node_finished" if out.status in GOOD | {WITH_ERRORS} else "node_failed"
            _emit(control, kind, e.node, status=out.status, run_id=out.run_id, message=out.message)
            if out.status not in GOOD and not continue_on_error:
                halted = True
        if on_update:
            on_update(results)
    return results


def _emit(control: RunControl | None, kind: str, node: str, **data: Any) -> None:
    if control is not None:
        msg = data.pop("message", None) or None
        control.emit(
            RunEvent(run_id=control.run_id, kind=kind, node=node, message=msg, data=data)  # type: ignore[arg-type]
        )


def _keep(prev: JobOutcome | None) -> dict[str, Any]:
    return {"run_id": prev.run_id, "profile": prev.profile} if prev else {}


def overall(results: dict[str, JobOutcome]) -> tuple[str, int]:
    """Orchestration status and process exit code: 0 ok, 2 finished with row errors, 1 failed."""
    statuses = [r.status for r in results.values()]
    stopped = any(
        r.status == STOPPED or (r.status == SKIPPED and r.message == STOPPED)
        for r in results.values()
    )
    if stopped and FAILED not in statuses:
        return STOPPED, 1
    if any(s in (FAILED, SKIPPED, STOPPED) for s in statuses):
        return "failed", 1
    if WITH_ERRORS in statuses:
        return WITH_ERRORS, 2
    return ("planned" if statuses and all(s == PLANNED for s in statuses) else OK), 0


# Persistence in the `runs` table (kind "orchestration"; detail holds a JSON snapshot).


def detail_json(
    paths: list[Path], results: dict[str, JobOutcome], dry_run: bool, env: str | None = None
) -> str:
    d: dict[str, Any] = {
        "jobs": [str(p.resolve()) for p in paths],
        "dry_run": dry_run,
        "results": {n: asdict(o) for n, o in results.items()},
    }
    if env:
        d["env"] = env
    return json.dumps(d)


def save_progress(store: Store, orch_id: int, detail: str) -> None:
    with store.tx() as c:
        c.execute("UPDATE runs SET detail=? WHERE id=?", (detail, orch_id))


def load_orchestration(store: Store, orch_id: int) -> tuple[list[Path], dict[str, JobOutcome]]:
    row = store.get_run(orch_id)
    if row is None or row["kind"] != "orchestration":
        raise OrchestrationError(f"no orchestration run {orch_id} in this profile's store")
    try:
        d = json.loads(row["detail"] or "{}")
    except ValueError:
        d = {}
    results = {n: JobOutcome(**o) for n, o in d.get("results", {}).items()}
    return [Path(p) for p in d.get("jobs", [])], results


def orchestration_detail(store: Store, orch_id: int) -> dict[str, Any]:
    """The saved snapshot of an orchestration run (`jobs`, `dry_run`, `env`, `results`)."""
    row = store.get_run(orch_id)
    try:
        return json.loads(row["detail"] or "{}") if row is not None else {}
    except ValueError:
        return {}


def completed_names(results: dict[str, JobOutcome]) -> set[str]:
    return {n for n, o in results.items() if o.status in (OK, RESUMED)}


FINAL_STATE = {
    OK: RunState.SUCCEEDED,
    PLANNED: RunState.SUCCEEDED,
    WITH_ERRORS: RunState.SUCCEEDED,
    STOPPED: RunState.STOPPED,
}


class EntryControl:
    """The control a job inside a run-all sees: gates, events and checkpoints of the job go
    to the orchestration's run, prefixed with the entry's node (`job:load/source:people`),
    so pausing or stopping the orchestration reaches into the job. The job gets a job run
    of its own (its id arrives in the `run_started` event); it is checkpointed under the
    entry's node so a resumed orchestration can continue that job run.

    `persist=False` (the dry-run pass before a real run) keeps checkpoints in memory, so a
    later resume never mistakes planned work for done work."""

    def __init__(self, parent: RunControl, node: str, *, persist: bool = True):
        self.parent = parent
        self.node = node
        self.prefix = node + "/"
        self.persist = persist
        self.run_id = parent.run_id
        self.job_run_id: int | None = None
        self._mem: dict[str, dict[str, Any]] = {}

    @property
    def state(self) -> RunState:
        return self.parent.state

    async def gate(self, node: str) -> None:
        await self.parent.gate(self.prefix + node)

    def emit(self, event: RunEvent) -> None:
        if event.kind in ("run_started", "run_resumed"):
            if isinstance(event.run_id, int) and event.run_id > 0:
                self.job_run_id = event.run_id
                if self.persist:
                    self.parent.checkpoint(self.node, {"run_id": event.run_id, "dry_run": False})
            return
        if event.kind == "run_finished":
            return
        node = self.prefix + event.node if event.node else self.node
        data = dict(event.data)
        if self.job_run_id is not None:
            data.setdefault("job_run_id", self.job_run_id)
        self.parent.emit(
            event.model_copy(update={"run_id": self.parent.run_id, "node": node, "data": data})
        )

    def checkpoint(self, key: str, data: dict[str, Any]) -> None:
        if self.persist:
            self.parent.checkpoint(self.prefix + key, data)
        else:
            self._mem[key] = dict(data)

    def get_checkpoint(self, key: str) -> dict[str, Any] | None:
        if self.persist:
            return self.parent.get_checkpoint(self.prefix + key)
        cp = self._mem.get(key)
        return dict(cp) if cp is not None else None

    def command(self, cmd: Command) -> None:
        self.parent.command(cmd)

    def set_breakpoints(self, nodes: Iterable[str]) -> None:
        del nodes  # breakpoints belong to the orchestration's run
