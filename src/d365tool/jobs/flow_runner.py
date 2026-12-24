"""Run a control flow (see `flow_models`) under a `RunControl`.

Order: inside each task list, tasks run one at a time in an order that respects
precedence; a task whose constraints don't hold is skipped (and so are the tasks waiting
for its success). `parallel` runs its tasks at the same time. A failure fails the
container unless the task has `continue_on_error` or a sibling handles it (a constraint
`on: failure` / `on: completion` naming it); handlers (`on_error`, `on_success`,
`on_finish`) of a task or of the flow run after it, with `error_task` / `error_message`
set. `retry` repeats a failed attempt; `timeout` stops an attempt.

Run control: `gate("task:<path>")` before each task and each loop iteration. Paths use
"/" between containers and "[i]" for iterations (`each_file[3]/import`); breakpoints on a
task inside a loop use the path without indexes and hold at every iteration, a breakpoint on
`task:each_file[3]` holds that iteration. Events and checkpoints use the full path.

Resume: a task that succeeded is checkpointed under its node id with the flow vars after
it; a loop stores its item list (`loop:<path>`) and checkpoints each finished iteration.
Running the flow again with the same run control (`--resume RUN_ID`) skips done tasks and
iterations (restoring vars) and starts at the first unfinished one; failed tasks run again.
Handlers are not checkpointed.

Job tasks: the job gets a child control whose node ids, events and checkpoints are those of
the job prefixed with the task's node (`task:each_file[3]/import/source:people`), so pause,
stop and breakpoints reach into the job. On resume, a job task that was interrupted mid-run
continues that job run (`resume_from`) when the job runner supports it, else reruns.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
import shutil
import socket
import sqlite3
import tempfile
import time
import traceback
import zipfile
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pydantic import BaseModel, Field

from d365tool import trace, writeguard
from d365tool.asyncutil import finish
from d365tool.config import ConfigError
from d365tool.connectors.storage import (
    StorageContext,
    StorageError,
    download_to,
    is_remote,
    open_location,
)
from d365tool.jobs.execution import (
    Command,
    LocalRunControl,
    RunControl,
    RunEvent,
    RunState,
    RunStopped,
)
from d365tool.jobs.flow_expr import FlowExpressionError, condition, evaluate, render, render_value
from d365tool.jobs.flow_models import (
    SYSTEM_VARS,
    Environment,
    FailTask,
    FileTask,
    Flow,
    ForeachTask,
    ForTask,
    HttpTask,
    IfTask,
    JobTask,
    MailTask,
    ParallelTask,
    ProcessTask,
    ScriptTask,
    SequenceTask,
    SetTask,
    SqlTask,
    SucceedTask,
    TaskBase,
    WaitTask,
    coerce,
)
from d365tool.jobs.flow_validate import dependencies, order
from d365tool.jobs.journal import Journal
from d365tool.jobs.runstats import ProgressThrottle
from d365tool.oscompat import FileLock, atomic_write_text, safe_name

MAX_CAPTURE = 1_000_000
INDEX_RE = re.compile(r"\[\d+\]")


class FlowError(Exception):
    """The flow can't start (bad params, environment file, ...)."""


class FlowLocked(FlowError):
    """Another real run of the same flow (file, profile, environment and vars) holds the
    flow lock."""


class TaskFailed(Exception):
    pass


class _EndFlow(Exception):
    """A `succeed` task ends the flow."""


def generic(path: str) -> str:
    """A path without loop indexes (`a[3]/b` -> `a/b`)."""
    return INDEX_RE.sub("", path)


def node_of(path: str) -> str:
    return f"task:{path}"


# Jobs


@dataclass
class JobRequest:
    path: Path
    task: JobTask
    vars: dict[str, Any]
    profile: str | None
    dry_run: bool
    control: RunControl
    log_root: Path | None
    resume_from: int | None = None
    on_event: Callable[[str], None] | None = None
    # Write only local files (`d365 flow run --local-only`); see `RunOptions.local_only`.
    local_only: bool = False
    # Write exactly what this job dry run reviewed (`RunOptions.apply_dry_run`).
    apply_dry_run: int | None = None
    # In a flow dry run, the dry-run copies earlier tasks made: real file's `path_key` ->
    # {"copy", "task"} (`RunOptions.dry_run_inputs`).
    dry_run_inputs: dict[str, dict[str, str]] | None = None


@dataclass
class JobResult:
    status: str
    run_id: int | None = None
    errors: list[str] = field(default_factory=list)
    rows_read: int = 0
    rows_written: int = 0
    rows_failed: int = 0
    log_dir: str | None = None
    # The job ran dry, and why ("read_only": it would have written to a read-only profile).
    dry_run: bool = False
    dry_reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "planned")


JobLauncher = Callable[[JobRequest], Awaitable[JobResult]]


class PrefixedControl:
    """The control a job inside a flow sees: node ids, events and checkpoints of the job
    prefixed with the task's node id, all on the flow's run."""

    def __init__(
        self,
        parent: RunControl,
        prefix: str,
        on_job_run: Callable[[int], None] | None = None,
    ):
        self.parent = parent
        self.prefix = prefix
        self.on_job_run = on_job_run
        self.run_id = parent.run_id
        self.job_run_id: int | None = None
        self.job_profile: str | None = None

    @property
    def state(self) -> RunState:
        return self.parent.state

    async def gate(self, node: str) -> None:
        # Index-free, like the flow's own task gates: a breakpoint set on a job node in the
        # designer holds in every loop iteration.
        await self.parent.gate(generic(self.prefix) + node)

    def emit(self, event: RunEvent) -> None:
        if event.kind in ("run_started", "run_resumed"):
            if isinstance(event.run_id, int) and event.run_id > 0:
                self.job_run_id = event.run_id
                data = {"job_run_id": event.run_id, "job_profile": self.job_profile}
                self.parent.emit(
                    RunEvent(
                        run_id=self.parent.run_id,
                        kind="node_started",
                        node=self.prefix.rstrip("/"),
                        message=f"job run {event.run_id}",
                        data=data,
                    )
                )
                if self.on_job_run is not None:
                    self.on_job_run(event.run_id)
            return
        if event.kind == "run_finished":
            return
        node = self.prefix + event.node if event.node else self.prefix.rstrip("/")
        data = dict(event.data)
        if self.job_run_id is not None:
            data.setdefault("job_run_id", self.job_run_id)
        if self.job_profile:
            data.setdefault("job_profile", self.job_profile)
        self.parent.emit(
            event.model_copy(update={"run_id": self.parent.run_id, "node": node, "data": data})
        )

    def checkpoint(self, key: str, data: dict[str, Any]) -> None:
        self.parent.checkpoint(self.prefix + key, data)

    def get_checkpoint(self, key: str) -> dict[str, Any] | None:
        return self.parent.get_checkpoint(self.prefix + key)

    def command(self, cmd: Command) -> None:
        self.parent.command(cmd)

    def set_breakpoints(self, nodes: Iterable[str]) -> None:
        del nodes  # breakpoints belong to the flow's run


