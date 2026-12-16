"""`d365 solution` commands: list, show, compare, components, export, stage, import, publish."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.table import Table

from d365tool.cli._common import ProfileOpt, console, err_console, fail, load_profile, run
from d365tool.cli._common import make_client as _make_client
from d365tool.config import ConfigError, Profile, load_profiles
from d365tool.oscompat import user_path
from d365tool.solutions import (
    EXPORT_SETTINGS,
    IMPORT_MODES,
    ImportFailed,
    ImportOptions,
    SolutionError,
    SolutionGuardError,
    diff_components,
    group_components,
    is_production,
    next_version,
    ops,
    write_refusal,
)
from d365tool.solutions.api import VERSION_RE, StageResult

app = typer.Typer(no_args_is_help=True)
make_client = _make_client

VERSION_STYLE = {"same": "green", "newer": "cyan", "older": "yellow", "missing": "red"}


def _factory(p: Profile) -> Any:
    return make_client(p)


def _count(n: int) -> str:
    return f"{n} solution{'' if n == 1 else 's'}"


def _call(coro: Any) -> Any:
    try:
        return run(coro)
    except (SolutionError, SolutionGuardError) as e:
        raise fail(str(e)) from None


def _read_file(path: Path) -> bytes:
    p = user_path(path)
    try:
        return p.read_bytes()
    except OSError as e:
        raise fail(f"Cannot read {p}: {e}") from None


def _confirm_write(
    name: str, prof: Profile, what: str, yes: bool, production: bool
) -> tuple[str, bool]:
    """(typed name, Production confirmed): the name itself with --yes, else asked for."""
    msg = write_refusal(name, prof)
    if msg:
        raise fail(msg)
    if is_production(name, prof) and not production:
        if yes:
            raise fail(f"'{name}' is a Production environment; add --production to {what} there.")
        typer.confirm(
            f"'{name}' is a Production environment. {what.capitalize()} anyway?", abort=True
        )
    if yes:
        return name, True
    return typer.prompt(f"Type the environment name ({name}) to {what}"), True


@app.command("list")
def list_(
    profile: ProfileOpt = None,
    all_: Annotated[
        bool, typer.Option("--all", help="Include system and Microsoft solutions")
    ] = False,
    search: Annotated[
        str | None, typer.Option("--search", "-s", help="Only names containing this text")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """List the solutions in an environment."""
    name, prof = load_profile(profile)
    sols = _call(ops.list_for(name, prof, _factory, include_system=all_))
    if search:
        q = search.lower()
        sols = [s for s in sols if q in s.unique_name.lower() or q in s.friendly_name.lower()]
    if as_json:
        console.print_json(json.dumps([asdict(s) for s in sols]))
        return
    t = Table(title=f"Solutions ({name})")
    for c in ("Name", "Unique name", "Version", "Publisher", "Type", "Installed", "Modified"):
        t.add_column(c)
    for s in sols:
        t.add_row(
            s.friendly_name,
            s.unique_name,
            s.version,
            f"{s.publisher} ({s.prefix})" if s.prefix else s.publisher,
            "managed" if s.managed else "unmanaged",
            s.installed_on[:10],
            s.modified_on[:10],
        )
    console.print(t)
    console.print(_count(len(sols)) + ("" if all_ else " (system solutions hidden)"))


@app.command("show")
def show(
    solution: Annotated[str, typer.Argument(help="Solution unique name")],
    profile: ProfileOpt = None,
    dependencies: Annotated[
        bool, typer.Option("--dependencies", help="Also list what blocks uninstalling it")
    ] = False,
) -> None:
    """Show a solution: details, component counts, environment variables, connection references."""
    name, prof = load_profile(profile)
    d: ops.Detail = _call(ops.detail(name, prof, _factory, solution))
    s = d.solution
    t = Table(title=f"{s.friendly_name} ({name})", show_header=False)
    t.add_column(style="bold")
    t.add_column()
    for k, v in (
        ("Unique name", s.unique_name),
        ("Version", s.version),
        ("Type", "managed" if s.managed else "unmanaged"),
        ("Publisher", f"{s.publisher} ({s.prefix})" if s.prefix else s.publisher),
        ("Installed", s.installed_on),
        ("Modified", s.modified_on),
        ("Description", s.description),
    ):
        t.add_row(k, v)
    console.print(t)
    g = Table(title="Components")
    g.add_column("Group")
    g.add_column("Count", justify="right")
    for grp in d.groups:
        g.add_row(str(grp["label"]), str(len(grp["items"])))  # type: ignore[arg-type]
    console.print(g)
    if d.env_vars:
        e = Table(title="Environment variables")
        for c in ("Schema name", "Type", "Current value", "Default"):
            e.add_column(c)
        for v in d.env_vars:
            if v["secret"]:
                cur, dflt = "(secret, not shown)", ""
            else:
                cur = "" if v["value"] is None else str(v["value"])
                dflt = "" if v["default"] is None else str(v["default"])
            e.add_row(v["schema_name"], v["type"], cur, dflt)
        console.print(e)
    if d.conn_refs:
        c = Table(title="Connection references")
        for col in ("Logical name", "Connector", "Connection"):
            c.add_column(col)
        for r in d.conn_refs:
            c.add_row(r["logical_name"], r["connector"], "set" if r["connected"] else "not set")
        console.print(c)
    if dependencies:
        deps = _call(ops.dependencies(name, prof, _factory, solution))
        if not deps:
            console.print("Nothing blocks uninstalling this solution.")
        else:
            dt = Table(title="Dependencies that block uninstalling")
            for col in ("Required", "Required id", "Dependent", "Dependent id"):
                dt.add_column(col)
            for r in deps:
                dt.add_row(
                    r["required_type"], r["required_id"], r["dependent_type"], r["dependent_id"]
                )
            console.print(dt)


@app.command("components")
def components(
    solution: Annotated[str, typer.Argument(help="Solution unique name")],
    profile: ProfileOpt = None,
    group: Annotated[
        str | None, typer.Option("--group", "-g", help="Only one group, e.g. tables, forms")
    ] = None,
) -> None:
    """List a solution's components by type."""
    name, prof = load_profile(profile)
    comps = _call(ops.components_of(name, prof, _factory, solution))
    groups = group_components(comps)
    if group:
        groups = [x for x in groups if x["id"] == group]
    t = Table(title=f"{solution} components ({name})")
    for c in ("Group", "Type", "Name", "Table", "Id"):
        t.add_column(c)
    for grp in groups:
        for c in grp["items"]:  # type: ignore[attr-defined]
            t.add_row(str(grp["label"]), c.type_name, c.label, c.parent, c.object_id)
    console.print(t)
    console.print(f"{sum(len(x['items']) for x in groups)} components")  # type: ignore[arg-type]


