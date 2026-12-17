"""`d365 load` command."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer
import yaml
from pydantic import ValidationError
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.table import Table

from d365tool.cli._common import ProfileOpt, console, fail, load_profile, make_client, run
from d365tool.config import Profile, ProfileKind
from d365tool.metadata.models import UnknownEntityError
from d365tool.store import open_store
from d365tool.write import (
    Action,
    InputError,
    RunResult,
    WriteGuardError,
    WritePlan,
    WriteSpec,
    WriteSpecError,
    execute_plan,
    plan_write,
    read_rows,
    resume_run,
)
from d365tool.write.logs import iso

CONFIRM_ABOVE = 1000
SHOW_ISSUES = 10


def _split(v: str | None) -> list[str]:
    return [x.strip() for x in v.split(",") if x.strip()] if v else []


def _build_spec(
    entity: str | None,
    action: Action | None,
    key: str | None,
    match_fields: str | None,
    maps: list[str] | None,
    batch_size: int | None,
    concurrency: str | None,
    bypass: str | None,
    errors: str | None,
    max_records: int | None,
    empty_as_null: bool,
    *,
    spec_file: Path | None = None,
    max_errors: int | None = None,
    ignore_unchanged: bool = False,
    ignore_nulls: bool = False,
    on_duplicate: str | None = None,
    impersonate: str | None = None,
    input_time_zone: str | None = None,
    duplicate_rule: str | None = None,
    duplicate_detection: bool = False,
    strip_invalid_chars: bool = False,
    truncate_text: bool = False,
) -> WriteSpec:
    """Build the spec from a --spec file (if any), with command-line options on top."""
    data: dict[str, Any] = {}
    if spec_file is not None:
        try:
            loaded = yaml.safe_load(spec_file.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as e:
            raise fail(f"--spec {spec_file}: {e}") from None
        if not isinstance(loaded, dict):
            raise fail(f"--spec {spec_file}: expected a mapping of WriteSpec fields")
        data = loaded
    columns: dict[str, str] = dict(data.get("columns") or {})
    for m in maps or []:
        src, sep, dest = m.partition("=")
        if not sep or not src.strip() or not dest.strip():
            raise fail(f"--map expects source=attribute, got '{m}'")
        columns[src.strip()] = dest.strip()
    match: dict[str, Any] = dict(data.get("match") or {})
    if key and match_fields:
        raise fail("Use either --key or --match-fields, not both")
    if key:
        match = {k: v for k, v in match.items() if k.startswith("on_")}
        match["alternate_key"] = _split(key)
    if match_fields:
        match = {k: v for k, v in match.items() if k.startswith("on_")}
        match["fields"] = _split(match_fields)
    if duplicate_rule:
        if key or match_fields:
            raise fail("Use one of --key, --match-fields and --duplicate-rule")
        match = {k: v for k, v in match.items() if k.startswith("on_")}
        match["duplicate_rule"] = duplicate_rule
    if on_duplicate:
        match["on_duplicate_input"] = on_duplicate
    options: dict[str, Any] = dict(data.get("options") or {})
    if batch_size is not None:
        options["batch_size"] = batch_size
    if concurrency is not None:
        conc: str | int = concurrency
        if concurrency != "auto":
            try:
                conc = int(concurrency)
            except ValueError:
                raise fail("--concurrency must be 'auto' or a number") from None
        options["concurrency"] = conc
    if bypass:
        options["bypass"] = _split(bypass)
    if max_records is not None:
        options["max_records"] = max_records
    if impersonate:
        options["impersonate"] = impersonate
    if input_time_zone:
        options["input_time_zone"] = input_time_zone
    for flag, on in (
        ("duplicate_detection", duplicate_detection),
        ("empty_as_null", empty_as_null),
        ("ignore_unchanged", ignore_unchanged),
        ("ignore_nulls", ignore_nulls),
        ("strip_invalid_chars", strip_invalid_chars),
        ("truncate_text", truncate_text),
    ):
        if on:
            options[flag] = True
    errs: dict[str, Any] = dict(data.get("errors") or {})
    if errors is not None:
        errs["mode"] = errors
    if max_errors is not None:
        errs["max_errors"] = max_errors
    data.update(
        {
            "entity": entity or data.get("entity"),
            "action": action or data.get("action"),
            "match": match,
            "columns": columns,
            "options": options,
            "errors": errs,
        }
    )
    if not data["entity"] or not data["action"]:
        raise fail("--entity and --action are required (or set them in --spec)")
    try:
        return WriteSpec.model_validate(data)
    except ValidationError as e:
        msgs = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
        raise fail(msgs) from None


async def _plan(
    name: str,
    prof: Profile,
    rows: list[dict[str, Any]],
    cols: list[str],
    spec: WriteSpec,
    base_dir: Path | None = None,
) -> WritePlan:
    with open_store(name) as store:
        async with make_client(prof) as client:
            return await plan_write(
                rows,
                spec,
                store=store,
                profile_name=name,
                client=client,
                columns=cols,
                base_dir=base_dir,
            )


def _progress() -> Progress:
    return Progress(
        TextColumn("[bold]Writing"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    )


async def _execute(
    name: str, prof: Profile, plan_id: str | None, run_id: int | None, logs: Path | None
) -> RunResult:
    with open_store(name) as store, _progress() as bar:
        task = bar.add_task("write", total=None)

        def on_progress(done: int, total: int) -> None:
            bar.update(task, completed=done, total=total)

        async with make_client(prof) as client:
            if run_id is not None:
                return await resume_run(
                    run_id,
                    client=client,
                    store=store,
                    profile_name=name,
                    profile=prof,
                    on_progress=on_progress,
                )
            assert plan_id is not None
            return await execute_plan(
                plan_id,
                client=client,
                store=store,
                profile_name=name,
                profile=prof,
                log_root=logs,
                on_progress=on_progress,
            )


def print_plan(plan: WritePlan, dry_run: bool) -> None:
    t = Table(title=f"Plan: {plan.action} {plan.entity} ({plan.profile})", show_header=False)
    t.add_column(style="bold")
    t.add_column(justify="right")
    t.add_row("Rows read", str(plan.rows_read))
    for op, n in plan.counts.items():
        if n:
            t.add_row(f"To {op}", str(n))
    t.add_row("Invalid rows", str(plan.invalid_count))
    if plan.unchanged_count:
        t.add_row("Unchanged", str(plan.unchanged_count))
    if plan.skipped_count - plan.unchanged_count:
        t.add_row("Skipped", str(plan.skipped_count - plan.unchanged_count))
    if plan.new_options:
        t.add_row("Options to add", str(len(plan.new_options)))
    t.add_row("Batches", f"{plan.batches} x up to {plan.spec.options.batch_size}")
    console.print(t)
    for w in plan.warnings:
        console.print(f"[yellow]Warning:[/yellow] {w}")
    if plan.invalid:
        it = Table(title=f"First invalid rows (of {plan.invalid_count})")
        for c in ("Row", "Code", "Message"):
            it.add_column(c)
        for i in plan.invalid[:SHOW_ISSUES]:
            it.add_row(str(i.row), i.code, i.message)
        console.print(it)
    if dry_run and plan.samples:
        console.print("First payload:")
        console.print_json(json.dumps(plan.samples[0]))


def print_result(r: RunResult) -> None:
    colour = {"ok": "green", "completed_with_errors": "yellow"}.get(r.status, "red")
    t = Table(title=f"Run {r.run_id}: [{colour}]{r.status}[/{colour}]", show_header=False)
    t.add_column(style="bold")
    t.add_column(justify="right")
    for k, n in sorted(r.counts.items(), key=lambda kv: (kv[0] in ("skipped", "failed"), kv[0])):
        if n:
            t.add_row(k.replace("_", " ").capitalize(), str(n))
    t.add_row("Requests", str(r.requests))
    secs = max(r.finished_at - r.started_at, 0.001)
    t.add_row("Duration", f"{secs:.1f}s ({r.written / secs:.0f} records/s)")
    if r.throttled_requests:
        t.add_row("Throttled", f"{r.throttled_requests} ({r.throttle_wait_s:.1f}s waiting)")
    t.add_row("Peak concurrency", str(r.peak_concurrency))
    if r.pace:
        t.add_row("Pace", r.pace.removeprefix("pace: "))
    if r.fallback_to_batch:
        t.add_row("Sent via $batch", ", ".join(r.fallback_to_batch))
    console.print(t)
    console.print(f"Logs: {r.log_dir}", soft_wrap=True)
    if r.status in ("failed", "interrupted"):
        console.print(
            f"Resume with: d365 load --resume {r.run_id} --profile {r.profile}", soft_wrap=True
        )


def load(
    file: Annotated[Path | None, typer.Argument(help="Input .csv or .xlsx (first sheet)")] = None,
    entity: Annotated[
        str | None, typer.Option("--entity", "-e", help="Entity logical name")
    ] = None,
    action: Annotated[
        Action | None,
        typer.Option(
            "--action", "-a", help="Write action (create, update, upsert, delete, merge, ...)"
        ),
    ] = None,
    spec_file: Annotated[
        Path | None,
        typer.Option(
            "--spec",
            help="YAML/JSON WriteSpec with lookups, field settings and action params; "
            "command-line options override it",
        ),
    ] = None,
    key: Annotated[
        str | None, typer.Option(help="Alternate key attributes to match on, comma-separated")
    ] = None,
    match_fields: Annotated[
        str | None,
        typer.Option("--match-fields", help="Attributes to match with a lookup query"),
    ] = None,
    maps: Annotated[
        list[str] | None,
        typer.Option(
            "--map", help="source=attribute (repeatable); polymorphic lookups: attr:target"
        ),
    ] = None,
    profile: ProfileOpt = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Validate and plan; write nothing")
    ] = False,
    batch_size: Annotated[int | None, typer.Option(help="Records per request (1-1000)")] = None,
    concurrency: Annotated[
        str | None, typer.Option(help="'auto' (adaptive) or a fixed number up to 52")
    ] = None,
    bypass: Annotated[
        str | None, typer.Option(help="custom_sync,custom_async,power_automate")
    ] = None,
    errors: Annotated[str | None, typer.Option(help="fail | redirect | ignore")] = None,
    max_errors: Annotated[
        int | None, typer.Option(help="Stop once more than N rows have failed")
    ] = None,
    ignore_unchanged: Annotated[
        bool, typer.Option(help="Read matched records and send only changed columns")
    ] = False,
    ignore_nulls: Annotated[bool, typer.Option(help="Never send empty values")] = False,
    on_duplicate: Annotated[
        str | None,
        typer.Option(help="Rows addressing the same record: error | first | last"),
    ] = None,
    logs: Annotated[Path | None, typer.Option(help="Log folder root (default ./logs)")] = None,
    resume: Annotated[int | None, typer.Option(help="Resume an interrupted run by id")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation")] = False,
    max_records: Annotated[
        int | None, typer.Option(help="Refuse to write more than N records")
    ] = None,
    empty_as_null: Annotated[
        bool, typer.Option(help="Empty cells clear the column instead of being skipped")
    ] = False,
    impersonate: Annotated[
        str | None,
        typer.Option(help="Write as this user: systemuser id, or email:/domainname:/fullname:"),
    ] = None,
    input_time_zone: Annotated[
        str | None,
        typer.Option(help="Zone of date/times without an offset: Europe/London, +01:00, utc, user"),
    ] = None,
    duplicate_rule: Annotated[
        str | None, typer.Option(help="Match records with this duplicate detection rule")
    ] = None,
    duplicate_detection: Annotated[
        bool, typer.Option(help="Let duplicate detection rules reject rows")
    ] = False,
    strip_invalid_chars: Annotated[
        bool, typer.Option(help="Remove characters XML can't carry from text values")
    ] = False,
    truncate_text: Annotated[
        bool, typer.Option(help="Cut text longer than the column's maximum length")
    ] = False,
) -> None:
    """Write records from a CSV or Excel file: create / update / upsert / delete, or run an
    action (merge, assign, setstate, associate, grant_access, ...) per row."""
    name, prof = load_profile(profile)
    if prof.kind != ProfileKind.DATAVERSE:
        raise fail(
            f"Profile '{name}' is a {prof.kind.value} profile; `d365 load` writes to Dataverse. "
            f"Use a job with a `{prof.kind.value}` destination instead."
        )
    if resume is not None:
        if not prof.allow_writes:
            raise fail(f"Profile '{name}' is read-only (allow_writes is false).")
        try:
            result = run(_execute(name, prof, None, resume, logs))
        except WriteGuardError as e:
            raise fail(str(e)) from None
        print_result(result)
        raise typer.Exit(_exit_code(result))
    if file is None or ((entity is None or action is None) and spec_file is None):
        raise fail("FILE, --entity and --action (or --spec) are required (or --resume RUN_ID)")
    if errors not in (None, "fail", "redirect", "ignore"):
        raise fail("--errors must be 'fail', 'redirect' or 'ignore'")
    if not dry_run and not prof.allow_writes:
        raise fail(
            f"Profile '{name}' is read-only. Set allow_writes: true on it to write, "
            "or use --dry-run."
        )
    try:
        cols, rows = read_rows(file)
    except InputError as e:
        raise fail(str(e)) from None
    spec = _build_spec(
        entity,
        action,
        key,
        match_fields,
        maps,
        batch_size,
        concurrency,
        bypass,
        errors,
        max_records,
        empty_as_null,
        spec_file=spec_file,
        max_errors=max_errors,
        ignore_unchanged=ignore_unchanged,
        ignore_nulls=ignore_nulls,
        on_duplicate=on_duplicate,
        impersonate=impersonate,
        input_time_zone=input_time_zone,
        duplicate_rule=duplicate_rule,
        duplicate_detection=duplicate_detection,
        strip_invalid_chars=strip_invalid_chars,
        truncate_text=truncate_text,
    )
    try:
        plan = run(_plan(name, prof, rows, cols, spec, base_dir=file.resolve().parent))
    except UnknownEntityError as e:
        raise fail(f"No entity '{e.args[0] if e.args else spec.entity}'.") from None
    except WriteSpecError as e:
        raise fail(str(e)) from None
    print_plan(plan, dry_run)
    if dry_run:
        console.print(
            f"Dry run: nothing written. Plan [bold]{plan.id}[/bold] "
            f"(expires {iso(plan.expires_at)})."
        )
        return
    if plan.invalid_count and spec.errors.mode == "fail":
        raise fail(
            f"{plan.invalid_count} invalid rows; nothing written. Fix them, or pass "
            "--errors redirect to write the valid rows and log the rest to rejected.csv."
        )
    if spec.errors.max_errors is not None and plan.invalid_count > spec.errors.max_errors:
        raise fail(
            f"{plan.invalid_count} invalid rows exceeds --max-errors {spec.errors.max_errors}; "
            "nothing written."
        )
    if plan.total == 0 and not plan.invalid_count and not plan.skipped_count:
        console.print("Nothing to write.")
        return
    if plan.total > CONFIRM_ABOVE and not yes:
        typer.confirm(
            f"Write {plan.total} records to {plan.entity} in profile '{name}'?", abort=True
        )
    try:
        result = run(_execute(name, prof, plan.id, None, logs))
    except WriteGuardError as e:
        raise fail(str(e)) from None
    print_result(result)
    raise typer.Exit(_exit_code(result))


def _exit_code(r: RunResult) -> int:
    return {"ok": 0, "completed_with_errors": 2}.get(r.status, 1)