def _accepts(fn: Any, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def default_launcher(
    client_factory: Callable[[Any], Any] | None = None, profile_override: str | None = None
) -> JobLauncher:
    """Run job tasks with the configured profiles (the job's own, the task's or the flow's)."""

    async def launch(req: JobRequest) -> JobResult:
        from d365tool.config import get_profile
        from d365tool.jobs import load_job
        from d365tool.jobs import runner as jr
        from d365tool.jobs.validate import PLACEHOLDER_PROFILE
        from d365tool.query_runner import make_client
        from d365tool.store import open_store

        job = load_job(req.path)
        name = profile_override or req.task.profile
        jp = (job.profile or "").strip()
        if not name and jp and jp != PLACEHOLDER_PROFILE:
            name = jp
        name = name or req.profile
        try:
            pname, prof = get_profile(name)
        except ConfigError as e:
            raise TaskFailed(f"job {job.job}: {e}") from None
        if isinstance(req.control, PrefixedControl):
            req.control.job_profile = pname
        opts = jr.RunOptions(
            dry_run=req.dry_run,
            vars=req.vars,
            base_dir=req.path.parent,
            log_root=req.log_root,
        )
        if req.local_only:
            opts.local_only = True
        if req.apply_dry_run is not None:
            opts.apply_dry_run = req.apply_dry_run
        if req.dry_run and req.dry_run_inputs is not None:
            from d365tool.jobs.files import DryRunInput

            opts.dry_run_inputs = {
                k: DryRunInput(copy=v["copy"], task=v["task"])
                for k, v in req.dry_run_inputs.items()
            }
        try:
            jr.preflight(job, pname, prof, opts)
        except jr.JobRefused as e:
            raise TaskFailed(f"job {job.job} refused: {e}") from None
        factory = client_factory or make_client
        kw: dict[str, Any] = {}
        with open_store(pname) as store:
            if req.apply_dry_run is not None:
                from d365tool.jobs.reviewed import nothing_reviewed

                if nothing_reviewed(store, req.apply_dry_run):
                    return JobResult(status="ok")
            async with factory(prof) as client:
                args: dict[str, Any] = dict(
                    profile_name=pname,
                    profile=prof,
                    store=store,
                    client=client,
                    options=opts,
                    on_event=req.on_event,
                )
                if _accepts(jr.run_job, "control"):
                    kw["control"] = req.control
                    if req.resume_from is not None and _accepts(jr.run_job, "resume_from"):
                        kw["resume_from"] = req.resume_from
                    run = jr.run_job(job, **args, **kw)
                elif _accepts(jr.JobRunner, "control"):
                    kw["control"] = req.control
                    if req.resume_from is not None and _accepts(jr.JobRunner, "resume_from"):
                        kw["resume_from"] = req.resume_from
                    run = jr.JobRunner(job, **args, **kw).run()
                else:
                    run = jr.run_job(job, **args)
                try:
                    rep = await run
                except jr.JobRefused as e:
                    raise TaskFailed(f"job {job.job} refused: {e}") from None
        read = sum(int(s.get("rows", 0) or 0) for s in rep.sources.values())
        return JobResult(
            status=rep.status,
            run_id=rep.run_id,
            errors=list(rep.errors),
            rows_read=read,
            rows_written=sum(d.written for d in rep.destinations),
            rows_failed=sum(d.failed for d in rep.destinations),
            log_dir=rep.log_dir,
            dry_run=bool(getattr(rep, "dry_run", req.dry_run)),
            dry_reason=getattr(rep, "dry_reason", None),
        )

    launch.profile_override = profile_override  # type: ignore[attr-defined]
    return launch


# Side effects, replaceable in tests


class FlowServices:
    """What tasks touch outside the process: files, mail, databases, web APIs and
    programs. Tests replace methods (or `http_transport`) to keep everything local."""

    def __init__(self, base_dir: Path, storage: StorageContext | None = None):
        self.base_dir = base_dir
        self.storage = storage or StorageContext(base_dir=base_dir)
        self.http_transport: Any = None

    def connection_kind(self, name: str) -> str:
        from d365tool.config import get_data_connection

        return get_data_connection(name).kind.value

    def send_mail(self, connection: str, message: Any) -> None:
        from d365tool.connectors import email

        s = email.smtp_settings(connection)
        if not s.sender:
            raise TaskFailed(f"smtp connection '{connection}' has no from_address")
        problems = email.send(s, s.sender, [message])
        if problems[0]:
            raise TaskFailed(f"mail not sent: {problems[0]}")

    def run_sql(
        self, kind: str, connection: str, query: str, params: list[Any]
    ) -> tuple[list[str], list[list[Any]], int]:
        """(columns, rows, affected row count) for one statement, committed."""
        if kind == "sqlserver":
            from d365tool.connectors import sqlserver

            cfg = SimpleNamespace(
                connection=connection, auth="connection_string", user=None, password=None,
                timeout=30,
            )  # fmt: skip
            conn = sqlserver.connect(cfg)
        else:
            from d365tool.connectors import sqldb

            cfg = SimpleNamespace(
                type=kind, connection=connection, host=None, port=None, database=None,
                user=None, password=None, timeout=30,
            )  # fmt: skip
            conn = sqldb.connect(cfg)
        try:
            cur = conn.cursor()
            if params:
                if kind == "sqlserver":
                    cur.execute(query, *params)
                else:
                    cur.execute(query, params)
            else:
                cur.execute(query)
            cols: list[str] = []
            rows: list[list[Any]] = []
            if cur.description is not None:
                cols = [d[0] for d in cur.description]
                rows = [list(r) for r in cur.fetchall()]
            count = int(getattr(cur, "rowcount", -1) or 0)
            conn.commit()
            return cols, rows, count
        finally:
            conn.close()

    async def http(
        self, method: str, url: str, headers: dict[str, str], content: Any, json_body: Any,
        connection: str | None, timeout: float,
    ) -> tuple[int, str, Any]:  # fmt: skip
        """(status, text, parsed JSON or None)."""
        import httpx

        from d365tool.connectors import http as httpconn

        full, hdrs = httpconn.resolve_target(url, headers, connection)
        auth = httpconn.connection_auth(connection, url)
        async with httpx.AsyncClient(timeout=timeout, transport=self.http_transport) as client:
            h = dict(hdrs)
            params: dict[str, Any] = {}
            await httpconn.apply_auth(client, auth, httpconn.TokenCache(), h, params)
            kw: dict[str, Any] = {"headers": h}
            if params:
                kw["params"] = params
            if json_body is not None:
                kw["json"] = json_body
            elif content is not None:
                kw["content"] = content
            resp = await client.request(method, full, **kw)
        try:
            parsed = resp.json()
        except ValueError:
            parsed = None
        return resp.status_code, resp.text, parsed

    async def run_process(
        self,
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
        should_stop: Callable[[], bool],
    ) -> tuple[int, str, str]:
        """(exit code, stdout, stderr); the program is killed when `should_stop()`."""
        from d365tool.oscompat import merge_env, no_window_flags

        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=merge_env(dict(os.environ), env),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=no_window_flags(),
        )
        comm = asyncio.ensure_future(proc.communicate())
        try:
            while not comm.done():
                await asyncio.wait({comm}, timeout=0.2)
                if not comm.done() and should_stop():
                    proc.kill()
                    await comm
                    raise RunStopped("process")
            out, err = comm.result()
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                try:
                    await proc.wait()
                except Exception:  # noqa: BLE001 - best effort after kill
                    pass
            raise
        return (
            int(proc.returncode or 0),
            out[:MAX_CAPTURE].decode("utf-8", errors="replace"),
            err[:MAX_CAPTURE].decode("utf-8", errors="replace"),
        )


# Report


class TaskRecord(BaseModel):
    path: str
    type: str
    status: str = "pending"  # succeeded / failed / skipped / disabled / done earlier / stopped
    message: str = ""
    started_at: float | None = None
    finished_at: float | None = None
    attempts: int = 0
    job_runs: list[int] = Field(default_factory=list)


class FlowReport(BaseModel):
    flow: str
    run_id: int | str
    status: str = "running"  # succeeded / failed / stopped / interrupted
    dry_run: bool = False
    local_only: bool = False
    env: str | None = None
    resumed: bool = False
    started_at: float = Field(default_factory=time.time)
    finished_at: float | None = None
    tasks: dict[str, TaskRecord] = Field(default_factory=dict)
    vars: dict[str, Any] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)
    log_dir: str | None = None
    # A run asked for as a real one that ran dry, and why ("read_only").
    dry_reason: str | None = None
    warnings: list[str] = Field(default_factory=list)
    # The review workbook of the job tasks' change files (`jobs.review`).
    review_file: str | None = None
    # The flow dry run whose job tasks' reviewed plans this run wrote.
    applied_from: int | None = None
    # Job task sources that read a dry-run copy an earlier task made ("task <path>: <note>").
    dry_run_inputs: list[str] = Field(default_factory=list)
    # The job runs of the job tasks, in the order they ran: {"task", "run_id", "log_dir"}
    # (a revert undoes them in reverse order).
    job_logs: list[dict[str, Any]] = Field(default_factory=list)
    # Whether the run can be reverted (`revert.status`): {"available", "reason",
    # "reverted_by"}.
    revert: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.status == "succeeded"


@dataclass
class FlowOptions:
    dry_run: bool = False
    # Every job task writes only local files (`d365 flow run --local-only`).
    local_only: bool = False
    # Why a run asked for as a real one is a dry run ("read_only": a job task writes to an
    # environment that doesn't allow writes).
    dry_reason: str | None = None
    env: str | None = None
    vars: dict[str, Any] = field(default_factory=dict)
    base_dir: Path | None = None
    log_root: Path | None = None
    # Profile for job tasks that don't name one (overrides the flow's `profile:`).
    profile: str | None = None
    environment: Environment | None = None
    # Apply this flow dry run: each job task writes what its job's dry run in it reviewed
    # (`apply_runs`: task path -> that job dry run; filled by `execute_flow`).
    apply_dry_run: int | None = None
    apply_runs: dict[str, int] = field(default_factory=dict)
    # Hours the flow dry run can be applied after it finished.
    apply_max_age: float | None = None


def load_environment(base_dir: Path, env: str) -> Environment:
    """`environments/<env>.yaml` in the flow's folder (or a parent up to 3 levels)."""
    from d365tool.jobs.io import yaml_load

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", env):
        raise FlowError(f"environment name '{env}': letters, digits, '.', '_' and '-'")
    for d in [base_dir, *list(base_dir.parents)[:3]]:
        for suffix in (".yaml", ".yml"):
            p = d / "environments" / f"{env}{suffix}"
            if p.is_file():
                try:
                    data = yaml_load(p.read_text(encoding="utf-8")) or {}
                    return Environment.model_validate(data)
                except Exception as e:
                    raise FlowError(f"{p}: {e}") from None
    raise FlowError(f"no environments/{env}.yaml next to the flow")


def initial_values(flow: Flow, opts: FlowOptions, run_id: Any) -> dict[str, Any]:
    """Params (defaults, then the environment, then --var) and vars (defaults, --var)."""
    env_vals = opts.environment.values_for(flow.flow) if opts.environment else {}
    unknown = [k for k in opts.vars if k not in flow.params and k not in flow.vars]
    if unknown:
        raise FlowError(f"--var {', '.join(unknown)}: not a param or var of this flow")
    values: dict[str, Any] = {
        "flow_name": flow.flow,
        "run_id": run_id,
        "env": opts.env or "",
        "dry_run": opts.dry_run,
        "error_task": "",
        "error_message": "",
    }
    for k, spec in flow.params.items():
        v = opts.vars.get(k, env_vals.get(k, spec.default))
        if v is None and spec.required:
            raise FlowError(f"param '{k}' needs a value (environment file or --var)")
        try:
            values[k] = coerce(v, spec.type)
        except (TypeError, ValueError) as e:
            raise FlowError(f"param '{k}': {e}") from None
    for k, spec in flow.vars.items():
        try:
            values[k] = coerce(opts.vars.get(k, spec.default), spec.type)
        except (TypeError, ValueError) as e:
            raise FlowError(f"var '{k}': {e}") from None
    return values


# Runner