@app.command("compare")
def compare(
    profiles: Annotated[
        list[str],
        typer.Option("--profile", "-p", help="Environment to compare (give 2 to 4)"),
    ],
    solution: Annotated[
        str | None,
        typer.Option("--solution", help="Compare this solution's components (first 2 envs)"),
    ] = None,
    differs: Annotated[
        bool, typer.Option("--differs", help="Only solutions whose versions differ")
    ] = False,
    all_: Annotated[
        bool, typer.Option("--all", help="Include system and Microsoft solutions")
    ] = False,
) -> None:
    """Compare solution versions across environments, or one solution's components."""
    try:
        known = load_profiles()
    except ConfigError as e:
        raise fail(str(e)) from None
    names = list(dict.fromkeys(profiles))
    if not 2 <= len(names) <= 4:
        raise fail("Give two to four environments with --profile.")
    missing = [n for n in names if n not in known]
    if missing:
        raise fail(f"No profile named {', '.join(missing)}. Run `d365 profile list`.")
    envs = {n: known[n] for n in names}
    if solution:
        a, b = names[0], names[1]
        ca = _call(ops.components_of(a, envs[a], _factory, solution))
        cb = _call(ops.components_of(b, envs[b], _factory, solution))
        diff = diff_components(ca, cb)
        for side, title in (("added", f"Only in {b}"), ("removed", f"Only in {a}")):
            t = Table(title=title)
            for c in ("Group", "Type", "Name"):
                t.add_column(c)
            for grp in diff[side]:
                for c in grp["items"]:  # type: ignore[attr-defined]
                    t.add_row(str(grp["label"]), c.type_name, c.label)
            console.print(t)
        if not diff["added"] and not diff["removed"]:
            console.print(f"{solution} has the same components in {a} and {b}.")
        return
    rows, errors = _call(ops.compare_envs(envs, _factory, include_system=all_))
    for n, msg in errors.items():
        err_console.print(f"[yellow]Warning:[/yellow] {n}: {msg}")
    if differs:
        rows = [r for r in rows if r["differs"]]
    t = Table(title="Solution versions")
    t.add_column("Solution")
    for n in names:
        t.add_column(n)
    for r in rows:
        cells = []
        for c in r["cells"]:
            text = c["version"] or "missing"
            cells.append(f"[{VERSION_STYLE[c['state']]}]{text}[/] ({c['state']})")
        t.add_row(f"{r['friendly_name']}\n[dim]{r['unique_name']}[/dim]", *cells)
    console.print(t)
    console.print(_count(len(rows)) + (" that differ" if differs else ""))


