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
) -> None:
    """Run a flow. Exit 0 succeeded, 1 failed or stopped (resume with --resume). When a job
    task writes to a read-only environment the flow runs as a dry run, and says so."""
    flow = _load(flow_file)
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
        if writes.read_only and not writes.blocking:
            # A real run asked for on a read-only environment runs as a dry run.
            dry_run, reason = True, "read_only"
        elif not yes:
            console.print(writes.text(), soft_wrap=True, markup=False, highlight=False)
            if writes.problems:
                raise fail("nothing was run")
    if not dry_run and not local_only and not yes:
        typer.confirm(
            f"Run flow '{flow.flow}' for real"
            + (f" in environment '{env}'" if env else "")
            + "? Its jobs write data (use --dry-run to plan first).",
            abort=True,
        )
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
        raise typer.Exit(0)
    if isinstance(rep.run_id, int):
        console.print(
            f"Resume with: d365 flow run {flow_file} --resume {rep.run_id}"
            + (f" --env {env}" if env else "")
            + (f" --profile {pname}" if pname else ""),
            soft_wrap=True,
        )
    raise typer.Exit(1)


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