class FlowRunner:
    def __init__(
        self,
        flow: Flow,
        *,
        control: RunControl,
        options: FlowOptions | None = None,
        launcher: JobLauncher | None = None,
        services: FlowServices | None = None,
        on_event: Callable[[str], None] | None = None,
    ):
        self.flow = flow
        self.control = control
        self.opts = options or FlowOptions()
        self.base_dir = (self.opts.base_dir or Path.cwd()).resolve()
        self.launcher = launcher or default_launcher(profile_override=None)
        self.services = services or FlowServices(self.base_dir)
        self.on_event = on_event
        self.values: dict[str, Any] = {}
        self.report = FlowReport(
            flow=flow.flow,
            run_id=control.run_id,
            dry_run=self.opts.dry_run,
            local_only=self.opts.local_only,
            env=self.opts.env,
            dry_reason=self.opts.dry_reason if self.opts.dry_run else None,
            applied_from=self.opts.apply_dry_run,
        )
        # (task path, job run folder) of every job task run, for the review workbook.
        self._job_runs: list[tuple[str, str]] = []
        # A flow dry run: the dry-run copies job tasks made so far, by the real file's
        # `files.path_key` ({"copy", "task"}); later job tasks read them instead.
        self._dry_inputs: dict[str, dict[str, str]] = {}
        self._log_fh: Any = None
        self.journal: Journal | None = None
        self.run_dir: Path | None = None
        self._report_at = 0.0
        self._var_types = {k: s.type for k, s in flow.vars.items()}
        self._throttle = ProgressThrottle()

    # plumbing

    def log(self, msg: str) -> None:
        if self._log_fh:
            self._log_fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")
            self._log_fh.flush()
        if self.on_event:
            self.on_event(msg)

    def emit(self, kind: str, node: str | None = None, **kw: Any) -> None:
        ev = RunEvent(run_id=self.control.run_id, kind=kind, node=node, **kw)
        self.control.emit(ev)
        if self.journal is not None:
            self.journal.event(ev)

    def request_stop(self, reason: str) -> None:
        """Stop at the next gate (as `d365 runs stop` does), e.g. on SIGTERM."""
        self.log(f"stop requested ({reason}); stopping at the next task")
        if self.journal is not None:
            self.journal.note("stop_requested", reason=reason)
        self.control.command("stop")

    def folder(self) -> Path:
        """The run folder: `<logs>/flows/<flow>/<run id>`."""
        safe = re.sub(r"[^\w.-]+", "_", self.flow.flow)
        root = (self.opts.log_root or Path("logs")).resolve()
        return root / "flows" / safe / str(self.control.run_id)

    def _tasks_progress(self) -> dict[str, Any]:
        """The flow's part of progress.json: top-level task counts and what runs now."""
        tasks = self.report.tasks
        top = [t.name for t in order(self.flow.tasks)]
        status = {n: tasks[n].status for n in top if n in tasks}
        done = sum(1 for v in status.values() if v in ("succeeded", "done earlier"))
        failed = sum(1 for v in status.values() if v == "failed")
        skipped = sum(1 for v in status.values() if v in ("skipped", "disabled"))
        return {
            "kind": "flow",
            "tasks": {
                "total": len(top),
                "done": done,
                "failed": failed,
                "skipped": skipped,
                "pending": len(top)
                - done
                - failed
                - skipped
                - sum(1 for v in status.values() if v in ("running", "stopped")),
                "running": [p for p, r in tasks.items() if r.status == "running"],
            },
        }

    def write_report(self, force: bool = False) -> None:
        """report.json as it stands (status "running" until the flow ends); between tasks of
        a loop at most twice a second."""
        if self.run_dir is None:
            return
        now = time.monotonic()
        if not force and now - self._report_at < 0.5:
            return
        self._report_at = now
        self.report.vars = self.snapshot()
        try:
            atomic_write_text(self.run_dir / "report.json", self.report.model_dump_json(indent=2))
        except (OSError, ValueError) as e:
            self.log(f"warning: could not write report.json: {e}")

    def _iterations(self, node: str, i: int, total: int | None, *, last: bool = False) -> None:
        """Loop progress (iterations, not rows), at most a few per second."""
        if self._throttle.due(node, force=last or i == 0):
            self.emit("node_progress", node, rows=i, total=total, data={"unit": "iterations"})

    def snapshot(self) -> dict[str, Any]:
        skip = set(self.flow.params) | set(SYSTEM_VARS)
        return {k: v for k, v in self.values.items() if k not in skip}

    def done(self) -> dict[str, Any]:
        """The checkpoint of a task (or loop iteration) that succeeded."""
        out: dict[str, Any] = {"status": "succeeded", "vars": self.snapshot()}
        if self._dry_inputs:
            out["dry_inputs"] = {k: dict(v) for k, v in self._dry_inputs.items()}
        return out

    def restore(self, cp: dict[str, Any] | None) -> None:
        if cp and isinstance(cp.get("vars"), dict):
            self.values.update(cp["vars"])
        # A resumed flow dry run: the dry-run copies of the tasks done before.
        if cp and self.opts.dry_run and isinstance(cp.get("dry_inputs"), dict):
            for k, v in cp["dry_inputs"].items():
                if isinstance(v, dict) and v.get("copy") and v.get("task"):
                    self._dry_inputs[k] = {"copy": str(v["copy"]), "task": str(v["task"])}

    def set_var(self, name: str, value: Any) -> None:
        typ = self._var_types.get(name, "any")
        try:
            self.values[name] = coerce(value, typ)
        except (TypeError, ValueError) as e:
            raise TaskFailed(f"var {name} ({typ}): {e}") from None

    def text(self, v: str | None) -> str:
        return render(v or "", self.values)

    def record(self, path: str, t: TaskBase) -> TaskRecord:
        rec = self.report.tasks.get(path)
        if rec is None:
            rec = self.report.tasks[path] = TaskRecord(path=path, type=t.type)
        return rec

    @property
    def stop_requested(self) -> bool:
        return self.control.state in (RunState.STOPPING, RunState.STOPPED)

    # entry

    async def run(self) -> FlowReport:
        flow, rep = self.flow, self.report
        run_dir = self.run_dir = self.folder()
        run_dir.mkdir(parents=True, exist_ok=True)
        rep.log_dir = str(run_dir)
        self._log_fh = (run_dir / "flow.log").open("a", encoding="utf-8")
        self.journal = Journal(
            run_dir,
            self.control.run_id,  # type: ignore[arg-type]
            job=flow.flow,
            profile=self.opts.profile or flow.profile or "",
            log=self.log,
        )
        self.journal.extra = self._tasks_progress
        try:
            with trace.use(self.journal):
                return await self._run()
        except Exception as e:
            if rep.status == "running":
                rep.status = "failed"
            self.log(f"error: {type(e).__name__}: {e}")
            self.journal.error("flow", e)
            raise
        except BaseException as e:
            # Cancelled or the process is going down: leave the run resumable.
            rep.status = "interrupted"
            self.log(f"interrupted ({type(e).__name__})")
            self.journal.note("interrupted", error=type(e).__name__)
            raise
        finally:
            rep.finished_at = time.time()
            rep.revert = _revert_field(rep)
            try:
                self._review(run_dir)
            except Exception as e:  # noqa: BLE001 - the flow's outcome doesn't depend on it
                self.log(f"warning: could not write the review workbook: {e}")
            try:
                self.write_report(force=True)
            finally:
                journal, self.journal = self.journal, None
                if journal is not None:
                    journal.close(rep.status)
                self._log_fh.close()
                self._log_fh = None
                await finish(asyncio.to_thread(self.services.storage.close))

    async def _run(self) -> FlowReport:
        flow, rep = self.flow, self.report
        self.values = initial_values(flow, self.opts, self.control.run_id)
        started = self.control.get_checkpoint("flow")
        rep.resumed = started is not None
        if started is None:
            self.control.checkpoint("flow", {"started_at": rep.started_at, "env": self.opts.env})
        self.emit(
            "run_resumed" if rep.resumed else "run_started",
            data={
                "flow": flow.flow,
                "dry_run": self.opts.dry_run,
                "dry_reason": self.report.dry_reason,
                "env": self.opts.env,
                "local_only": self.opts.local_only,
                "nodes": [node_of(t.name) for t in order(flow.tasks)],
            },
        )
        self.log(
            f"{'dry run' if self.opts.dry_run else 'run'} {self.control.run_id} of flow "
            f"{flow.flow}"
            + (f" (environment {self.opts.env})" if self.opts.env else "")
            + (" (local only: job tasks write only local files)" if self.opts.local_only else "")
            + (" (resumed)" if rep.resumed else "")
            + (
                " (an environment it writes to is read-only, so it runs as a dry run; nothing "
                "is written)"
                if rep.dry_reason == "read_only"
                else ""
            )
        )
        self.write_report(force=True)
        status = "succeeded"
        try:
            ok = await self.run_list(flow.tasks, "", ckpt=True)
            status = "succeeded" if ok else "failed"
        except RunStopped as e:
            status = "stopped"
            self.log(f"stopped at {e}")
        except _EndFlow as e:
            self.log(f"ended by {e}")
        except TaskFailed as e:
            status = "failed"
            rep.errors.append(str(e))
        if status != "stopped":
            status = await self._flow_handlers(status)
        rep.status = status
        self.log(f"finished: {status}")
        self.emit("run_finished", message=status, data={"status": status})
        return rep

    def _review(self, run_dir: Path) -> None:
        """One review workbook of every job task's change files, for a dry run (or a run in
        which a job ran dry because its environment is read-only)."""
        from d365tool.jobs.review import REVIEW_FILE, write_flow_review

        jobs: list[tuple[str, dict[str, Any]]] = []
        for path, log_dir in self._job_runs:
            try:
                data = json.loads((Path(log_dir) / "report.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("change_files"):
                jobs.append((path, data))
        dry = self.report.dry_run or any(d.get("dry_reason") for _, d in jobs)
        if not jobs or not dry:
            return
        out = run_dir / REVIEW_FILE
        about = {**self.report.model_dump(mode="json"), "description": self.flow.description}
        write_flow_review(about, jobs, out)
        self.report.review_file = str(out)
        self.log(f"review workbook {out}")

    async def _flow_handlers(self, status: str) -> str:
        if status == "failed":
            failed = [p for p, r in self.report.tasks.items() if r.status == "failed"]
            self.values["error_task"] = failed[-1] if failed else ""
            self.values["error_message"] = (
                self.report.tasks[failed[-1]].message if failed else "; ".join(self.report.errors)
            )
        lists = [("on_error", status == "failed"), ("on_success", status == "succeeded")]
        lists.append(("on_finish", True))
        for h, when in lists:
            tasks = getattr(self.flow, h)
            if not when or not tasks:
                continue
            try:
                ok = await self.run_list(tasks, f"{h}/", ckpt=False)
            except RunStopped:
                return "stopped"
            except _EndFlow:
                ok = True
            if not ok:
                self.report.errors.append(f"{h} handler failed")
                status = "failed"
        return status

    # task lists

    def precedence(self, t: TaskBase, deps: list[tuple[str, str, str | None]],
                   states: dict[str, str]) -> tuple[bool, str]:  # fmt: skip
        if not deps:
            return True, ""
        results: list[bool] = []
        why: list[str] = []
        for pred, on, when in deps:
            st = states.get(pred, "skipped")
            if st == "disabled":
                st = "succeeded"
            if on == "success":
                hit = st == "succeeded"
            elif on == "failure":
                hit = st == "failed"
            else:
                hit = st in ("succeeded", "failed")
            if hit and when:
                try:
                    hit = condition(when, self.values)
                except FlowExpressionError as e:
                    raise TaskFailed(f"{t.name}: after {pred}: {e}") from None
            results.append(hit)
            if not hit:
                why.append(f"{pred} {st}" + (f", {on} wanted" if st != "skipped" else ""))
        ok = all(results) if t.after_mode == "all" else any(results)
        return ok, "; ".join(why)

    async def run_list(self, tasks: list[Any], prefix: str, *, ckpt: bool) -> bool:
        """Run a task list; False when a failure was not handled."""
        deps = dependencies(tasks)
        handled = {p for name in deps for p, on, _ in deps[name] if on in ("failure", "completion")}
        states: dict[str, str] = {}
        ok = True
        for t in order(tasks):
            path = prefix + t.name
            run, why = self.precedence(t, deps[t.name], states)
            if not run:
                states[t.name] = "skipped"
                rec = self.record(path, t)
                rec.status, rec.message = "skipped", why
                self.emit("node_skipped", node_of(path), message=f"precedence: {why}")
                self.log(f"task {path}: skipped ({why})")
                self.write_report(force="/" not in path)
                continue
            st = await self.run_task(t, path, ckpt=ckpt)
            states[t.name] = st
            if st == "failed" and not t.continue_on_error and t.name not in handled:
                ok = False
        return ok

    async def run_task(self, t: TaskBase, path: str, *, ckpt: bool) -> str:
        node = node_of(path)
        rec = self.record(path, t)
        if not t.enabled:
            rec.status = "disabled"
            self.emit("node_skipped", node, message="disabled")
            self.write_report(force="/" not in path)
            return "disabled"
        cp = self.control.get_checkpoint(node) if ckpt else None
        if cp and cp.get("status") == "succeeded":
            self.restore(cp)
            rec.status = "done earlier"
            self.emit("node_skipped", node, message="done earlier")
            self.write_report(force="/" not in path)
            return "succeeded"
        if self.journal is not None:
            self.journal.at(f"task:{generic(path)}")
        await self.control.gate(f"task:{generic(path)}")
        rec.started_at = time.time()
        rec.status = "running"
        self.emit("node_started", node, data={"type": t.type})
        self.log(f"task {path} ({t.type}) started")
        self.write_report(force="/" not in path)
        attempts = t.retry.attempts if t.retry else 1
        delay = t.retry.delay if t.retry else 0.0
        error: str | None = None
        ended = False
        for attempt in range(1, attempts + 1):
            rec.attempts = attempt
            try:
                work = self.execute(t, path, ckpt=ckpt)
                if t.timeout:
                    await asyncio.wait_for(work, t.timeout)
                else:
                    await work
                error = None
                break
            except RunStopped:
                rec.status = "stopped"
                rec.finished_at = time.time()
                self.write_report(force=True)
                raise
            except _EndFlow:
                ended, error = True, None
                break
            except TimeoutError as e:
                error = f"timed out after {t.timeout:g}s"
                self._task_error(path, node, e)
            except (TaskFailed, FlowExpressionError, StorageError, OSError, ValueError) as e:
                error = str(e) or type(e).__name__
                self._task_error(path, node, e)
            except Exception as e:  # any task error fails the task, not the runner
                error = f"{type(e).__name__}: {e}"
                tb = "".join(traceback.format_exception(e)).rstrip()
                self.log(f"task {path}: unexpected error\n{tb}")
                self._task_error(path, node, e)
            if attempt < attempts:
                self.emit(
                    "warning",
                    node,
                    message=f"attempt {attempt} failed: {error}",
                    data={"retry": attempt + 1, "attempts": attempts},
                )
                self.log(f"task {path}: attempt {attempt} failed ({error}); retry in {delay:g}s")
                if delay:
                    await self._sleep(delay)
                await self.control.gate(f"task:{generic(path)}")
                delay *= t.retry.backoff if t.retry else 1
        status = "failed" if error else "succeeded"
        rec.finished_at = time.time()
        rec.status, rec.message = status, error or rec.message
        if error:
            self.emit("node_failed", node, message=error)
            self.log(f"task {path}: failed: {error}")
        else:
            self.emit("node_finished", node, message=rec.message or None)
            self.log(f"task {path}: done" + (f" ({rec.message})" if rec.message else ""))
            self._note_sent(t, path, rec.message)
        status = await self._task_handlers(t, path, status, error)
        if status == "succeeded" and ckpt:
            self.control.checkpoint(node, self.done())
        self.write_report(force="/" not in path or status == "failed")
        if ended:
            raise _EndFlow(path)
        return status

    def _note_sent(self, t: TaskBase, path: str, message: str) -> None:
        """A task that sent or changed something outside the job runs (mail, HTTP, file
        actions, SQL, processes): noted in the flow's revert data, which lists it as not
        recallable."""
        kinds = {"mail": "email", "http": "http", "file": "file action", "sql": "database",
                 "process": "process"}  # fmt: skip
        kind = kinds.get(t.type)
        if kind is None or self.opts.dry_run or getattr(t, "method", "") == "GET":
            return
        if t.type == "file" and getattr(t, "action", "") == "mkdir":
            return
        from d365tool.revert.data import RevertData

        target = str(getattr(t, "url", None) or getattr(t, "connection", None) or path)
        if t.type == "mail":
            target = ", ".join(str(x) for x in (getattr(t, "to", None) or [])) or target
        try:
            with RevertData(self.run_dir) as rd:
                rd.add_sent(None, f"task {path}", kind, target, message or t.type)
        except Exception as e:  # noqa: BLE001 - noting it never fails the flow
            self.log(f"warning: could not note what task {path} sent: {e}")

    def _task_error(self, path: str, node: str, e: BaseException) -> None:
        """A failed attempt: its type, message and traceback in the journal."""
        if self.journal is not None:
            self.journal.error(f"task {path}", e, node)

    async def _task_handlers(self, t: TaskBase, path: str, status: str, error: str | None) -> str:
        if not (t.on_error or t.on_success or t.on_finish):
            return status
        if error:
            self.values["error_task"] = path
            self.values["error_message"] = error
        for h, when in (("on_error", status == "failed"), ("on_success", status == "succeeded"),
                        ("on_finish", True)):  # fmt: skip
            tasks = getattr(t, h)
            if when and tasks and not await self.run_list(tasks, f"{path}/{h}/", ckpt=False):
                rec = self.report.tasks[path]
                rec.status = status = "failed"
                rec.message = (rec.message + "; " if rec.message else "") + f"{h} handler failed"
        return status

    async def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if self.stop_requested:
                raise RunStopped("wait")
            await asyncio.sleep(min(left, 0.2))

    # execution per type

    async def execute(self, t: TaskBase, path: str, *, ckpt: bool) -> None:
        if isinstance(t, SequenceTask):
            if not await self.run_list(t.tasks, path + "/", ckpt=ckpt):
                raise TaskFailed("a task in the sequence failed")
        elif isinstance(t, ForeachTask):
            await self.foreach(t, path, ckpt)
        elif isinstance(t, ForTask):
            await self.for_loop(t, path, ckpt)
        elif isinstance(t, IfTask):
            hit = condition(t.condition, self.values)
            branch = t.then if hit else t.else_
            self.report.tasks[path].message = "then" if hit else "else"
            if not await self.run_list(branch, path + "/", ckpt=ckpt):
                raise TaskFailed(f"a task in the {'then' if hit else 'else'} branch failed")
        elif isinstance(t, ParallelTask):
            await self.parallel(t, path, ckpt)
        elif isinstance(t, JobTask):
            await self.job(t, path)
        elif isinstance(t, FileTask):
            await self.file(t, path)
        elif isinstance(t, MailTask):
            await self.mail(t, path)
        elif isinstance(t, ProcessTask):
            await self.process(t, path)
        elif isinstance(t, SqlTask):
            await self.sql(t, path)
        elif isinstance(t, HttpTask):
            await self.http(t, path)
        elif isinstance(t, SetTask):
            v = (
                evaluate(t.expression, self.values)
                if t.expression is not None
                else render_value(t.value, self.values)
            )
            self.set_var(t.var, v)
            self.report.tasks[path].message = f"{t.var} = {self.values[t.var]!r}"
        elif isinstance(t, WaitTask):
            await self.wait(t, path)
        elif isinstance(t, ScriptTask):
            await self.script(t, path)
        elif isinstance(t, FailTask):
            raise TaskFailed(self.text(t.message))
        elif isinstance(t, SucceedTask):
            if t.message:
                self.report.tasks[path].message = self.text(t.message)
            raise _EndFlow(path)
        else:  # pragma: no cover - the model union is closed
            raise TaskFailed(f"unknown task type {t.type}")

    # loops and groups

    async def _iterate(
        self, t: Any, path: str, ckpt: bool, i: int, total: int | None, before: Callable[[], None]
    ) -> bool:
        """One iteration; True when it ran (False: done earlier, skipped)."""
        ipath = f"{path}[{i}]"
        inode = node_of(ipath)
        cp = self.control.get_checkpoint(inode) if ckpt else None
        if cp and cp.get("status") == "succeeded":
            self.restore(cp)
            self.emit("node_skipped", inode, message="done earlier")
            return False
        await self.control.gate(inode)
        before()
        self._iterations(node_of(path), i, total)
        if not await self.run_list(t.tasks, ipath + "/", ckpt=ckpt):
            raise TaskFailed(f"iteration {i} failed")
        return True

    async def foreach(self, t: ForeachTask, path: str, ckpt: bool) -> None:
        key = f"loop:{path}"
        saved = self.control.get_checkpoint(key) if ckpt else None
        if saved is not None and isinstance(saved.get("items"), list):
            items = saved["items"]
        else:
            items = await self.loop_items(t)
            if ckpt:
                self.control.checkpoint(key, {"items": items})
        if len(items) > t.max_iterations:
            raise TaskFailed(f"{len(items)} items; max_iterations is {t.max_iterations}")
        self.log(f"task {path}: {len(items)} item(s)")
        for i, item in enumerate(items):

            def before(item: Any = item) -> None:
                self.values[t.as_] = item
                if isinstance(item, dict):
                    for col, var in t.columns.items():
                        if col not in item:
                            raise TaskFailed(f"row has no column '{col}'")
                        self.set_var(var, item[col])

            if await self._iterate(t, path, ckpt, i, len(items), before) and ckpt:
                self.control.checkpoint(node_of(f"{path}[{i}]"), self.done())
        self._iterations(node_of(path), len(items), len(items), last=True)
        self.report.tasks[path].message = f"{len(items)} iteration(s)"

    async def loop_items(self, t: ForeachTask) -> list[Any]:
        ov = t.over
        if ov.items is not None:
            return list(render_value(ov.items, self.values))
        if ov.range is not None:
            a, b, *rest = ov.range
            step = rest[0] if rest else (1 if b >= a else -1)
            stop = b + (1 if step > 0 else -1)
            return list(range(a, stop, step))
        if ov.files is not None:
            pattern = self.text(ov.files)

            def listing() -> list[str]:
                fs, p = open_location(pattern, ov.connection, self.services.storage)
                hits = fs.glob(p)
                if is_remote(pattern) or ov.connection:
                    return hits
                return [str(Path(h)) if Path(h).is_absolute() else h for h in hits]

            return await asyncio.to_thread(listing)
        if ov.query is not None:
            kind = self.services.connection_kind(str(ov.connection))
            params = render_value(list(ov.params), self.values)
            cols, rows, _ = await asyncio.to_thread(
                self.services.run_sql, kind, str(ov.connection), ov.query, params
            )
            return [_plain_row(dict(zip(cols, r, strict=False))) for r in rows]
        if ov.source is not None:
            return await asyncio.to_thread(self._source_rows, render_value(ov.source, self.values))
        return []

    def _source_rows(self, spec: dict[str, Any]) -> list[dict[str, Any]]:
        from pydantic import TypeAdapter

        from d365tool.jobs.files import FILE_SOURCES, read_file_source
        from d365tool.jobs.models import Job

        ann = Job.model_fields["sources"].annotation
        src = TypeAdapter(ann).validate_python({"items": spec})["items"]
        if not isinstance(src, FILE_SOURCES):
            raise TaskFailed("over.source: only file sources (csv, xlsx, json, xml, parquet)")

        def resolve(p: str) -> Path:
            pp = Path(p).expanduser()
            return pp if pp.is_absolute() else self.base_dir / pp

        _cols, rows = read_file_source(src, resolve, self.base_dir, storage=self.services.storage)
        return [_plain_row(r) for r in rows]

    async def for_loop(self, t: ForTask, path: str, ckpt: bool) -> None:
        first = self.control.get_checkpoint(node_of(f"{path}[0]")) if ckpt else None
        if first is None:
            for k, v in t.init.items():
                self.set_var(k, evaluate(v, self.values) if isinstance(v, str) else v)
        i = 0
        while True:
            cp = self.control.get_checkpoint(node_of(f"{path}[{i}]")) if ckpt else None
            if cp and cp.get("status") == "succeeded":
                self.restore(cp)
                self.emit("node_skipped", node_of(f"{path}[{i}]"), message="done earlier")
                i += 1
                continue
            if not condition(t.condition, self.values):
                break
            if i >= t.max_iterations:
                raise TaskFailed(f"more than max_iterations ({t.max_iterations}) iterations")
            await self._iterate(t, path, ckpt, i, None, lambda: None)
            for k, v in t.increment.items():
                self.set_var(k, evaluate(v, self.values) if isinstance(v, str) else v)
            if ckpt:
                self.control.checkpoint(node_of(f"{path}[{i}]"), self.done())
            i += 1
        self._iterations(node_of(path), i, i, last=True)
        self.report.tasks[path].message = f"{i} iteration(s)"

    async def parallel(self, t: ParallelTask, path: str, ckpt: bool) -> None:
        sem = asyncio.Semaphore(t.max_concurrency or max(len(t.tasks), 1))

        async def one(k: Any) -> str:
            async with sem:
                return await self.run_task(k, f"{path}/{k.name}", ckpt=ckpt)

        results = await asyncio.gather(*(one(k) for k in t.tasks), return_exceptions=True)
        for r in results:
            if isinstance(r, RunStopped | _EndFlow):
                raise r
        for r in results:
            if isinstance(r, BaseException):
                raise r
        bad = [
            k.name
            for k, r in zip(t.tasks, results, strict=True)
            if r == "failed" and not k.continue_on_error
        ]
        if bad:
            raise TaskFailed(f"failed: {', '.join(bad)}")

    # simple tasks

    async def job(self, t: JobTask, path: str) -> None:
        file = (self.base_dir / self.text(t.job)).expanduser()
        if not file.is_file():
            raise TaskFailed(f"job file {t.job} not found")
        dry = bool(self.opts.dry_run or t.dry_run)
        node = node_of(path)
        key = f"job:{path}"
        prev = self.control.get_checkpoint(key)
        resume = None
        if prev and not dry and not prev.get("dry_run") and prev.get("run_id"):
            resume = int(prev["run_id"])
        apply = None
        if self.opts.apply_dry_run is not None and not dry and resume is None:
            apply = self.opts.apply_runs.get(path)
            if apply is None:
                raise TaskFailed(
                    f"flow dry run {self.opts.apply_dry_run} has no reviewed dry run of this "
                    "task's job"
                )
        child = PrefixedControl(
            self.control, node + "/", on_job_run=lambda rid: self._job_run(path, node, rid, dry)
        )
        req = JobRequest(
            path=file,
            task=t,
            vars=render_value(dict(t.vars), self.values),
            profile=self.opts.profile or self.flow.profile,
            dry_run=dry,
            control=child,
            log_root=self.opts.log_root,
            resume_from=resume,
            on_event=lambda m: self.log(f"  {path}: {m}"),
            local_only=self.opts.local_only,
            apply_dry_run=apply,
            dry_run_inputs=(
                {k: dict(v) for k, v in self._dry_inputs.items()} if self.opts.dry_run else None
            ),
        )
        try:
            res = await self.launcher(req)
        except TaskFailed:
            if resume is None:
                raise
            self.log(f"task {path}: job run {resume} can't be resumed; running it again")
            req.resume_from = None
            child.job_run_id = None
            res = await self.launcher(req)
        finally:
            if child.job_run_id is not None:
                self.control.checkpoint(key, {"run_id": child.job_run_id, "dry_run": dry})
        rec = self.report.tasks[path]
        if res.run_id is not None:
            if res.run_id not in rec.job_runs:
                rec.job_runs.append(res.run_id)
            self.control.checkpoint(key, {"run_id": res.run_id, "dry_run": dry})
        if res.log_dir:
            self._job_runs.append((path, res.log_dir))
            self.report.job_logs.append(
                {"task": path, "run_id": res.run_id, "log_dir": res.log_dir, "dry_run": dry}
            )
        if res.dry_reason == "read_only" and not dry:
            msg = (
                f"task {path}: its job writes to a read-only environment, so it ran as a dry "
                "run; nothing was written"
            )
            self.log(msg)
            if msg not in self.report.warnings:
                self.report.warnings.append(msg)
        if res.status == "stopped" or self.stop_requested:
            raise RunStopped(node)
        metrics = {
            "status": res.status,
            "run_id": res.run_id,
            "rows_read": res.rows_read,
            "rows_written": res.rows_written,
            "rows_failed": res.rows_failed,
        }
        for var, metric in t.set.items():
            self.set_var(var, metrics[metric])
        rec.message = f"job run {res.run_id}: {res.status}"
        if apply is not None:
            rec.message = (
                f"job run {res.run_id} applied dry run {apply}: {res.status}"
                if res.run_id is not None
                else f"dry run {apply} planned no writes; nothing to apply"
            )
        if not res.ok:
            detail = "; ".join(res.errors[:2])
            raise TaskFailed(f"job {t.job}: {res.status}" + (f": {detail}" if detail else ""))
        if self.opts.dry_run and res.log_dir:
            self._dry_copies(path, Path(res.log_dir))

    def _dry_copies(self, path: str, log_dir: Path) -> None:
        """A flow dry run: the dry-run copies a job task's run made (from its report), for
        the job tasks after it; and the sources of it that read an earlier task's copy."""
        from d365tool.jobs.files import path_key

        try:
            data = json.loads((log_dir / "report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or not data.get("dry_run"):
            return
        for e in data.get("dry_run_inputs") or []:
            note = f"task {path}: {e.get('note')}"
            if e.get("note") and note not in self.report.dry_run_inputs:
                self.report.dry_run_inputs.append(note)
                self.log(note)
        for d in data.get("destinations") or []:
            copy, real = d.get("dry_run_copy"), d.get("real_path")
            if not copy or not real or d.get("action") == "append":
                continue
            self._dry_inputs[path_key(real)] = {"copy": str(copy), "task": path}

    def _job_run(self, path: str, node: str, run_id: int, dry: bool) -> None:
        """A job task's job run has started: name it in the report and the journal."""
        rec = self.report.tasks.get(path)
        if rec is not None and run_id not in rec.job_runs:
            rec.job_runs.append(run_id)
        if self.journal is not None:
            self.journal.note("job_run", node=node, job_run_id=run_id, dry_run=dry)
        self.write_report(force=True)

    def _refuse_writes(self, t: Any) -> None:
        """A task that would send or change data through a read-only data connection
        fails before anything is sent."""
        why = writeguard.refuse_connections(writeguard.write_connections(t))
        if why:
            raise TaskFailed(why)

    async def file(self, t: FileTask, path: str) -> None:
        src = self.text(t.path)
        to = self.text(t.to) if t.to else None
        dry = self.opts.dry_run
        if not dry:
            self._refuse_writes(t)
        storage = self.services.storage
        rec = self.report.tasks[path]

        def resolve(p: str) -> Path:
            pp = Path(p).expanduser()
            return pp if pp.is_absolute() else self.base_dir / pp

        def go() -> list[str]:
            from d365tool.connectors.storage.transfer import TransferError, run_action
            from d365tool.jobs.models import FileAction

            if t.action in ("copy", "move", "rename", "delete"):
                a = FileAction.model_validate(
                    {
                        "action": t.action,
                        "from": src,
                        "to": to,
                        "connection": t.connection,
                        "to_connection": t.to_connection,
                        "if_exists": t.if_exists,
                        "if_missing": t.if_missing,
                    }
                )
                try:
                    return run_action(a, storage, resolve, dry_run=dry)
                except TransferError as e:
                    raise TaskFailed(str(e)) from None
            if t.action == "mkdir":
                fs, p = open_location(src, t.connection, storage)
                if dry:
                    return [f"would make folder {fs.url(p)}"]
                mk = getattr(fs, "mkdir", None)
                if fs.scheme == "file":
                    resolve(src).mkdir(parents=True, exist_ok=True)
                elif callable(mk):
                    mk(p)
                return [f"folder {fs.url(p)}"]
            assert to is not None
            if t.action == "zip":
                return self._zip(src, to, t, dry)
            return self._unzip(src, to, t, dry)

        lines = await asyncio.to_thread(go)
        for line in lines:
            self.log(f"  {path}: {line}")
        rec.message = lines[0] if len(lines) == 1 else f"{len(lines)} file(s)"
        if t.result_var:
            self.set_var(t.result_var, lines)

    def _zip(self, src: str, to: str, t: FileTask, dry: bool) -> list[str]:
        storage = self.services.storage
        fs, p = open_location(src, t.connection, storage)
        files = fs.glob(p)
        if not files:
            if (t.if_missing or "error") == "error":
                raise TaskFailed(f"nothing matches '{src}'")
            return [f"zip {src}: no matching file, nothing to do"]
        to_conn = t.to_connection or (t.connection if not is_remote(to) else None)
        dfs, dp = open_location(to, to_conn, storage)
        if dry:
            return [f"would zip {len(files)} file(s) into {dfs.url(dp)}"]
        if dfs.exists(dp) and t.if_exists != "overwrite":
            if t.if_exists == "skip":
                return [f"{dfs.url(dp)} exists; skipped"]
            raise TaskFailed(f"{dfs.url(dp)} already exists")
        with tempfile.TemporaryDirectory(prefix="d365-zip-") as tmp:
            tdir = Path(tmp)
            archive = tdir / "out.zip"
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
                for f in files:
                    local = download_to(fs, f, tdir)
                    zf.write(local, arcname=Path(f.replace("\\", "/")).name)
            dfs.upload(archive, dp)
        return [f"zipped {len(files)} file(s) into {dfs.url(dp)}"]

    def _unzip(self, src: str, to: str, t: FileTask, dry: bool) -> list[str]:
        from d365tool.connectors.archive import extract

        storage = self.services.storage
        fs, p = open_location(src, t.connection, storage)
        if not fs.exists(p):
            if (t.if_missing or "error") == "error":
                raise TaskFailed(f"no archive '{src}'")
            return [f"unzip {src}: not found, nothing to do"]
        to_conn = t.to_connection or (t.connection if not is_remote(to) else None)
        dfs, dp = open_location(to, to_conn, storage)
        if dry:
            return [f"would unzip {fs.url(p)} into {dfs.url(dp)}"]
        out: list[str] = []
        with tempfile.TemporaryDirectory(prefix="d365-unzip-") as tmp:
            tdir = Path(tmp)
            local = download_to(fs, p, tdir)
            for name, fpath in extract(local, "zip", tdir / "x"):
                target = dfs.join(dp.rstrip("/"), name)
                if dfs.exists(target):
                    if t.if_exists == "skip":
                        continue
                    if t.if_exists == "error":
                        raise TaskFailed(f"{dfs.url(target)} already exists")
                dfs.upload(fpath, target)
                out.append(f"unzipped {name} -> {dfs.url(target)}")
        return out or [f"{fs.url(p)}: empty archive"]

    async def mail(self, t: MailTask, path: str) -> None:
        from d365tool.connectors.email import Message

        def addrs(v: Any) -> list[str]:
            if not v:
                return []
            items = v if isinstance(v, list) else [v]
            out: list[str] = []
            for x in items:
                out += [a.strip() for a in re.split(r"[;,]", self.text(str(x))) if a.strip()]
            return out

        msg = Message(
            to=addrs(t.to),
            cc=addrs(t.cc),
            bcc=addrs(t.bcc),
            subject=self.text(t.subject),
            body=self.text(t.body),
            html=t.html,
        )
        if not msg.to:
            raise TaskFailed("mail: no recipients")
        rec = self.report.tasks[path]
        if self.opts.dry_run:
            rec.message = f"would send '{msg.subject}' to {', '.join(msg.to)}"
            self.log(f"  {path}: {rec.message}")
            return
        self._refuse_writes(t)

        def attach() -> None:
            import mimetypes

            with tempfile.TemporaryDirectory(prefix="d365-mail-") as tmp:
                for a in t.attach:
                    fs, p = open_location(self.text(a), t.attach_connection, self.services.storage)
                    files = fs.glob(p)
                    if not files:
                        raise TaskFailed(f"attachment {a}: not found")
                    for f in files:
                        local = download_to(fs, f, Path(tmp))
                        mime = mimetypes.guess_type(local.name)[0] or "application/octet-stream"
                        msg.attachments.append((local.name, local.read_bytes(), mime))
            self.services.send_mail(t.connection, msg)

        await asyncio.to_thread(attach)
        rec.message = f"sent '{msg.subject}' to {', '.join(msg.to)}"

    async def process(self, t: ProcessTask, path: str) -> None:
        argv = [self.text(t.command), *(self.text(a) for a in t.args)]
        cwd = Path(self.text(t.cwd)).expanduser() if t.cwd else self.base_dir
        if not cwd.is_absolute():
            cwd = self.base_dir / cwd
        rec = self.report.tasks[path]
        if self.opts.dry_run:
            rec.message = "would run " + command_line(argv)
            self.log(f"  {path}: {rec.message}")
            return
        argv[0] = resolve_program(argv[0], cwd)
        env = {k: self.text(v) for k, v in t.env.items()}
        code, out, err = await self.services.run_process(
            argv, cwd, env, lambda: self.stop_requested
        )
        for line in err.splitlines()[-20:]:
            self.log(f"  {path}: {line}")
        if t.exit_code_var:
            self.set_var(t.exit_code_var, code)
        if t.stdout_var:
            self.set_var(t.stdout_var, out.strip())
        rec.message = f"exit code {code}"
        if code not in t.success_codes:
            tail = (err.strip().splitlines() or [""])[-1]
            raise TaskFailed(f"exit code {code}" + (f": {tail}" if tail else ""))

    async def sql(self, t: SqlTask, path: str) -> None:
        rec = self.report.tasks[path]
        kind = self.services.connection_kind(t.connection)
        if kind not in ("sqlserver", "postgres", "mysql", "oracle"):
            raise TaskFailed(f"data connection '{t.connection}' is {kind}, not a database")
        params = render_value(list(t.params), self.values)
        if self.opts.dry_run:
            rec.message = f"would run SQL on {t.connection}"
            self.log(f"  {path}: {rec.message}")
            return
        self._refuse_writes(t)
        cols, rows, count = await asyncio.to_thread(
            self.services.run_sql, kind, t.connection, t.query, params
        )
        dicts = [_plain_row(dict(zip(cols, r, strict=False))) for r in rows]
        value: Any = None
        if t.result == "scalar":
            value = rows[0][0] if rows and rows[0] else None
        elif t.result == "row":
            value = dicts[0] if dicts else None
        elif t.result == "rows":
            value = dicts
        elif t.result == "row_count":
            value = count if count >= 0 else len(rows)
        if t.result_var and t.result != "none":
            self.set_var(t.result_var, _plain(value))
        rec.message = f"{len(rows)} row(s)" if cols else f"{max(count, 0)} row(s) affected"

    async def http(self, t: HttpTask, path: str) -> None:
        rec = self.report.tasks[path]
        url = self.text(t.url)
        if self.opts.dry_run and t.method != "GET":
            rec.message = f"would {t.method} {url}"
            self.log(f"  {path}: {rec.message}")
            return
        self._refuse_writes(t)
        headers = {k: self.text(v) for k, v in t.headers.items()}
        body = self.text(t.body) if t.body is not None else None
        js = render_value(t.json_body, self.values) if t.json_body is not None else None
        status, text, parsed = await self.services.http(
            t.method, url, headers, body, js, t.connection, float(t.timeout or 60)
        )
        if t.status_var:
            self.set_var(t.status_var, status)
        if t.result_var:
            self.set_var(t.result_var, parsed if parsed is not None else text)
        rec.message = f"HTTP {status}"
        good = status in t.success_codes if t.success_codes else 200 <= status < 300
        if not good:
            raise TaskFailed(f"{t.method} {url}: HTTP {status} {text.strip()[:200]}")

    async def wait(self, t: WaitTask, path: str) -> None:
        rec = self.report.tasks[path]
        if t.seconds is not None:
            if not self.opts.dry_run:
                await self._sleep(t.seconds)
            rec.message = f"waited {t.seconds:g}s"
            return
        pattern = self.text(t.until_file)

        def found() -> list[str]:
            fs, p = open_location(pattern, t.connection, self.services.storage)
            return fs.glob(p)

        started = time.monotonic()
        while not (hits := await asyncio.to_thread(found)):
            if self.opts.dry_run:
                rec.message = f"{pattern} not there yet (dry run does not wait)"
                return
            await self._sleep(t.poll)
            await self.control.gate(f"task:{generic(path)}")
        rec.message = f"{len(hits)} file(s) after {time.monotonic() - started:.0f}s"

    async def script(self, t: ScriptTask, path: str) -> None:
        from d365tool.jobs.script import ScriptError, ScriptStopped, in_thread, run_script
        from d365tool.jobs.transforms import ScriptStep

        rec = self.report.tasks[path]
        if self.opts.dry_run:
            rec.message = "script not run (dry run)"
            return
        if t.language != "python":
            return await self.dotnet_script(t, path)
        names = [k for k in self.flow.vars] or ["_"]
        snap = {k: self.values.get(k) for k in [*self.flow.params, *self.flow.vars]}
        cols = list(snap) or ["_"]
        spec = ScriptStep(
            mode="table",
            inputs=["vars"],
            columns=names,
            code=t.code,
            file=t.file,
            timeout=float(t.timeout or 300),
        )

        def go(should_stop: Callable[[], bool]) -> list[dict[str, Any]]:
            con = sqlite3.connect(":memory:")
            try:
                con.execute(f"CREATE TABLE vars ({', '.join(_q(c) for c in cols)})")
                con.execute(
                    f"INSERT INTO vars VALUES ({', '.join('?' for _ in cols)})",
                    [_sql(snap.get(c)) for c in cols],
                )
                run_script(
                    con,
                    "out",
                    spec,
                    vars={k: _plain(v) for k, v in self.values.items()},
                    base_dir=self.base_dir,
                    log=lambda m: self.log(f"  {path}: {m}"),
                    stop=should_stop,
                )
                cur = con.execute("SELECT * FROM out")
                out_cols = [d[0] for d in cur.description]
                return [dict(zip(out_cols, r, strict=True)) for r in cur.fetchall()]
            finally:
                con.close()

        try:
            rows = await in_thread(go, lambda: self.stop_requested)
        except ScriptStopped:
            await self.control.gate(f"task:{generic(path)}")
            raise TaskFailed("stopped") from None
        except ScriptError as e:
            raise TaskFailed(str(e)) from None
        changed = []
        if rows:
            for k, v in rows[0].items():
                if k in self.flow.vars and v is not None:
                    self.set_var(k, v)
                    changed.append(k)
        rec.message = "set " + ", ".join(changed) if changed else "no vars changed"

    async def dotnet_script(self, t: ScriptTask, path: str) -> None:
        """An SSIS Script Task (C# / VB.NET) run by the .NET script host."""
        from d365tool.jobs.script import (
            ScriptError,
            ScriptStopped,
            in_thread,
            script_source,
            stream_process,
        )
        from d365tool.scripts import csharp

        rec = self.report.tasks[path]
        try:
            code, filename = script_source(t, self.base_dir)
            cmd, env = csharp.host_command(), csharp.host_env()
        except (ScriptError, csharp.DotnetMissing) as e:
            raise TaskFailed(str(e)) from None
        values = {k: _plain(v) for k, v in self.values.items()}
        header = csharp.task_header(
            t.language,
            code,
            vars=values,
            base_dir=self.base_dir,
            name=Path(filename).name if t.file else None,
            path_map=t.path_map,
            connections=t.connections,
            var_types=t.var_types,
        )
        csharp.make_mapped_dirs(header["path_map"])

        def go(should_stop: Callable[[], bool]) -> Any:
            return stream_process(
                cmd,
                header,
                con=None,
                input_table=None,
                targets={},
                timeout=float(t.timeout or 300),
                cwd=self.base_dir,
                label=path,
                log=lambda m: self.log(f"  {m}"),
                stop=should_stop,
                env=env,
            )

        try:
            out = await in_thread(go, lambda: self.stop_requested)
        except ScriptStopped:
            await self.control.gate(f"task:{generic(path)}")
            raise TaskFailed("stopped") from None
        except ScriptError as e:
            raise TaskFailed(str(e)) from None
        changed = []
        for k, v in out.vars.items():
            name = next((n for n in self.flow.vars if n.lower() == k.lower()), None)
            if name is not None:
                self.set_var(name, v)
                changed.append(name)
        rec.message = "set " + ", ".join(changed) if changed else "no vars changed"


def command_line(argv: list[str]) -> str:
    """How the command reads on this system (for logs and dry runs)."""
    import shlex
    import subprocess

    from d365tool.oscompat import is_windows

    return subprocess.list2cmdline(argv) if is_windows() else shlex.join(argv)


def resolve_program(prog: str, cwd: Path) -> str:
    """The program's full path: a path as given (relative to `cwd`), else found on PATH
    (on Windows that includes `.exe`, `.cmd` and `.bat` through PATHEXT)."""
    p = Path(prog).expanduser()
    if p.parent != Path(".") or p.is_absolute():
        full = p if p.is_absolute() else cwd / p
        if not full.exists():
            raise TaskFailed(f"program not found: {prog}")
        return str(full)
    found = shutil.which(prog)
    if found is None:
        raise TaskFailed(f"program not found on PATH: {prog}")
    return found


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sql(v: Any) -> Any:
    if isinstance(v, list | dict):
        return json.dumps(v, default=str)
    return v


def _plain(v: Any) -> Any:
    if v is None or isinstance(v, bool | int | float | str):
        return v
    if isinstance(v, list):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, bytes | bytearray):
        return bytes(v).hex()
    try:
        from decimal import Decimal

        if isinstance(v, Decimal):
            return int(v) if v == v.to_integral_value() else float(v)
    except ImportError:  # pragma: no cover
        pass
    return str(v)


def _plain_row(r: dict[str, Any]) -> dict[str, Any]:
    return {str(k): _plain(v) for k, v in r.items()}


async def run_flow(
    flow: Flow,
    *,
    control: RunControl | None = None,
    options: FlowOptions | None = None,
    launcher: JobLauncher | None = None,
    services: FlowServices | None = None,
    on_event: Callable[[str], None] | None = None,
) -> FlowReport:
    """Run a flow. Without `control` it runs under a fresh `LocalRunControl`."""
    ctl = control or LocalRunControl(f"local-{int(time.time())}")
    runner = FlowRunner(
        flow, control=ctl, options=options, launcher=launcher, services=services, on_event=on_event
    )
    return await runner.run()


def load_flow(source: str | Path) -> Flow:
    from d365tool.jobs.io import yaml_load

    if isinstance(source, Path) or (isinstance(source, str) and "\n" not in source):
        p = Path(source)
        if p.suffix.lower() in (".yaml", ".yml") or p.exists():
            source = p.read_text(encoding="utf-8")
    data = yaml_load(source)
    if not isinstance(data, dict) or "flow" not in data:
        raise ValueError("a flow file is a YAML mapping with a top-level `flow:` key")
    return Flow.model_validate(data)


RUN_STATUS = {"succeeded": "ok", "failed": "failed", "stopped": "stopped"}
FINAL = {"succeeded": RunState.SUCCEEDED, "failed": RunState.FAILED, "stopped": RunState.STOPPED}


def store_control_class() -> Any:
    """`StoreRunControl` when this version has it, else None."""
    try:
        from d365tool.jobs.control import StoreRunControl
    except ImportError:  # pragma: no cover - older stores without run control
        return None
    return StoreRunControl


@dataclass
class FlowRun:
    """What `execute_flow` needs besides the flow: where it runs and how."""

    path: Path
    options: FlowOptions
    profile_name: str | None = None
    resume: int | None = None
    breakpoints: list[str] = field(default_factory=list)
    launcher: JobLauncher | None = None
    services: FlowServices | None = None
    on_event: Callable[[str], None] | None = None
    # Called with the run control as soon as the run has an id (the UI polls it).
    on_control: Callable[[RunControl], None] | None = None
    # Called with the runner before it starts (e.g. to `request_stop` it on SIGTERM).
    on_runner: Callable[[FlowRunner], None] | None = None


def flow_lock(path: Path, profile_name: str | None, options: FlowOptions) -> FileLock:
    """The lock of a real run of the flow file `path` on a profile, with the options'
    environment and vars: one such run at a time across the command line, the app and
    schedules. The operating system drops it if the process dies."""
    from d365tool.config import data_dir

    key = json.dumps(
        {
            "file": os.path.normcase(str(Path(path).resolve())),
            "profile": (profile_name or options.profile or "").lower(),
            "env": (options.env or "").lower(),
            "vars": options.vars,
        },
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    name = safe_name(Path(path).stem, default="flow", strict=True, max_len=40)
    return FileLock(data_dir() / "locks" / f"flow-{name}-{digest}.lock")


def _lock_note(run_id: Any = None) -> str:
    note: dict[str, Any] = {
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "started": time.time(),
    }
    if run_id is not None:
        note["run_id"] = run_id
    return json.dumps(note, default=str)


def take_flow_lock(flow: Flow, run: FlowRun) -> FileLock | None:
    """The flow lock for `run`, taken; None for a dry run. Raises `FlowLocked` naming the
    run that holds it."""
    if run.options.dry_run:
        return None
    lock = flow_lock(run.path, run.profile_name, run.options)
    if lock.acquire(_lock_note()):
        return lock
    try:
        held = json.loads(lock.note() or "{}")
    except ValueError:
        held = {}
    if not isinstance(held, dict):
        held = {}
    on = run.profile_name or run.options.profile
    where = f" on profile '{on}'" if on else ""
    if run.options.env:
        where += f" (environment {run.options.env})"
    who = f" (pid {held['pid']} on {held.get('host', '?')})" if held.get("pid") else ""
    as_run = f" as run {held['run_id']}" if held.get("run_id") is not None else ""
    raise FlowLocked(
        f"flow '{flow.flow}' is already running{where}{as_run}{who}; "
        "wait for it to finish or stop it first"
    )


def refuse_mismatches(flow: Flow, run: FlowRun) -> None:
    """Refuse a real run when a job task would read or write another environment than its
    job's (or its folder's), before any task runs (`jobs.envguard`)."""
    from d365tool.jobs import envguard

    tasks = envguard.flow_tasks(
        flow,
        run.path.parent,
        run.options.profile or flow.profile,
        override=getattr(run.launcher, "profile_override", None),
    )
    why = envguard.flow_refusal(flow.flow, tasks)
    if why:
        raise FlowError(why)


async def execute_flow(flow: Flow, run: FlowRun) -> FlowReport:
    """Run a flow recorded in the profile's run history (kind "flow"), under a
    `StoreRunControl` so other processes can pause / stop it and it can be resumed;
    without a profile store it runs under a `LocalRunControl`. A real run holds the flow
    lock (`flow_lock`) until it ends, however it ends."""
    if not run.options.dry_run:
        refuse_mismatches(flow, run)
    lock = take_flow_lock(flow, run)
    try:
        return await _execute_flow(flow, run, lock)
    finally:
        if lock is not None:
            lock.release()


async def _execute_flow(flow: Flow, run: FlowRun, lock: FileLock | None) -> FlowReport:
    from d365tool.store import open_store

    store = open_store(run.profile_name) if run.profile_name else None
    cls = store_control_class() if store is not None else None
    control: Any
    try:
        detail = {
            "flow": flow.flow,
            "file": str(run.path),
            "env": run.options.env,
            "dry_run": run.options.dry_run,
        }
        if run.options.dry_run and run.options.dry_reason:
            detail["dry_reason"] = run.options.dry_reason
        if run.options.local_only:
            detail["local_only"] = True
        from d365tool.jobs import reviewed

        # A flow dry run is applied only to the same flow file (`reviewed.flow_tasks`).
        detail["file_hash"] = reviewed.file_hash(run.path)
        if store is not None and cls is not None:
            from d365tool.jobs.control import mark_interrupted

            mark_interrupted(store)
            _prepare_apply(flow, run, store, detail)
            if run.resume is not None:
                prev = store.get_run(run.resume)
                if prev is None or prev["kind"] != "flow":
                    raise FlowError(f"no flow run {run.resume} in this profile's store")
                if prev["target"] != flow.flow:
                    raise FlowError(f"run {run.resume} is of flow '{prev['target']}'")
                if prev["status"] in ("ok", "planned"):
                    raise FlowError(f"run {run.resume} already finished ({prev['status']})")
                ctl = store.control_get(run.resume)
                if ctl is not None and ctl["state"] in ("running", "pausing", "paused"):
                    raise FlowError(f"run {run.resume} is still {ctl['state']}; stop it first")
                control = cls(store, run.resume, kind="flow", detail=detail,
                              breakpoints=run.breakpoints or None)  # fmt: skip
            else:
                control = cls.start(
                    store, "flow", flow.flow, detail=detail, breakpoints=run.breakpoints
                )
                if run.options.apply_dry_run is not None:
                    reviewed.add_run(
                        store, run.options.apply_dry_run, int(control.run_id), "apply", None
                    )
        elif run.options.apply_dry_run is not None:
            raise FlowError("applying a flow dry run needs a profile (its store keeps the runs)")
        elif store is not None:
            if run.resume is not None:
                raise FlowError("this store can't resume runs")
            control = LocalRunControl(store.start_run("flow", flow.flow), run.breakpoints)
        else:
            if run.resume is not None:
                raise FlowError("resuming needs a profile (its store keeps the checkpoints)")
            control = LocalRunControl(f"local-{int(time.time())}", run.breakpoints)
        if lock is not None:
            lock.write_note(_lock_note(control.run_id))
        if run.on_control:
            run.on_control(control)
        runner = FlowRunner(
            flow,
            control=control,
            options=run.options,
            launcher=run.launcher,
            services=run.services,
            on_event=run.on_event,
        )
        if store is not None and isinstance(control.run_id, int):
            # Where the run folder is, for `mark_interrupted` and the run page.
            where = json.dumps({**detail, "log_dir": str(runner.folder())})
            store.set_run_detail(control.run_id, where)
            if cls is not None and isinstance(control, cls):
                store.control_update(control.run_id, detail=where)
        if run.on_runner:
            run.on_runner(runner)
        try:
            rep = await runner.run()
        except BaseException:
            if cls is not None and isinstance(control, cls):
                control.close()
            raise
        if store is not None and isinstance(control.run_id, int):
            status = RUN_STATUS.get(rep.status, rep.status)
            if status == "ok" and rep.dry_run:
                status = "planned"
            failed = sum(1 for r in rep.tasks.values() if r.status == "failed")
            store.finish_run(
                control.run_id,
                status,
                rows_failed=failed,
                detail=json.dumps(
                    {
                        "log_dir": rep.log_dir,
                        "flow": flow.flow,
                        "file": str(run.path),
                        "env": rep.env,
                        "dry_run": rep.dry_run,
                        **({"dry_reason": rep.dry_reason} if rep.dry_reason else {}),
                        **({"review": rep.review_file} if rep.review_file else {}),
                        "errors": rep.errors[:5],
                        "file_hash": detail["file_hash"],
                        **(
                            {"applied_from": detail["applied_from"]}
                            if "applied_from" in detail
                            else {}
                        ),
                    }
                ),
            )
        if cls is not None and isinstance(control, cls):
            control.finish(FINAL.get(rep.status, RunState.FAILED))
        return rep
    finally:
        if store is not None:
            store.close()


def _revert_field(rep: FlowReport) -> dict[str, Any]:
    """The flow report's `revert` field, from its job runs' revert data."""
    from d365tool.revert.status import status_of_folder

    if rep.dry_run:
        return {"available": False, "reason": "a dry run writes nothing", "reverted_by": None}
    why = "none of its job runs wrote anything that can be reverted"
    for e in rep.job_logs:
        got = status_of_folder(e["log_dir"], dry_run=bool(e.get("dry_run")), status="ok")
        if got["available"]:
            return {"available": True, "reason": None, "reverted_by": None}
    return {"available": False, "reason": why, "reverted_by": None}


def _prepare_apply(flow: Flow, run: FlowRun, store: Any, detail: dict[str, Any]) -> None:
    """A flow run applying a flow dry run (or resuming one that did): check it and map
    each job task to the job dry run it applies."""
    from d365tool.jobs import reviewed

    o = run.options
    resuming = None
    if run.resume is not None:
        was, _ = reviewed.applied_from(store, run.resume)
        if was is None:
            if o.apply_dry_run is not None:
                raise FlowError(f"run {run.resume} didn't apply a flow dry run")
            return
        o.apply_dry_run, resuming = was, run.resume
    elif o.apply_dry_run is None:
        return
    if o.dry_run or o.local_only:
        raise FlowError("applying a dry run writes for real; it can't be a dry or local-only run")
    max_age = o.apply_max_age if o.apply_max_age is not None else reviewed.DEFAULT_MAX_AGE_HOURS
    try:
        o.apply_runs = reviewed.flow_tasks(
            store,
            o.apply_dry_run,
            flow.flow,
            run.path,
            env=o.env,
            max_age_hours=max_age,
            resuming=resuming,
        )
    except reviewed.ApplyRefused as e:
        raise FlowError(f"refused: {e}") from None
    detail["applied_from"] = o.apply_dry_run
