"""`d365 run-all`: run several jobs (and flows) in dependency order.

The orchestration is a run of kind "orchestration" under a `StoreRunControl`, so
`d365 runs pause|resume|stop ID` and the UI drive it: each job runs under an `EntryControl`
of it (pause and stop reach into the job; its checkpoints live on the orchestration run),
and each flow runs as a flow run of its own whose pause / resume / stop follow the
orchestration's. `--resume` continues an interrupted job run or flow run where it was.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, TextIO

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from d365tool.asyncutil import stoppable
from d365tool.cli._common import ProfileOpt, console, fail, load_profile, make_client
from d365tool.cli._common import run as arun
from d365tool.config import ConfigError, Profile
from d365tool.jobs.control import ACTIVE, StoreRunControl, mark_interrupted
from d365tool.jobs.execution import RunControl, RunState, RunStopped
from d365tool.jobs.orchestrate import (
    FAILED,
    FINAL_STATE,
    GOOD,
    OK,
    PLANNED,
    STOPPED,
    EntryControl,
    JobEntry,
    JobOutcome,
    OrchestrationError,
    completed_names,
    detail_json,
    discover,
    load_entries,
    load_orchestration,
    orchestration_detail,
    order,
    overall,
    run_orchestration,
    save_progress,
)
from d365tool.jobs.runner import (
    JobRefused,
    RunOptions,
    preflight,
    read_only_notice,
    run_job,
)
from d365tool.jobs.validate import PLACEHOLDER_PROFILE
from d365tool.notify import load_notify_config, notify_run
from d365tool.schedule.lock import LockHeld, RunLock
from d365tool.store import Store, open_store

LOCKED_EXIT = 3
FINISHED = ("ok", "completed_with_errors", "planned")


def _job_profile(entry: JobEntry, override: str | None) -> tuple[str, Profile]:
    name = override
    item = entry.flow if entry.flow is not None else entry.job
    jp = (getattr(item, "profile", None) or "").strip()
    if name is None and jp and jp != PLACEHOLDER_PROFILE:
        name = jp
    return load_profile(name)


def _status_of(rep_status: str, ok: bool) -> str:
    if rep_status in GOOD or rep_status in ("completed_with_errors", STOPPED):
        return rep_status
    return FAILED


def _earlier_run(control: RunControl | None, entry: JobEntry) -> int | None:
    """The job or flow run this entry started in an earlier attempt of the orchestration."""
    if control is None:
        return None
    cp = control.get_checkpoint(entry.node)
    if not cp or cp.get("dry_run") or not isinstance(cp.get("run_id"), int):
        return None
    return int(cp["run_id"])


def resumable_run(store: Store, run_id: int, kind: str, target: str) -> bool:
    """Whether run `run_id` (a job or flow run named `target`) can be continued."""
    run = store.get_run(run_id)
    if run is None or run["kind"] != kind or run["target"] != target:
        return False
    if run["status"] in FINISHED:
        return False
    ctl = store.control_get(run_id)
    if ctl is not None and RunState(ctl["state"]) in ACTIVE:
        return False
    if kind != "job":
        return True
    try:
        detail = json.loads(run["detail"] or "{}")
    except ValueError:
        return False
    log_dir = detail.get("log_dir")
    return bool(log_dir) and not detail.get("dry_run") and (Path(log_dir) / "job.sqlite").exists()


def make_job_runner(
    *,
    profile: str | None,
    dry_run: bool,
    strict: bool,
    yes: bool,
    force: bool,
    logs: Path | None,
    emit: Any,
    control: RunControl | None = None,
):
    async def run_one(entry: JobEntry) -> JobOutcome:
        assert entry.job is not None
        name, prof = _job_profile(entry, profile)
        base = entry.path.resolve().parent

        from d365tool.jobs.writesummary import read_only_profiles

        # A real run on a read-only environment runs as a dry run (also when scheduled).
        reason = None
        if not dry_run and read_only_profiles(entry.job, name, prof):
            reason = "read_only"

        def opts(dry: bool) -> RunOptions:
            return RunOptions(
                dry_run=dry,
                strict=strict,
                force=force,
                log_root=logs,
                base_dir=base,
                dry_reason=reason if dry else None,
            )

        def event(msg: str) -> None:
            emit(f"  [dim]{entry.name}: {escape(msg)}[/dim]")

        def child(dry: bool) -> RunControl | None:
            if control is None:
                return None
            # The planning pass gates and reports like the real run but keeps no checkpoints.
            return EntryControl(control, entry.node + ("/plan" if dry else ""), persist=not dry)

        async def go(dry: bool, resume_from: int | None = None):
            assert entry.job is not None
            preflight(entry.job, name, prof, opts(dry))
            with open_store(name) as store:
                async with make_client(prof) as client:
                    return await run_job(
                        entry.job,
                        profile_name=name,
                        profile=prof,
                        store=store,
                        client=client,
                        options=opts(dry),
                        on_event=event,
                        control=child(dry),
                        resume_from=resume_from,
                    )

        earlier = None if dry_run or reason else _earlier_run(control, entry)
        if earlier is not None:
            with open_store(name) as store:
                if not resumable_run(store, earlier, "job", entry.name):
                    earlier = None
        try:
            if earlier is not None:
                emit(f"  {entry.name}: continuing job run {earlier}")
                if not yes and not typer.confirm(
                    f"Continue job '{entry.name}' run {earlier} on profile '{name}'?"
                ):
                    return JobOutcome(FAILED, earlier, name, "declined")
                rep = await go(False, earlier)
                return JobOutcome(
                    _status_of(rep.status, rep.ok),
                    rep.run_id,
                    name,
                    "; ".join(rep.errors[:2]),
                    totals=rep.totals(),
                )
            rep = await go(True)
            if reason:
                emit(f"  [bold yellow]{entry.name}: {escape(read_only_notice(rep))}[/bold yellow]")
                return JobOutcome(
                    _status_of(rep.status, rep.ok),
                    rep.run_id,
                    name,
                    "; ".join(rep.errors[:2])
                    or f"read-only: ran as a dry run, nothing written ({', '.join(rep.read_only)})",
                    totals=rep.totals(),
                )
            if dry_run:
                return JobOutcome(
                    _status_of(rep.status, rep.ok),
                    rep.run_id,
                    name,
                    "; ".join(rep.errors[:2]),
                    totals=rep.totals(),
                )
            if rep.status == STOPPED:
                return JobOutcome(STOPPED, rep.run_id, name, "stopped while planning")
            if not rep.ok:
                return JobOutcome(
                    FAILED,
                    rep.run_id,
                    name,
                    "dry run found errors: " + "; ".join(rep.errors[:2]),
                )
            if not yes:
                summary = ", ".join(f"{k} {v}" for k, v in rep.totals().items() if v) or "nothing"
                if not typer.confirm(
                    f"Job '{entry.name}' plans: {summary}. Run it on profile '{name}'?"
                ):
                    return JobOutcome(FAILED, rep.run_id, name, "declined")
            rep = await go(False)
        except JobRefused as e:
            return JobOutcome(FAILED, None, name, f"refused: {e}")
        return JobOutcome(
            _status_of(rep.status, rep.ok),
            rep.run_id,
            name,
            "; ".join(rep.errors[:2]),
            totals=rep.totals(),
        )

    return run_one


def make_flow_runner(
    *,
    profile: str | None,
    dry_run: bool,
    yes: bool,
    env: str | None,
    logs: Path | None,
    emit: Any,
    control: RunControl | None = None,
):
    """Runs a flow entry with `execute_flow` (a flow run of its own); while it runs, pausing,
    resuming or stopping the orchestration does the same to the flow."""
    from d365tool.cli.flows import profile_for
    from d365tool.jobs.flow_runner import (
        FlowError,
        FlowOptions,
        FlowRun,
        default_launcher,
        execute_flow,
        load_environment,
    )
    from d365tool.jobs.flow_validate import connection_kinds, validate_flow

    async def run_one(entry: JobEntry) -> JobOutcome:
        flow = entry.flow
        base = entry.path.resolve().parent
        try:
            environment = load_environment(base, env) if env else None
            pname = profile_for(flow, profile, environment.profile if environment else None)
        except (FlowError, ConfigError) as e:
            return JobOutcome(FAILED, None, None, str(e))
        errors = [
            f"{f.where}: {f.message}"
            for f in validate_flow(flow, base_dir=base, connections=connection_kinds())
            if f.level == "error"
        ]
        if errors:
            return JobOutcome(FAILED, None, pname, "; ".join(errors[:2]))
        from d365tool.jobs.writesummary import flow_summary

        dry, reason = dry_run, None
        if not dry:
            writes = flow_summary(
                flow,
                base,
                profile or (environment.profile if environment else None) or flow.profile,
                override=profile,
            )
            if writes.read_only and writes.nothing_to_confirm:
                emit(
                    f"  [bold yellow]{entry.name}: {', '.join(writes.read_only)} is read-only: "
                    "tasks that write to it run as dry runs; tasks that only write local files "
                    "run for real[/bold yellow]"
                )
            elif writes.read_only and not writes.blocking:
                # A real run on a read-only environment runs as a dry run (also scheduled).
                dry, reason = True, "read_only"
                emit(
                    f"  [bold yellow]{entry.name}: {', '.join(writes.read_only)} is read-only, so "
                    "the flow runs as a dry run; nothing is written[/bold yellow]"
                )
        earlier = None if dry else _earlier_run(control, entry)
        if earlier is not None:
            if pname is None:
                earlier = None
            else:
                with open_store(pname) as store:
                    if not resumable_run(store, earlier, "flow", flow.flow):
                        earlier = None
        if not dry and not yes:
            what = f"Continue flow '{entry.name}' run {earlier}" if earlier else "Run flow"
            if earlier is None:
                what += f" '{entry.name}'"
            where = f" in environment '{env}'" if env else ""
            if not typer.confirm(f"{what} for real{where}?"):
                return JobOutcome(FAILED, earlier, pname, "declined")
        if earlier is not None:
            emit(f"  {entry.name}: continuing flow run {earlier}")
        opts = FlowOptions(
            dry_run=dry,
            dry_reason=reason,
            env=env,
            base_dir=base,
            log_root=logs,
            profile=profile or (environment.profile if environment else None),
            environment=environment,
        )
        holder: dict[str, RunControl] = {}

        def on_control(c: RunControl) -> None:
            holder["flow"] = c
            if control is not None and isinstance(c.run_id, int):
                control.checkpoint(entry.node, {"run_id": c.run_id, "dry_run": dry})

        done = asyncio.Event()
        follow = (
            asyncio.create_task(follow_control(control, holder, entry.node, done))
            if control is not None
            else None
        )
        try:
            rep = await execute_flow(
                flow,
                FlowRun(
                    path=entry.path.resolve(),
                    options=opts,
                    profile_name=pname,
                    resume=earlier,
                    launcher=default_launcher(profile_override=profile),
                    on_event=lambda m: emit(f"  [dim]{entry.name}: {escape(m)}[/dim]"),
                    on_control=on_control,
                ),
            )
        except FlowError as e:
            return JobOutcome(FAILED, earlier, pname, str(e))
        finally:
            done.set()
            if follow is not None:
                await follow
        status = {"succeeded": PLANNED if rep.dry_run else OK, "stopped": STOPPED}.get(
            rep.status, FAILED
        )
        message = "; ".join(rep.errors[:2])
        if reason and not message:
            message = "read-only: ran as a dry run, nothing written"
        return JobOutcome(
            status,
            rep.run_id if isinstance(rep.run_id, int) else None,
            pname,
            message,
        )

    return run_one


async def follow_control(
    parent: RunControl, holder: dict[str, RunControl], node: str, done: asyncio.Event
) -> None:
    """Pass the orchestration's pause / resume / stop on to the flow run in `holder`."""
    while not done.is_set():
        child = holder.get("flow")
        state = parent.state
        if child is not None and state in (RunState.PAUSING, RunState.PAUSED):
            child.command("pause")
            gate = asyncio.create_task(parent.gate(node))
            waiter = asyncio.create_task(done.wait())
            await asyncio.wait({gate, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if not gate.done():
                gate.cancel()
                waiter.cancel()
                return
            waiter.cancel()
            try:
                gate.result()
            except RunStopped:
                child.command("stop")
                return
            child.command("resume")
            continue
        if child is not None and state in (RunState.STOPPING, RunState.STOPPED):
            child.command("stop")
            return
        try:
            await asyncio.wait_for(done.wait(), 0.25)
        except TimeoutError:
            pass


def make_runner(
    *,
    profile: str | None,
    dry_run: bool,
    strict: bool,
    yes: bool,
    force: bool,
    logs: Path | None,
    emit: Any,
    env: str | None = None,
    control: RunControl | None = None,
):
    """Runs one entry: jobs with `make_job_runner`, flows with `make_flow_runner`."""
    jobs = make_job_runner(
        profile=profile,
        dry_run=dry_run,
        strict=strict,
        yes=yes,
        force=force,
        logs=logs,
        emit=emit,
        control=control,
    )
    flows = make_flow_runner(
        profile=profile, dry_run=dry_run, yes=yes, env=env, logs=logs, emit=emit, control=control
    )

    async def run_one(entry: JobEntry) -> JobOutcome:
        return await (flows if entry.kind == "flow" else jobs)(entry)

    return run_one


def _table(results: dict[str, JobOutcome], title: str) -> Table:
    t = Table(title=title)
    for c in ("Job / flow", "Status", "Run", "Profile", "Seconds", "Totals", "Message"):
        t.add_column(c)
    colours = {
        "ok": "green",
        "planned": "green",
        "completed_with_errors": "yellow",
        "failed": "red",
        "skipped": "red",
        "stopped": "yellow",
    }
    for n, o in results.items():
        c = colours.get(o.status, "white")
        totals = ", ".join(f"{k} {v}" for k, v in o.totals.items() if v)
        t.add_row(
            n,
            f"[{c}]{o.status}[/{c}]",
            str(o.run_id or ""),
            o.profile or "",
            f"{o.seconds:.1f}" if o.seconds else "",
            totals,
            escape(o.message)[:80],
        )
    return t


def summary_text(results: dict[str, JobOutcome], status: str, orch_id: int | None) -> str:
    lines = [f"Orchestration {orch_id or ''}: {status}"]
    for n, o in results.items():
        extra = f" - {o.message}" if o.message else ""
        lines.append(f"{n}: {o.status}{extra}")
    return "\n".join(lines)


def execute_run_all(
    sources: list[Path],
    *,
    profile: str | None = None,
    dry_run: bool = False,
    continue_on_error: bool = False,
    strict: bool = False,
    yes: bool = False,
    force: bool = False,
    resume: int | None = None,
    logs: Path | None = None,
    log_file: Path | None = None,
    lock: Path | None = None,
    notify: Path | None = None,
    env: str | None = None,
) -> int:
    log_fh: TextIO | None = None
    file_console: Console | None = None
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_fh = log_file.open("a", encoding="utf-8")
        file_console = Console(file=log_fh, width=140, highlight=False)

    def emit(msg: str) -> None:
        console.print(msg, soft_wrap=True)
        if file_console:
            file_console.print(f"{datetime.now():%H:%M:%S} {msg}", soft_wrap=True)

    try:
        with _lock(lock):
            return _execute(
                sources,
                emit,
                file_console,
                profile=profile,
                dry_run=dry_run,
                continue_on_error=continue_on_error,
                strict=strict,
                yes=yes,
                force=force,
                resume=resume,
                logs=logs,
                notify=notify,
                env=env,
            )
    except LockHeld as e:
        emit(f"[yellow]Skipped:[/yellow] {e}")
        return LOCKED_EXIT
    finally:
        if log_fh:
            log_fh.close()


class _lock:
    def __init__(self, path: Path | None):
        self._lock = RunLock(path) if path else None

    def __enter__(self) -> None:
        if self._lock:
            self._lock.acquire()

    def __exit__(self, *exc: object) -> None:
        if self._lock:
            self._lock.release()


def refuse_mismatches(plan: list[JobEntry], profile: str | None, done: set[str]) -> None:
    """Refuse the whole real run, before any job starts, when a job (or a flow's job task)
    would read or write another environment than its own (`jobs.envguard`)."""
    from d365tool.jobs import envguard

    lines: list[str] = []
    for entry in plan:
        if entry.name in done or not entry.enabled:
            continue
        if entry.flow is not None:
            flow = entry.flow
            tasks = envguard.flow_tasks(
                flow, entry.path.resolve().parent, profile or flow.profile, override=profile
            )
            lines += [
                f"{entry.name}, task {t.path}: {m.message}" for t in tasks for m in t.blocking
            ]
            continue
        assert entry.job is not None
        try:
            name, prof = _job_profile(entry, profile)
        except ConfigError:
            continue
        found = envguard.run_mismatches(
            entry.job, name, base_dir=entry.path.resolve().parent, run_config=prof
        )
        lines += [f"{entry.name}: {m.message}" for m in envguard.blocking(entry.job, found)]
    if lines:
        raise OrchestrationError(
            "environment mismatch, nothing was run:\n- "
            + "\n- ".join(lines)
            + f"\nA job that copies between environments on purpose says `{envguard.OPT_IN}`."
        )


def _execute(
    sources: list[Path],
    emit: Any,
    file_console: Console | None,
    *,
    profile: str | None,
    dry_run: bool,
    continue_on_error: bool,
    strict: bool,
    yes: bool,
    force: bool,
    resume: int | None,
    logs: Path | None,
    notify: Path | None,
    env: str | None = None,
) -> int:
    try:
        notify_cfg = load_notify_config(notify) if notify else None
        paths = discover(sources) if sources else []
        entries = load_entries(paths) if paths else []
        orch_profile = profile
        if resume is not None:
            name, _ = load_profile(profile)
            with open_store(name) as store:
                mark_interrupted(store)
                saved_paths, prior = load_orchestration(store, resume)
                saved = orchestration_detail(store, resume)
                ctl = store.control_get(resume)
                if ctl is not None and RunState(ctl["state"]) in ACTIVE:
                    raise OrchestrationError(
                        f"orchestration {resume} is still {ctl['state']}; "
                        f"stop it first (d365 runs stop {resume})"
                    )
            paths = saved_paths
            entries = load_entries(paths)
            already = completed_names(prior)
            env = env or saved.get("env")
        else:
            if not entries:
                raise OrchestrationError("no jobs given")
            first = _job_profile(entries[0], orch_profile)[0]
            name = first
            prior, already = {}, set()
        plan = order(entries)
        if not dry_run:
            refuse_mismatches(plan, orch_profile, already)
    except (OrchestrationError, ConfigError) as e:
        raise fail(str(e)) from None

    emit(f"Order: {' -> '.join(e.name for e in plan)}")
    if already:
        emit(f"Resuming orchestration {resume}: skipping {', '.join(sorted(already))}")

    started = time.time()
    n_flows = sum(1 for e in plan if e.kind == "flow")
    n_jobs = len(plan) - n_flows
    target = f"{n_jobs} job{'s' * (n_jobs != 1)}" + (
        f", {n_flows} flow{'s' * (n_flows != 1)}" if n_flows else ""
    )
    with open_store(name) as store:
        mark_interrupted(store)
        cdetail = {
            "jobs": [str(p.resolve()) for p in paths],
            "profile": name,
            "dry_run": dry_run,
            "env": env,
        }
        if resume is not None:
            orch_id = resume
            control = StoreRunControl(store, orch_id, kind="orchestration", detail=cdetail)
        else:
            control = StoreRunControl.start(store, "orchestration", target, detail=cdetail)
            orch_id = int(control.run_id)

        def progress(results: dict[str, JobOutcome]) -> None:
            save_progress(store, orch_id, detail_json(paths, results, dry_run, env))

        runner = make_runner(
            profile=orch_profile,
            dry_run=dry_run,
            strict=strict,
            yes=yes,
            force=force,
            logs=logs,
            emit=emit,
            env=env,
            control=control,
        )
        cancelled: list[bool] = []

        def stop(why: str) -> None:
            emit(f"[yellow]Stop requested ({why}); stopping at the next step.[/yellow]")
            control.command("stop")

        def interrupted() -> dict[str, JobOutcome]:
            cancelled.append(True)
            return {}

        async def orchestrate() -> dict[str, JobOutcome]:
            return await stoppable(
                lambda: run_orchestration(
                    entries,
                    _announce(runner, emit),
                    continue_on_error=continue_on_error,
                    already_done=already,
                    on_update=progress,
                    prior=prior,
                    control=control,
                ),
                stop,
                interrupted,
            )

        try:
            results = arun(orchestrate())
        except BaseException:
            control.close()  # leaves the orchestration interrupted, so it can be resumed
            raise
        if cancelled:
            control.close()
            emit(
                "[yellow]Interrupted.[/yellow] "
                f"Resume with: d365 run-all --resume {orch_id} --profile {name}"
            )
            return 1
        status, code = overall(results)
        failed = sum(1 for o in results.values() if o.status == FAILED)
        store.finish_run(
            orch_id, status, rows_failed=failed, detail=detail_json(paths, results, dry_run, env)
        )
        control.finish(FINAL_STATE.get(status, RunState.FAILED))

    title = f"run-all {orch_id} ({status})"
    console.print(_table(results, title))
    if file_console:
        file_console.print(_table(results, title))
    if code:
        emit(f"Resume with: d365 run-all --resume {orch_id} --profile {name}")
    if notify_cfg:
        problems = notify_run(
            notify_cfg,
            title=f"d365 run-all {orch_id} on {name}",
            ok=code == 0,
            summary=summary_text(results, status, orch_id) + f"\nTook {time.time() - started:.0f}s",
        )
        for p in problems:
            emit(f"[yellow]Notification failed:[/yellow] {escape(p)}")
    return code


def _announce(runner: Any, emit: Any):
    async def inner(entry: JobEntry) -> JobOutcome:
        emit(f"Running {entry.name} ({entry.path.name})")
        out = await runner(entry)
        emit(f"  {entry.name}: {out.status}")
        return out

    return inner


def run_all(
    sources: Annotated[
        list[Path] | None, typer.Argument(help="Folder of job / flow files, or such files")
    ] = None,
    profile: ProfileOpt = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Plan every job; write nothing")
    ] = False,
    continue_on_error: Annotated[
        bool,
        typer.Option("--continue-on-error", help="Keep going; skip only dependants of failures"),
    ] = False,
    strict: Annotated[
        bool, typer.Option("--strict", help="Treat safety warnings as errors")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask before real runs")] = False,
    force: Annotated[bool, typer.Option("--force", help="Run jobs marked enabled: false")] = False,
    resume: Annotated[
        int | None, typer.Option("--resume", help="Resume orchestration ID, skipping finished jobs")
    ] = None,
    logs: Annotated[Path | None, typer.Option(help="Run log folder root (default ./logs)")] = None,
    log_file: Annotated[Path | None, typer.Option(help="Also append the run output here")] = None,
    lock: Annotated[Path | None, typer.Option(help="Lock file; a second run exits with 3")] = None,
    notify: Annotated[
        Path | None, typer.Option(help="YAML with notify: settings (webhook / email)")
    ] = None,
    env: Annotated[
        str | None,
        typer.Option(
            "--env", "-e", help="Environment for flows: environments/<env>.yaml (jobs ignore it)"
        ),
    ] = None,
) -> None:
    """Run several jobs and flows in `after:` order (a job's `after:` may name a flow). Pause,
    resume or stop it with `d365 runs pause|resume|stop ID`. Exit 0 ok, 1 an entry failed,
    was skipped or the run was stopped, 2 rows had errors, 3 another run holds the lock."""
    code = execute_run_all(
        sources or [],
        profile=profile,
        dry_run=dry_run,
        continue_on_error=continue_on_error,
        strict=strict,
        yes=yes,
        force=force,
        resume=resume,
        logs=logs,
        log_file=log_file,
        lock=lock,
        notify=notify,
        env=env,
    )
    raise typer.Exit(code)
