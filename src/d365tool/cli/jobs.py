"""`d365 run` and `d365 validate`: run or check a YAML job."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
import yaml
from pydantic import ValidationError
from rich.markup import escape

from d365tool.asyncutil import stoppable
from d365tool.cli._common import ProfileOpt, console, fail, load_profile, make_client
from d365tool.cli._common import run as arun
from d365tool.config import Profile
from d365tool.jobs import Job, load_job
from d365tool.jobs.report import print_report
from d365tool.jobs.runner import (
    LOCAL_ONLY_REPORT,
    JobRefused,
    JobReport,
    JobRunner,
    RunOptions,
    preflight,
    read_only_notice,
    run_job,
)
from d365tool.jobs.validate import PLACEHOLDER_PROFILE, Finding, validate_job
from d365tool.jobs.writesummary import (
    WriteSummary,
    job_summary,
    plan_summary,
    read_only_profiles,
)
from d365tool.metadata.cache import MetadataCache
from d365tool.metadata.models import EntityMeta, UnknownEntityError
from d365tool.store import open_store

VarOpt = Annotated[
    list[str] | None, typer.Option("--var", help="Override a job var: name=value (repeatable)")
]


def _load(path: Path) -> Job:
    if not path.exists():
        raise fail(f"{path}: no such file")
    try:
        return load_job(path)
    except ValidationError as e:
        msgs = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
        raise fail(f"{path}: {msgs}") from None
    except (ValueError, yaml.YAMLError) as e:
        raise fail(f"{path}: {e}") from None


def parse_vars(items: list[str] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items or []:
        k, sep, v = item.partition("=")
        if not sep or not k.strip():
            raise fail(f"--var expects name=value, got '{item}'")
        try:
            val = yaml.safe_load(v) if v.strip() else ""
        except yaml.YAMLError:
            val = v
        out[k.strip()] = val if isinstance(val, str | int | float | bool) or val is None else v
    return out


def _profile(job: Job, name: str | None) -> tuple[str, Profile]:
    if name is None and job.profile and job.profile.strip() != PLACEHOLDER_PROFILE:
        name = job.profile
    if name is None and job.profile and job.profile.strip() == PLACEHOLDER_PROFILE:
        raise fail("the job's profile is '<set me>'; pass --profile NAME")
    if name is None and not needs_environment(job):
        # Local files only: any environment will do, so don't make the user pick one.
        from d365tool.config import ConfigError, load_profiles
        from d365tool.ui.shell import pick_default_env

        try:
            name = pick_default_env(load_profiles())
        except ConfigError:
            name = None
    return load_profile(name)


def needs_environment(job: Job) -> bool:
    """Whether the job reads from or writes to Dataverse, F&O or Business Central."""
    from d365tool.jobs.models import (
        DATAVERSE_SOURCES,
        DataverseDestination,
        ODataDestination,
        ODataSource,
    )

    if any(isinstance(s, (*DATAVERSE_SOURCES, ODataSource)) for s in job.sources.values()):
        return True
    return any(isinstance(d, DataverseDestination | ODataDestination) for d in job.destinations)


async def _run(
    job: Job,
    name: str,
    prof: Profile,
    opts: RunOptions,
    verbose: bool = True,
    resume_from: int | None = None,
) -> JobReport:
    def event(msg: str) -> None:
        if verbose:
            console.print(msg, style="dim", soft_wrap=True, markup=False, highlight=False)

    runners: list[JobRunner] = []

    def stop(why: str) -> None:
        if runners:
            runners[0].request_stop(why)

    with open_store(name) as store:
        async with make_client(prof) as client:
            return await stoppable(
                lambda: run_job(
                    job,
                    profile_name=name,
                    profile=prof,
                    store=store,
                    client=client,
                    options=opts,
                    on_event=event,
                    resume_from=resume_from,
                    on_runner=runners.append,
                ),
                stop,
                lambda: runners[0].report if runners else None,
            )


def _exit(rep: JobReport) -> int:
    return {"ok": 0, "planned": 0, "completed_with_errors": 2, "stopped": 3}.get(rep.status, 1)


def run(
    job_file: Annotated[Path, typer.Argument(help="Job YAML file")],
    profile: ProfileOpt = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Read sources and plan every write; write nothing")
    ] = False,
    strict: Annotated[
        bool,
        typer.Option("--strict", help="Treat safety warnings (upserts with empty keys) as errors"),
    ] = False,
    var: VarOpt = None,
    max_records: Annotated[
        int | None, typer.Option(help="Refuse to write more than N records per destination")
    ] = None,
    logs: Annotated[Path | None, typer.Option(help="Log folder root (default ./logs)")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation")] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Run a job marked enabled: false; with --resume, accept a job changed in "
            "work already done (that work is redone)",
        ),
    ] = False,
    resume: Annotated[
        int | None,
        typer.Option(
            "--resume",
            metavar="RUN_ID",
            help="Continue a stopped, failed or interrupted run of this job where it was",
        ),
    ] = None,
    chunk_rows: Annotated[
        int | None,
        typer.Option(help="Rows a Dataverse destination plans and writes at a time"),
    ] = None,
    count_rows: Annotated[
        bool,
        typer.Option("--count-rows", help="Count Dataverse source rows first, for progress totals"),
    ] = False,
    full: Annotated[
        bool,
        typer.Option("--full", help="Change-tracking sources: ignore the stored token, read all"),
    ] = False,
    explain_steps: Annotated[
        bool,
        typer.Option(
            "--explain-steps",
            help="Print the SQL each step runs (transforms compiled) and stop; reads nothing "
            "from Dataverse",
        ),
    ] = False,
    local_only: Annotated[
        bool,
        typer.Option(
            "--local-only",
            help="Write only local files: Dataverse, F&O and Business Central destinations "
            "write change files (CSV) instead, nothing is sent to the environment",
        ),
    ] = False,
    apply_dry_run: Annotated[
        int | None,
        typer.Option(
            "--apply-dry-run",
            metavar="RUN_ID",
            help="Write exactly what dry run RUN_ID reviewed: the sources aren't read again, "
            "and each record is written only if unchanged since the review",
        ),
    ] = None,
    retry_failed: Annotated[
        int | None,
        typer.Option(
            "--retry-failed",
            metavar="RUN_ID",
            help="Write again the rows that run RUN_ID (a run that applied a dry run) failed "
            "or didn't send, with the versions reviewed; rows it wrote aren't redone",
        ),
    ] = None,
    max_age: Annotated[
        float | None,
        typer.Option(
            "--max-age",
            metavar="HOURS",
            help="With --apply-dry-run: the oldest dry run to apply (default: the job's "
            "apply_max_age, 24 hours)",
        ),
    ] = None,
) -> None:
    """Run a YAML job. A real run first does a dry run and asks before writing. On a
    read-only environment it only does the dry run, and says so.

    Every dry run writes the proposed changes (change files and a review workbook,
    review.xlsx, with each record's current and new values).

    A local-only run (--local-only, or `local_only: true` in the job) runs straight away:
    it never writes to the environment, only to local files and change files.

    A run can be paused, resumed or stopped from another terminal (d365 runs pause|resume|
    stop ID). A stopped, failed or interrupted run continues with --resume ID: work already
    done is skipped and rows already written are not written again.

    --apply-dry-run ID writes exactly what that dry run planned (same job, profile, at most
    --max-age hours old, applied once): each record only if unchanged since the review.
    Rows refused because their record changed are listed in a "changed since review" file;
    --retry-failed RUN writes again only the rows that run failed or didn't send."""
    job = _load(job_file)
    if explain_steps:
        _explain(job, job_file.resolve().parent, parse_vars(var))
        return
    name, prof = _profile(job, profile)
    base = job_file.resolve().parent
    opts = RunOptions(
        dry_run=True,
        strict=strict,
        vars=parse_vars(var),
        max_records=max_records,
        force=force,
        log_root=logs,
        base_dir=base,
        full=full,
        count_rows=count_rows,
        local_only=local_only,
    )
    local = local_only or job.local_only
    if chunk_rows is not None:
        if chunk_rows < 1:
            raise fail("--chunk-rows must be at least 1")
        opts.chunk_rows = chunk_rows
    if apply_dry_run is not None or retry_failed is not None:
        if dry_run or resume is not None or local:
            raise fail(
                "--apply-dry-run and --retry-failed write for real; they can't be combined "
                "with --dry-run, --resume or a local-only run"
            )
        opts.dry_run = False
        opts.apply_dry_run, opts.retry_failed, opts.apply_max_age = (
            apply_dry_run,
            retry_failed,
            max_age,
        )
        _apply(job, name, prof, opts, yes)
        return
    if max_age is not None:
        raise fail("--max-age goes with --apply-dry-run")
    if resume is not None:
        if dry_run:
            raise fail("--resume continues a real run; it can't be a --dry-run")
        if not yes and not local:
            _print_writes(job_summary(job, name, prof))
            typer.confirm(
                f"Continue run {resume} of job '{job.job}' on profile '{name}' (writes)?",
                abort=True,
            )
        opts.dry_run = False
        try:
            rep = arun(_run(job, name, prof, opts, resume_from=resume))
        except JobRefused as e:
            raise fail(f"Refused: {e}") from None
        print_report(rep, console)
        raise typer.Exit(_exit(rep))
    if local and not dry_run:
        opts.dry_run = False
        try:
            preflight(job, name, prof, opts)
            rep = arun(_run(job, name, prof, opts))
        except JobRefused as e:
            raise fail(f"Refused: {e}") from None
        print_report(rep, console)
        console.print(
            "Local files only: nothing was written to the environment. Report: "
            f"{Path(rep.log_dir) / LOCAL_ONLY_REPORT}",
            soft_wrap=True,
        )
        raise typer.Exit(_exit(rep))
    if not dry_run and read_only_profiles(job, name, prof):
        # A real run asked for on a read-only environment runs as a dry run.
        opts.dry_reason = "read_only"
    try:
        preflight(job, name, prof, RunOptions(**{**opts.__dict__, "dry_run": dry_run}))
        rep = arun(_run(job, name, prof, opts))
    except JobRefused as e:
        raise fail(f"Refused: {e}") from None
    print_report(rep, console)
    if rep.dry_reason == "read_only":
        console.print(f"[bold yellow]{escape(read_only_notice(rep))}[/bold yellow]", soft_wrap=True)
        raise typer.Exit(_exit(rep))
    if dry_run:
        console.print(
            f"Dry run: nothing written. Report: {Path(rep.log_dir) / 'dryrun.md'}", soft_wrap=True
        )
        _print_review(rep)
        if rep.ok and any(rep.totals().values()):
            console.print(
                "Write exactly this reviewed plan: d365 run "
                f"{job_file} --apply-dry-run {rep.run_id}",
                soft_wrap=True,
                markup=False,
            )
        raise typer.Exit(_exit(rep))
    if not rep.ok:
        raise fail("the dry run found errors; nothing was written")
    totals = rep.totals()
    summary = ", ".join(f"{k} {v}" for k, v in totals.items() if v) or "nothing"
    if not yes:
        writes = plan_summary(job, rep, name, prof)
        _print_writes(writes)
        _print_review(rep, "Review what it will change: ")
        if writes.problems:
            raise fail("nothing was written")
        typer.confirm(
            f"Dry run planned: {summary}. Run job '{job.job}' for real on profile '{name}'?",
            abort=True,
        )
    opts.dry_run = False
    try:
        rep = arun(_run(job, name, prof, opts))
    except JobRefused as e:
        raise fail(f"Refused: {e}") from None
    print_report(rep, console)
    if rep.dry_reason == "read_only":
        console.print(f"[bold yellow]{escape(read_only_notice(rep))}[/bold yellow]", soft_wrap=True)
    else:
        _print_review(rep)
    raise typer.Exit(_exit(rep))


def _apply(job: Job, name: str, prof: Profile, opts: RunOptions, yes: bool) -> None:
    """Apply a reviewed dry run (or retry a run that did): check it, show what it writes
    and where, ask, run."""
    from d365tool.jobs import reviewed

    with open_store(name) as store:
        try:
            chk = reviewed.precheck(
                store,
                job,
                name,
                prof,
                dry_run_id=opts.apply_dry_run,
                retry_of=opts.retry_failed,
                max_age_hours=opts.apply_max_age,
                vars=opts.vars,
            )
        except reviewed.ApplyRefused as e:
            raise fail(f"Refused: {e}") from None
    rv = chk.reviewed
    if not yes:
        dry = reviewed.dry_report(rv)
        if dry is not None:
            _print_writes(plan_summary(job, JobReport.model_validate(dry), name, prof))
        review = rv.folder / "review.xlsx"
        if review.is_file():
            console.print(f"Reviewed: {review}", soft_wrap=True, markup=False)
        if chk.retry_of is not None:
            what = f"the rows run {chk.retry_of} failed or didn't send, of dry run {rv.run_id}"
        else:
            what = f"the reviewed plan of dry run {rv.run_id}"
        typer.confirm(
            f"Write {what} for real on profile '{name}' (each record only if unchanged since "
            "the review)?",
            abort=True,
        )
    try:
        preflight(job, name, prof, opts)
        rep = arun(_run(job, name, prof, opts))
    except JobRefused as e:
        raise fail(f"Refused: {e}") from None
    print_report(rep, console)
    for d in rep.destinations:
        if d.changed_since_review:
            console.print(
                f"{d.label}: {d.changed_since_review} row(s) not written, changed since the "
                f"review: {d.changed_file or ''}",
                soft_wrap=True,
                markup=False,
                style="yellow",
            )
    if rep.status in ("completed_with_errors", "failed"):
        console.print(
            f"Write the rows that failed or weren't sent again: --retry-failed {rep.run_id}",
            soft_wrap=True,
            markup=False,
        )
    raise typer.Exit(_exit(rep))


def _print_review(rep: JobReport, prefix: str = "Review: ") -> None:
    if rep.review_file:
        console.print(f"{prefix}{rep.review_file}", soft_wrap=True, markup=False)


def _print_writes(writes: WriteSummary) -> None:
    """What a real run will write and where, before asking to go ahead."""
    console.print(writes.text(), soft_wrap=True, markup=False, highlight=False)


def _explain(job: Job, base: Path, vars: dict[str, Any]) -> None:
    from d365tool.jobs.validate import explain_steps

    steps = explain_steps(job, base_dir=base, vars=vars)
    if not steps:
        console.print(f"{job.job} has no steps.")
    for s in steps:
        console.print(f"[bold]-- step {escape(s.name)}[/bold] ({s.kind})", soft_wrap=True)
        if s.note:
            console.print(f"-- {escape(s.note)}", style="dim", soft_wrap=True)
        if s.sql:
            console.print(s.sql, markup=False, highlight=False, soft_wrap=True)
        console.print()


async def _validate(
    job: Job, base: Path, vars: dict[str, Any], name: str | None, prof: Profile | None
) -> list[Finding]:
    if prof is None or name is None:
        return await validate_job(job, base_dir=base, vars=vars)
    with open_store(name) as store:
        async with make_client(prof) as client:
            cache = MetadataCache(client, store)

            async def entity_of(n: str) -> EntityMeta | None:
                try:
                    return await cache.get(n)
                except UnknownEntityError:
                    return None

            return await validate_job(job, base_dir=base, vars=vars, entity_of=entity_of)


def validate(
    job_file: Annotated[Path, typer.Argument(help="Job YAML file")],
    profile: ProfileOpt = None,
    offline: Annotated[
        bool, typer.Option("--offline", help="Structure checks only; don't read metadata")
    ] = False,
    var: VarOpt = None,
) -> None:
    """Check a job: SQL and mappings offline, then entities, attributes, keys, option values
    and lookups against the profile's metadata (read-only)."""
    job = _load(job_file)
    name: str | None = None
    prof: Profile | None = None
    if not offline:
        name, prof = _profile(job, profile)
    findings = arun(_validate(job, job_file.resolve().parent, parse_vars(var), name, prof))
    errors = [x for x in findings if x.level == "error"]
    for x in findings:
        colour = {"error": "red", "info": "cyan"}.get(x.level, "yellow")
        console.print(
            f"[{colour}]{x.level}[/{colour}] {escape(x.where)}: {escape(x.message)}",
            soft_wrap=True,
        )
    where = "offline" if offline else f"against profile '{name}'"
    if errors:
        console.print(f"[red]{len(errors)} error(s)[/red] in {job.job} ({where}).")
        raise typer.Exit(1)
    console.print(
        f"[green]OK[/green]: {job.job} is valid ({where}); "
        f"{sum(1 for x in findings if x.level == 'warning')} warning(s), "
        f"{len(job.sources)} sources, {len(job.steps)} steps, "
        f"{len(job.destinations)} destinations."
    )
