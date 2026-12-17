"""`d365 project` commands: the list of project folders the app shows."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.table import Table

from d365tool import projects
from d365tool.cli._common import console, fail

app = typer.Typer(no_args_is_help=True)


def _when(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def _find(key: str) -> projects.ProjectEntry:
    reg = projects.Registry()
    e = reg.get(key)
    if e is None:
        try:
            e = reg.by_path(Path(key))
        except OSError:
            e = None
    if e is None:
        raise fail(f"no project {key!r} on the list (see `d365 project list`)")
    return e


@app.command("list")
def list_(
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
) -> None:
    """List the project folders."""
    items = [projects.describe(e) for e in projects.Registry().list()]
    if as_json:
        typer.echo(json.dumps(items, indent=2))
        return
    if not items:
        console.print("No projects yet. Add a folder with `d365 project add PATH`.")
        return
    t = Table(title="Projects")
    for col in ("Id", "Name", "Folder", "Jobs", "Flows", "Last opened"):
        t.add_column(col, justify="right" if col in ("Jobs", "Flows") else "left")
    for p in items:
        folder = p["path"] if p["exists"] else f"{p['path']} (not found)"
        t.add_row(
            p["id"], p["name"], folder, str(p["jobs"]), str(p["flows"]), _when(p["last_opened"])
        )
    console.print(t)


@app.command("add")
def add(
    path: Annotated[Path, typer.Argument(help="An existing folder of jobs and flows.")],
    name: Annotated[str | None, typer.Option("--name", help="Name shown in the list.")] = None,
) -> None:
    """Add a folder to the project list (nothing in it is changed)."""
    try:
        e = projects.Registry().add(path, name)
    except projects.ProjectError as err:
        raise fail(str(err)) from None
    console.print(f"Project {e.name} ({e.id}): {e.path}", soft_wrap=True)


@app.command("remove")
def remove(
    key: Annotated[str, typer.Argument(help="Project id or folder.")],
) -> None:
    """Take a project off the list. Its folder and files are not deleted."""
    e = _find(key)
    projects.Registry().remove(e.id)
    console.print(f"Removed {e.name} from the list; its files stay in {e.path}.", soft_wrap=True)


@app.command("show")
def show(
    key: Annotated[str, typer.Argument(help="Project id or folder.")],
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
) -> None:
    """Show a project's folder, settings and counts."""
    d = projects.describe(_find(key))
    if as_json:
        typer.echo(json.dumps(d, indent=2))
        return
    rows = [
        ("Name", d["name"]),
        ("Id", d["id"]),
        ("Folder", d["path"] + ("" if d["exists"] else " (not found)")),
        ("Files folder", d["files_folder"]),
        ("Default profile", d["profile"] or "-"),
        ("Jobs / flows", f"{d['jobs']} / {d['flows']}"),
        ("Imported from", d["source"] or "-"),
        ("Last opened", _when(d["last_opened"])),
    ]
    if d["error"]:
        rows.append(("Settings", d["error"]))
    for k, v in rows:
        console.print(f"{k + ':':<17}{v}", soft_wrap=True, highlight=False)


@app.command("reimport")
def reimport(
    key: Annotated[str, typer.Argument(help="Project id or folder.")],
) -> None:
    """Import the project's SSIS source again into its folder (replaced job, flow and script
    files keep their previous content as a version; other files are left alone)."""
    from d365tool.importers.ssis import SsisParseError
    from d365tool.importers.ssis.refresh import reimport_project

    e = _find(key)
    try:
        s = reimport_project(Path(e.path))
    except (projects.ProjectError, SsisParseError) as err:
        raise fail(str(err)) from None
    console.print(
        f"Re-imported {s.source}: {len(s.added)} added, {len(s.changed)} changed, "
        f"{len(s.unchanged)} unchanged; {len(s.kept)} other file(s) left alone.",
        soft_wrap=True,
    )
    for label, items in (("added", s.added), ("changed", s.changed)):
        for p in items:
            console.print(f"  {label}: {p}", soft_wrap=True, highlight=False)


def _folder(key: str) -> Path:
    p = Path(key).expanduser()
    if p.is_dir():
        return p
    return Path(_find(key).path)


@app.command("check")
def check(
    folder: Annotated[str, typer.Argument(help="A folder of jobs and flows, or a project id.")],
    expect: Annotated[
        str | None,
        typer.Option("--expect", help="The environment (profile) every job here should run on."),
    ] = None,
    compare: Annotated[
        Path | None,
        typer.Option(
            "--compare",
            help="A sibling folder (e.g. the UAT copy of PROD): list job and flow files that "
            "differ beyond the job's profile line.",
        ),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
) -> None:
    """Check that a folder's jobs and flows all use one environment: job profiles, sources,
    destinations and flow tasks that name another one, local paths that leave the folder or
    inputs that are missing, and (--compare) drift from a sibling folder. Exits 1 on errors."""
    from rich.markup import escape

    from d365tool.jobs.envcheck import check_folder

    root = _folder(folder)
    rep = check_folder(root, expect=expect, compare=compare.expanduser() if compare else None)
    if as_json:
        typer.echo(json.dumps(rep.to_dict(), indent=2))
        raise typer.Exit(1 if rep.errors else 0)
    env = f"{rep.expected} ({rep.expected_from})" if rep.expected else "not known"
    console.print(f"Folder {root}: environment {env}", soft_wrap=True, highlight=False)
    for name, files in sorted(rep.profiles.items()):
        console.print(
            f"  {name or '(no profile)'}: {len(files)} job(s)", soft_wrap=True, highlight=False
        )
    colour = {"error": "red", "warning": "yellow", "info": "cyan"}
    for file, items in rep.by_file():
        console.print(f"[bold]{escape(file or '(folder)')}[/bold]", soft_wrap=True)
        for f in items:
            c = colour[f.level]
            label = "hint" if f.level == "info" else f.level
            console.print(
                f"  [{c}]{label}[/{c}] {escape(f.where)}: {escape(f.message)}", soft_wrap=True
            )
    console.print(rep.summary(), soft_wrap=True, highlight=False)
    raise typer.Exit(1 if rep.errors else 0)
