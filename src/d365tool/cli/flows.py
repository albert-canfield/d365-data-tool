"""`d365 flow run` and `d365 flow validate`: control flows (loops, branches, tasks)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Any

import typer
import yaml
from pydantic import ValidationError
from rich.markup import escape
from rich.table import Table

from d365tool.asyncutil import stoppable
from d365tool.cli._common import ProfileOpt, console, fail
from d365tool.cli._common import run as arun
from d365tool.cli.jobs import VarOpt, parse_vars
from d365tool.config import ConfigError, get_profile
from d365tool.jobs.execution import RunControl
from d365tool.jobs.flow_models import Flow
from d365tool.jobs.flow_runner import (
    FlowError,
    FlowOptions,
    FlowReport,
    FlowRun,
    FlowRunner,
    default_launcher,
    execute_flow,
    load_environment,
    load_flow,
)
from d365tool.jobs.flow_validate import connection_kinds, validate_flow
from d365tool.jobs.writesummary import flow_summary

app = typer.Typer(no_args_is_help=True)

EnvOpt = Annotated[
    str | None,
    typer.Option("--env", "-e", help="Environment: param values from environments/<env>.yaml"),
]


def _load(path: Path) -> Flow:
    if not path.exists():
        raise fail(f"{path}: no such file")
    try:
        return load_flow(path)
    except ValidationError as e:
        msgs = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
        raise fail(f"{path}: {msgs}") from None
    except (ValueError, yaml.YAMLError) as e:
        raise fail(f"{path}: {e}") from None


def _job_loader(p: Path) -> Any:
    from d365tool.jobs import load_job

    return load_job(p)


def profile_for(flow: Flow, profile: str | None, env_profile: str | None) -> str | None:
    """The profile whose store records the run: --profile, the environment's, the flow's,
    else the default one (None when no profile is configured)."""
    try:
        return get_profile(profile or env_profile or flow.profile)[0]
    except ConfigError:
        if profile:
            raise
        return None


def report_table(rep: FlowReport) -> Table:
    t = Table(title=f"flow {rep.flow} · run {rep.run_id} ({rep.status})")
    for c in ("Task", "Type", "Status", "Tries", "Message"):
        t.add_column(c)
    colours = {"succeeded": "green", "failed": "red", "skipped": "yellow", "stopped": "yellow"}
    for path, r in rep.tasks.items():
        c = colours.get(r.status, "white")
        t.add_row(
            escape(path),
            r.type,
            f"[{c}]{r.status}[/{c}]",
            str(r.attempts or ""),
            escape(r.message)[:90],
        )
    return t


async def _watch(holder: dict[str, Any], done: asyncio.Event) -> None:
    """Print breakpoint / pause events while the flow runs (they need a command to go on)."""
    since = 0
    while not done.is_set():
        ctl = holder.get("control")
        if ctl is not None:
            if hasattr(ctl, "events") and callable(ctl.events):
                items = ctl.events(since)
                for eid, ev in items:
                    since = eid
                    _say(ev, ctl)
            else:
                evs = getattr(ctl, "events", [])
                for ev in evs[since:]:
                    _say(ev, ctl)
                since = len(evs)
        try:
            await asyncio.wait_for(done.wait(), 0.5)
        except TimeoutError:
            pass


def _say(ev: Any, ctl: RunControl) -> None:
    if ev.kind == "breakpoint_hit":
        console.print(
            f"[yellow]Paused at breakpoint {escape(str(ev.node))}.[/yellow] Continue with "
            f"`d365 runs resume {ctl.run_id}`, step with `d365 runs step {ctl.run_id}`.",
            soft_wrap=True,
        )
    elif ev.kind == "paused":
        console.print(f"[yellow]Paused at {escape(str(ev.node))}.[/yellow]", soft_wrap=True)


@app.command("run")
def run(
    flow_file: Annotated[Path, typer.Argument(help="Flow YAML file")],
    env: EnvOpt = None,
    var: VarOpt = None,
    profile: ProfileOpt = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Plan only: jobs dry-run; nothing is written")
    ] = False,
    resume: Annotated[
        int | None, typer.Option("--resume", help="Continue run ID from its first unfinished task")
    ] = None,
    breakpoint: Annotated[
        list[str] | None,
        typer.Option("--breakpoint", "-b", help="Hold before this node, e.g. task:load/import"),
    ] = None,
    logs: Annotated[Path | None, typer.Option(help="Log folder root (default ./logs)")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation")] = False,
    local_only: Annotated[
        bool,
        typer.Option(
            "--local-only",
            help="Every job task writes only local files: Dataverse, F&O and Business "
            "Central destinations write change files instead",
        ),
    ] = False,
    apply_dry_run: Annotated[
        int | None,
        typer.Option(
            "--apply-dry-run",
            metavar="FLOW_RUN_ID",
            help="Write what flow dry run FLOW_RUN_ID reviewed: each job task applies its "
            "job's dry run in it (sources not read again; each record written only if "
            "unchanged since the review)",
        ),
    ] = None,
    max_age: Annotated[
        float | None,
        typer.Option(
            "--max-age",
            metavar="HOURS",
            help="With --apply-dry-run: the oldest flow dry run to apply (default 24 hours)",
        ),
    ] = None,
) -> None:
    """Run a flow. Exit 0 succeeded, 1 failed or stopped (resume with --resume). When a job
    task writes to a read-only environment the flow runs as a dry run, and says so.

    --apply-dry-run ID writes what that flow dry run reviewed: every job task writes its
    job's reviewed plan (refused when the flow file changed, in another environment, older
    than --max-age hours or applied before); the flow's other tasks run as in a real run."""
    flow = _load(flow_file)
    if apply_dry_run is not None and (dry_run or local_only or resume is not None):
        raise fail("--apply-dry-run writes for real: not with --dry-run, --local-only or --resume")
    if max_age is not None and apply_dry_run is None:
        raise fail("--max-age goes with --apply-dry-run")
    base = flow_file.resolve().parent
    try:
        environment = load_environment(base, env) if env else None
        pname = profile_for(flow, profile, environment.profile if environment else None)
    except (FlowError, ConfigError) as e:
        raise fail(str(e)) from None
    if not flow.enabled:
        raise fail(f"flow {flow.flow} is disabled (enabled: false)")
    findings = validate_flow(flow, base_dir=base, connections=connection_kinds())
    errors = [f for f in findings if f.level == "error"]
    if errors:
        for f in errors:
            console.print(f"[red]error[/red] {escape(f.where)}: {escape(f.message)}")
        raise fail(f"{len(errors)} error(s) in flow {flow.flow}; nothing was run")
    reason = None
    if not dry_run and not local_only:
        writes = flow_summary(
            flow,
            base,
            profile or (environment.profile if environment else None) or flow.profile,
            override=profile,
        )
        if writes.read_only and writes.nothing_to_confirm and apply_dry_run is None:
            # Nothing can reach a writable environment or leave the machine: tasks writing to
            # read-only environments run dry by themselves, the others write their local files.
            console.print(
                f"[bold yellow]{escape(', '.join(writes.read_only))} is read-only: tasks that "
                "write to it run as dry runs; tasks that only write local files run for "
                "real.[/bold yellow]",
                soft_wrap=True,
            )
            yes = True
        elif writes.read_only and not writes.blocking:
            if apply_dry_run is not None:
                raise fail(
                    "an environment this flow writes to is read-only; a reviewed plan is "
                    "applied only where writes are allowed"
                )
            # A real run asked for on a read-only environment runs as a dry run.
            dry_run, reason = True, "read_only"
        elif not yes:
            console.print(writes.text(), soft_wrap=True, markup=False, highlight=False)
            if writes.problems:
                raise fail("nothing was run")
    if apply_dry_run is not None:
        _precheck_apply(flow, flow_file, pname, apply_dry_run, env, max_age)
    if not dry_run and not local_only and not yes:
        if apply_dry_run is not None:
            question = (
                f"Write what flow dry run {apply_dry_run} reviewed, for real"
                + (f" in environment '{env}'" if env else "")
                + "? Each job task writes its reviewed plan; records changed since the "
                "review are not written."
            )
        else:
            question = (
                f"Run flow '{flow.flow}' for real"
                + (f" in environment '{env}'" if env else "")
                + "? Its jobs write data (use --dry-run to plan first)."
            )
        typer.confirm(question, abort=True)
    opts = FlowOptions(
        dry_run=dry_run,
        dry_reason=reason,
        local_only=local_only,
        env=env,
        vars=parse_vars(var),
        base_dir=base,
        log_root=logs,
        profile=profile or (environment.profile if environment else None),
        environment=environment,
        apply_dry_run=apply_dry_run,
        apply_max_age=max_age,
    )
    holder: dict[str, Any] = {}

    def event(msg: str) -> None:
        console.print(msg, style="dim", soft_wrap=True, markup=False, highlight=False)

    async def go() -> FlowReport:
        done = asyncio.Event()
        watcher = asyncio.create_task(_watch(holder, done))
        runners: list[FlowRunner] = []

        def stop(why: str) -> None:
            if runners:
                runners[0].request_stop(why)

        try:
            return await stoppable(
                lambda: execute_flow(
                    flow,
                    FlowRun(
                        path=flow_file.resolve(),
                        options=opts,
                        profile_name=pname,
                        resume=resume,
                        breakpoints=list(breakpoint or []),
                        launcher=default_launcher(profile_override=profile),
                        on_event=event,
                        on_control=lambda c: holder.__setitem__("control", c),
                        on_runner=runners.append,
                    ),
                ),
                stop,
                lambda: runners[0].report if runners else None,
            )
        finally:
            done.set()
            await watcher

    try:
        rep = arun(go())
    except FlowError as e:
        raise fail(str(e)) from None
    console.print(report_table(rep))
    for e in rep.errors:
        console.print(f"[red]{escape(e)}[/red]", soft_wrap=True)
    for w in rep.warnings:
        console.print(f"[yellow]{escape(w)}[/yellow]", soft_wrap=True)
    if rep.dry_reason == "read_only":
        console.print(
            "[bold yellow]An environment this flow writes to is read-only, so this ran as a "
            "dry run. Nothing was written."
            + (f" Review: {escape(rep.review_file)}" if rep.review_file else "")
            + "[/bold yellow]",
            soft_wrap=True,
        )
    elif rep.review_file:
        console.print(f"Review: {rep.review_file}", soft_wrap=True, markup=False)
    if rep.status == "succeeded":
        console.print(f"[green]Flow {escape(flow.flow)} {rep.status}.[/green] Log: {rep.log_dir}")
        if rep.dry_run and not rep.local_only and isinstance(rep.run_id, int):
            console.print(
                f"Write exactly what it reviewed: d365 flow run {flow_file} --apply-dry-run "
                f"{rep.run_id}" + (f" --env {env}" if env else ""),
                soft_wrap=True,
                markup=False,
            )
        raise typer.Exit(0)
    if isinstance(rep.run_id, int):
        console.print(
            f"Resume with: d365 flow run {flow_file} --resume {rep.run_id}"
            + (f" --env {env}" if env else "")
            + (f" --profile {pname}" if pname else ""),
            soft_wrap=True,
        )
    raise typer.Exit(1)