@app.command("export")
def export(
    solution: Annotated[str, typer.Argument(help="Solution unique name")],
    profile: ProfileOpt = None,
    out: Annotated[
        Path, typer.Option("--out", "-o", help="Folder (or .zip file) to save to")
    ] = Path("."),
    managed: Annotated[bool, typer.Option("--managed", help="Export as managed")] = False,
    setting: Annotated[
        list[str] | None,
        typer.Option(
            "--setting",
            help="Include organization settings: " + ", ".join(EXPORT_SETTINGS),
        ),
    ] = None,
    use_async: Annotated[
        bool,
        typer.Option("--async", help="Use ExportSolutionAsync (large solutions); shows progress"),
    ] = False,
    bump_version: Annotated[
        str | None,
        typer.Option(
            "--bump-version",
            help="Set this version first ('auto' raises the last number). This changes the "
            "solution, so writes must be allowed.",
        ),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation")] = False,
    production: Annotated[
        bool, typer.Option("--production", help="Confirm a version change on Production")
    ] = False,
) -> None:
    """Export a solution to a .zip (managed or unmanaged)."""
    name, prof = load_profile(profile)
    confirm: tuple[str | None, bool] = (None, False)
    bump: str | None = None
    if bump_version:
        if bump_version != "auto" and not VERSION_RE.match(bump_version):
            raise fail("--bump-version takes a version like 1.0.0.1, or 'auto'.")
        bump = bump_version
        if bump == "auto":
            cur = _call(ops.list_for(name, prof, _factory))
            hit = next((s for s in cur if s.unique_name.lower() == solution.lower()), None)
            if hit is None:
                raise fail(f"No solution '{solution}' in this environment.")
            bump = next_version(hit.version)
        confirm = _confirm_write(name, prof, f"set version {bump}", yes, production)

    def progress(msg: str, pct: float | None) -> None:
        err_console.print(f"{msg}{f' ({pct:.0f}%)' if pct is not None else ''}", highlight=False)

    path, sol, size = _call(
        ops.export(
            name,
            prof,
            _factory,
            solution,
            out,
            managed=managed,
            settings=tuple(setting or ()),
            use_async=use_async,
            bump_to=bump,
            confirm_name=confirm[0],
            confirm_production=confirm[1],
            progress=progress if use_async or bump else None,
        )
    )
    kind = "managed" if managed else "unmanaged"
    console.print(f"Exported {sol.unique_name} {sol.version} ({kind}, {size:,} bytes) to {path}")


def _print_stage(res: StageResult) -> None:
    d = res.details
    m = res.manifest
    managed = d["IsManaged"] if "IsManaged" in d else bool(m and m.managed)
    console.print(
        f"Solution: {d.get('SolutionFriendlyName') or (m.friendly_name if m else '')} "
        f"({d.get('SolutionUniqueName') or (m.unique_name if m else '')}) "
        f"{d.get('SolutionVersion') or (m.version if m else '')}, "
        f"{'managed' if managed else 'unmanaged'}"
    )
    state, sentence = res.version_check
    style = {"new": "cyan", "upgrade": "green", "same": "yellow", "older": "red"}[state]
    console.print(f"Version check: [{style}]{sentence}[/]")
    console.print(f"Staging: {res.status or 'unknown'}; {res.components} components")
    if res.validation:
        t = Table(title="Validation")
        for c in ("Type", "Message"):
            t.add_column(c)
        for v in res.validation:
            t.add_row(v["type"], v["message"] + (f"\n{v['info']}" if v["info"] else ""))
        console.print(t)
    if res.missing:
        t = Table(title="Missing dependencies")
        for c in ("Required", "Type", "From solution", "Needed by"):
            t.add_column(c)
        for x in res.missing:
            t.add_row(x["required"], x["required_type"], x["required_solution"], x["dependent"])
        console.print(t)
    else:
        console.print("No missing dependencies.")


@app.command("stage")
def stage(
    file: Annotated[Path, typer.Argument(help="Solution .zip")],
    profile: ProfileOpt = None,
) -> None:
    """Check a solution file against an environment without importing it (StageSolution)."""
    name, prof = load_profile(profile)
    data = _read_file(file)
    res = _call(ops.stage(name, prof, _factory, data, file.name))
    _print_stage(res)


@app.command("import")
def import_(
    file: Annotated[Path, typer.Argument(help="Solution .zip")],
    profile: ProfileOpt = None,
    execute: Annotated[
        bool, typer.Option("--execute", help="Import (default: dry run, staging only)")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation")] = False,
    production: Annotated[
        bool, typer.Option("--production", help="Confirm an import into Production")
    ] = False,
    mode: Annotated[
        str,
        typer.Option(
            "--mode",
            help="update (in place), holding (stage for upgrade) or upgrade (stage and apply)",
        ),
    ] = "update",
    apply_upgrade: Annotated[
        bool,
        typer.Option("--apply-upgrade", help="With --mode holding: apply it afterwards"),
    ] = False,
    overwrite: Annotated[
        bool,
        typer.Option("--overwrite", help="Overwrite unmanaged customizations"),
    ] = False,
    publish_workflows: Annotated[
        bool,
        typer.Option(
            "--publish-workflows/--no-publish-workflows",
            help="Activate processes included in the solution",
        ),
    ] = True,
    convert_to_managed: Annotated[
        bool, typer.Option("--convert-to-managed", help="Convert unmanaged components to managed")
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Import even when staging reports missing dependencies"),
    ] = False,
) -> None:
    """Import or upgrade a solution. Without --execute it only stages it (a dry run)."""
    name, prof = load_profile(profile)
    if mode not in IMPORT_MODES:
        raise fail("--mode is update, holding or upgrade")
    if apply_upgrade and mode != "holding":
        raise fail("--apply-upgrade goes with --mode holding")
    refusal = write_refusal(name, prof) if execute else None
    if refusal:
        raise fail(refusal)
    data = _read_file(file)
    res: StageResult = _call(ops.stage(name, prof, _factory, data, file.name))
    _print_stage(res)
    opts = ImportOptions(
        overwrite_unmanaged=overwrite,
        publish_workflows=publish_workflows,
        convert_to_managed=convert_to_managed,
        mode=mode,  # type: ignore[arg-type]
        apply_upgrade=apply_upgrade,
    )
    if not execute:
        console.print(
            "Dry run: nothing imported. Would import with: " + "; ".join(opts.describe()) + "."
        )
        console.print("Add --execute to import.")
        return
    if (res.missing or res.errors) and not force:
        raise fail("Staging found problems; fix them or add --force to import anyway.")
    confirm = _confirm_write(name, prof, "import", yes, production)

    def progress(msg: str, pct: float | None) -> None:
        err_console.print(f"{msg}{f' ({pct:.0f}%)' if pct is not None else ''}", highlight=False)

    try:
        result = run(
            ops.import_(
                name,
                prof,
                _factory,
                data,
                opts,
                confirm_name=confirm[0],
                confirm_production=confirm[1],
                file_name=file.name,
                progress=progress,
            )
        )
    except ImportFailed as e:
        _print_log(e.result.results)
        raise fail(f"Import failed: {e}") from None
    except (SolutionError, SolutionGuardError) as e:
        raise fail(str(e)) from None
    _print_log(result.results)
    extra = " and applied the upgrade" if result.promoted else ""
    console.print(
        f"Imported {result.unique_name}{extra} in {result.seconds:.0f}s: "
        f"{result.failures} failures, {result.warnings} warnings (import job {result.job_id})."
    )
    if result.failures:
        raise typer.Exit(1)


def _print_log(rows: list[dict[str, str]]) -> None:
    bad = [r for r in rows if r["result"] in ("failure", "warning")]
    if not bad:
        return
    t = Table(title="Import job log (failures and warnings)")
    for c in ("Result", "Kind", "Name", "Message"):
        t.add_column(c)
    for r in bad:
        t.add_row(r["result"], r["kind"], r["name"], r["error"])
    console.print(t)


@app.command("publish")
def publish(
    profile: ProfileOpt = None,
    execute: Annotated[
        bool, typer.Option("--execute", help="Publish (default: say what would happen)")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation")] = False,
    production: Annotated[
        bool, typer.Option("--production", help="Confirm publishing on Production")
    ] = False,
) -> None:
    """Publish all customizations (PublishAllXml)."""
    name, prof = load_profile(profile)
    if not execute:
        msg = write_refusal(name, prof)
        console.print(
            f"Dry run: would publish all customizations in '{name}'."
            + (f" It would be refused: {msg}" if msg else " Add --execute to publish.")
        )
        return
    confirm = _confirm_write(name, prof, "publish", yes, production)
    secs = _call(
        ops.publish(
            name,
            prof,
            _factory,
            confirm_name=confirm[0],
            confirm_production=confirm[1],
        )
    )
    console.print(f"Published all customizations in '{name}' ({secs:.0f}s).")
