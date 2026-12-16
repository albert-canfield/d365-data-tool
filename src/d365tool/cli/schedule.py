"""`d365 schedule`: install OS-native schedules that run job sets."""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from d365tool.cli._common import ProfileOpt, console, fail
from d365tool.cli.runall import execute_run_all
from d365tool.config import ConfigError
from d365tool.jobs.orchestrate import OrchestrationError, discover, load_entries, order
from d365tool.notify import load_notify_config
from d365tool.schedule import install as inst
from d365tool.schedule.cron import CronError, CronExpr
from d365tool.schedule.spec import (
    ScheduleSpec,
    build_command,
    check_name,
    delete_spec,
    list_specs,
    load_spec,
    lock_path,
    log_path,
    runs_root,
    save_spec,
)

app = typer.Typer(no_args_is_help=True)


def _next(cron: str, n: int = 3) -> list[str]:
    return [t.strftime("%Y-%m-%d %H:%M") for t in CronExpr.parse(cron).next_runs(datetime.now(), n)]


@app.command("add")
def add(
    name: Annotated[str, typer.Argument(help="Schedule name")],
    jobs: Annotated[list[Path], typer.Option("--jobs", help="Job folder or files (repeatable)")],
    cron: Annotated[str, typer.Option(help='Five-field cron expression, e.g. "0 2 * * *"')],
    profile: ProfileOpt = None,
    notify_file: Annotated[
        Path | None, typer.Option(help="YAML with notify: settings (webhook / email)")
    ] = None,
    dry_install: Annotated[
        bool, typer.Option("--dry-install", help="Print what would be installed; change nothing")
    ] = False,
    force: Annotated[bool, typer.Option("--force", help="Replace an existing schedule")] = False,
    unattended: Annotated[
        bool,
        typer.Option(
            "--unattended",
            help="Run whether you're signed in or not (Windows S4U; needs a certificate, "
            "managed or workload identity sign-in)",
        ),
    ] = False,
    wake: Annotated[
        bool, typer.Option("--wake", help="Wake the computer for each run (Windows)")
    ] = False,
) -> None:
    """Create a schedule and install it with launchd (macOS), crontab (Linux) or Task Scheduler."""
    try:
        check_name(name)
        expr = CronExpr.parse(cron)
        paths = [p.resolve() for p in discover(jobs)]
        order(load_entries(paths))
        notify = load_notify_config(notify_file) if notify_file else None
    except (CronError, ConfigError, OrchestrationError) as e:
        raise fail(str(e)) from None
    if not dry_install and not force and name in {s.name for s in list_specs()}:
        raise fail(f"Schedule '{name}' exists; use --force to replace it.")
    spec = ScheduleSpec(
        name=name,
        jobs=[str(p) for p in paths],
        cron=expr.text,
        profile=profile,
        notify=notify,
        unattended=unattended,
        wake=wake,
    )
    try:
        plan = inst.plan_install(spec)
    except (CronError, ConfigError) as e:
        raise fail(str(e)) from None
    console.print(f"Next runs: {', '.join(_next(cron))}")
    if dry_install:
        console.print(f"Would install on {plan.os}: {plan.target}")
        console.print(escape(plan.content), soft_wrap=True, markup=False, highlight=False)
        for s in plan.steps:
            console.print(f"  {escape(s)}")
        for n in plan.notes:
            console.print(f"Note: {escape(n)}", soft_wrap=True)
        console.print(f"Command: {escape(' '.join(build_command(spec)))}", soft_wrap=True)
        return
    save_spec(spec)
    try:
        inst.install(spec)
    except (subprocess.CalledProcessError, OSError) as e:
        delete_spec(name)
        detail = getattr(e, "stderr", "") or e
        raise fail(f"Install failed: {detail}") from None
    console.print(f"Installed schedule [bold]{name}[/bold] ({plan.os}: {plan.target}).")
    console.print(f"Logs: {log_path(name)}", soft_wrap=True)


@app.command("list")
def list_() -> None:
    """List schedules."""
    specs = list_specs()
    if not specs:
        console.print("No schedules. Add one with `d365 schedule add`.")
        return
    t = Table("Name", "Cron", "Jobs", "Profile", "Installed", "Next run")
    for s in specs:
        try:
            installed = "yes" if inst.is_installed(s.name) else "no"
            nxt = _next(s.cron, 1)[0]
        except (OSError, CronError):
            installed, nxt = "?", ""
        t.add_row(s.name, s.cron, str(len(s.jobs)), s.profile or "", installed, nxt)
    console.print(t)


@app.command("show")
def show(name: str) -> None:
    """Show one schedule, its next runs and the command it runs."""
    try:
        spec = load_spec(name)
    except ConfigError as e:
        raise fail(str(e)) from None
    t = Table(show_header=False)
    t.add_column(style="bold")
    t.add_column()
    t.add_row("Name", spec.name)
    t.add_row("Cron", spec.cron)
    t.add_row("Next runs", ", ".join(_next(spec.cron, 5)))
    t.add_row("Profile", spec.profile or "(from jobs / default)")
    t.add_row("Jobs", "\n".join(spec.jobs))
    t.add_row("Notify", ", ".join(spec.notify.on) if spec.notify else "no")
    t.add_row("Command", escape(" ".join(build_command(spec))))
    t.add_row("Log", str(log_path(name)))
    t.add_row("Lock", str(lock_path(name)))
    console.print(t)


@app.command("remove")
def remove(name: str) -> None:
    """Uninstall a schedule and delete its definition."""
    try:
        load_spec(name)
        inst.uninstall(name)
    except ConfigError as e:
        raise fail(str(e)) from None
    except (subprocess.CalledProcessError, OSError) as e:
        raise fail(f"Uninstall failed: {e}") from None
    delete_spec(name)
    console.print(f"Removed schedule {name}.")


@app.command("run")
def run_now(
    name: str,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask before real runs")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Plan only")] = False,
) -> None:
    """Run a schedule's jobs now (same command, lock and log as the scheduler)."""
    try:
        spec = load_spec(name)
    except ConfigError as e:
        raise fail(str(e)) from None
    code = execute_run_all(
        [Path(p) for p in spec.jobs],
        profile=spec.profile,
        dry_run=dry_run,
        yes=yes,
        logs=runs_root(),
        log_file=log_path(name),
        lock=lock_path(name),
        notify=spec.file() if spec.notify else None,
    )
    raise typer.Exit(code)