def _precheck_apply(
    flow: Flow,
    flow_file: Path,
    pname: str | None,
    run_id: int,
    env: str | None,
    max_age: float | None,
) -> None:
    """Refuse at once a flow dry run that can't be applied (the run checks again)."""
    from d365tool.jobs import reviewed
    from d365tool.store import open_store

    if pname is None:
        raise fail("applying a flow dry run needs a profile (its store keeps the runs)")
    with open_store(pname) as store:
        try:
            reviewed.flow_tasks(
                store,
                run_id,
                flow.flow,
                flow_file.resolve(),
                env=env,
                max_age_hours=reviewed.DEFAULT_MAX_AGE_HOURS if max_age is None else max_age,
            )
        except reviewed.ApplyRefused as e:
            raise fail(f"Refused: {e}") from None


@app.command("validate")
def validate(
    flow_file: Annotated[Path, typer.Argument(help="Flow YAML file")],
    env: EnvOpt = None,
    offline: Annotated[
        bool, typer.Option("--offline", help="Don't check data connections or job files")
    ] = False,
) -> None:
    """Check a flow: task names, precedence (unknown tasks, cycles), expressions, variables,
    data connections and the job files it runs."""
    flow = _load(flow_file)
    base = flow_file.resolve().parent
    if env:
        try:
            load_environment(base, env)
        except FlowError as e:
            raise fail(str(e)) from None
    findings = validate_flow(
        flow,
        base_dir=base,
        connections=None if offline else connection_kinds(),
        load_job=None if offline else _job_loader,
    )
    errors = [x for x in findings if x.level == "error"]
    for x in findings:
        colour = "red" if x.level == "error" else "yellow"
        console.print(
            f"[{colour}]{x.level}[/{colour}] {escape(x.where)}: {escape(x.message)}",
            soft_wrap=True,
        )
    if errors:
        console.print(f"[red]{len(errors)} error(s)[/red] in flow {flow.flow}.")
        raise typer.Exit(1)
    console.print(
        f"[green]OK[/green]: flow {flow.flow} is valid; {len(findings)} warning(s), "
        f"{len(flow.tasks)} top-level task(s)."
    )
