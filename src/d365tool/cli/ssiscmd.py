"""`d365 ssis` commands: export jobs and flows as an SSIS project, import SSIS projects."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.table import Table

from d365tool.cli import importcmd
from d365tool.cli._common import console, fail

app = typer.Typer(no_args_is_help=True)


def _job_files(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        if p.is_dir():
            found = sorted(
                f
                for f in p.rglob("*")
                if f.suffix.lower() in (".yaml", ".yml")
                and f.name != "d365-project.yaml"
                and not any(part.startswith(".") for part in f.relative_to(p).parts)
            )
            # environments/<env>.yaml hold flow parameter values, not jobs.
            found = [f for f in found if "environments" not in f.relative_to(p).parts[:-1]]
            out += [f for f in found if f not in out]
        elif p.exists():
            out.append(p)
        else:
            raise fail(f"{p}: not found")
    return out


def _is_flow_file(path: Path) -> bool:
    from d365tool.jobs.flow_models import is_flow_data
    from d365tool.jobs.io import yaml_load

    try:
        return is_flow_data(yaml_load(path.read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001 - not YAML: let the job loader report it
        return False


def _metadata(profile_name: str, jobs: list[Any]) -> Any:
    """A cache-only metadata provider for jobs with SQL Dataverse sources (no network)."""
    import sqlglot
    from sqlglot import exp

    from d365tool.cli._common import run
    from d365tool.jobs.models import DataverseSource
    from d365tool.metadata.cache import MetadataCache
    from d365tool.store.db import open_store

    entities: set[str] = set()
    for j in jobs:
        for src in j.sources.values():
            if isinstance(src, DataverseSource) and src.sql:
                try:
                    tree = sqlglot.parse_one(src.sql, read="tsql")
                except sqlglot.errors.ParseError:
                    continue
                entities |= {t.name.lower() for t in tree.find_all(exp.Table)}
    if not entities:
        return None
    try:
        cache = MetadataCache(None, open_store(profile_name))
        run(cache.ensure(entities))
        return cache.provider()
    except Exception:  # noqa: BLE001
        return None


@app.command("export")
def export(
    paths: Annotated[
        list[Path], typer.Argument(help="Job and flow YAML files, or folders of them.")
    ],
    out: Annotated[Path, typer.Option("--out", "-o", help="Folder for the solution.")],
    project_name: Annotated[
        str | None, typer.Option("--project-name", help="SSIS project and solution name.")
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option("--profile", "-p", help="Profile whose URL goes in the connection manager."),
    ] = None,
    single_package: Annotated[
        bool, typer.Option("--single-package", help="One package, one data flow per job.")
    ] = False,
    file_root: Annotated[
        str, typer.Option("--file-root", help="Windows folder for relative file paths.")
    ] = "C:\\Data",
    connection_name: Annotated[
        str, typer.Option("--connection-name", help="Name of the Dataverse connection manager.")
    ] = "Dataverse",
) -> None:
    """Write jobs as an SSIS project (KingswaySoft + standard components); flow files
    (`flow:`) become control-flow packages that run the jobs' packages.

    Works offline and never writes secrets: the connection manager carries the URL and
    client id only, and the project uses the DontSaveSensitive protection level.
    """
    from d365tool.exporters.ssis import ExportOptions, export_ssis
    from d365tool.jobs import load_job
    from d365tool.jobs.flow_runner import load_flow

    files = _job_files(paths)
    if not files:
        raise fail("no job files found")
    jobs = []
    job_dirs: dict[str, Path] = {}
    flows: list[tuple[Any, Path | None]] = []
    for f in files:
        try:
            if _is_flow_file(f):
                flows.append((load_flow(f), f.resolve()))
            else:
                jobs.append(load_job(f))
                job_dirs[jobs[-1].job] = f.resolve().parent
        except Exception as e:  # noqa: BLE001
            raise fail(f"{f}: {e}") from None
    names = Counter(j.job for j in jobs)
    dupes = [n for n, c in names.items() if c > 1]
    if dupes:
        raise fail(f"duplicate job names: {', '.join(dupes)}")
    flow_names = Counter(fl.flow for fl, _ in flows)
    dupes = [n for n, c in flow_names.items() if c > 1]
    if dupes:
        raise fail(f"duplicate flow names: {', '.join(dupes)}")
    opts = ExportOptions(
        project_name=project_name
        or (paths[0].name if paths[0].is_dir() else paths[0].stem)
        or "D365 Jobs",
        single_package=single_package,
        file_root=file_root,
        connection_name=connection_name,
    )
    if profile:
        from d365tool.cli._common import load_profile

        name, prof = load_profile(profile)
        opts.url, opts.client_id, opts.tenant = prof.url, prof.client_id, prof.tenant
        opts.metadata = _metadata(name, jobs)
    opts.job_dirs = job_dirs
    result = export_ssis(jobs, out, opts, flows=flows or None)

    t = Table(title=f"SSIS export: {result.project_dir.name}")
    for col in ("Job", "Exact", "Approximate", "Placeholder"):
        t.add_column(col, justify="left" if col == "Job" else "right")
    per: dict[str, Counter[str]] = {}
    for i in result.items:
        per.setdefault(i.job, Counter())[i.status] += 1
    for job, c in per.items():
        t.add_row(job, str(c["exact"]), str(c["approximate"]), str(c["placeholder"]))
    console.print(t)
    console.print(
        f"{len(jobs)} job(s) -> {len(result.packages)} package(s): "
        + ", ".join(p.name for p in result.packages),
        soft_wrap=True,
    )
    if flows:
        console.print(
            f"{len(flows)} flow(s) -> {len(result.flow_packages)} control-flow package(s): "
            + ", ".join(result.flow_packages),
            soft_wrap=True,
        )
    for w in result.warnings:
        console.print(f"[yellow]{w}[/yellow]", soft_wrap=True)
    if result.problems:
        console.print(f"[red]{len(result.problems)} structural problem(s):[/red]")
        for p in result.problems[:20]:
            console.print(f"  {p}", soft_wrap=True)
    else:
        console.print("Structural checks passed; open the solution in an SSIS designer to check.")
    console.print(f"Solution: {result.solution}", soft_wrap=True)
    console.print(f"Report: {result.report}", soft_wrap=True)
    if result.problems:
        raise typer.Exit(1)


@app.command("import")
def import_(
    path: Annotated[
        Path, typer.Argument(help="An .slnx/.sln, .dtproj or .dtsx file, or a folder.")
    ],
    out: Annotated[Path, typer.Option("--out", "-o", help="Folder for jobs and the report.")],
    report_only: Annotated[
        bool, typer.Option("--report-only", help="Write only report.md and inventory.xlsx.")
    ] = False,
    files_folder: Annotated[
        str | None,
        typer.Option(
            "--files-folder",
            help="Folder in OUT for the files jobs read and write; hard-coded package paths "
            "are mapped there ('.' keeps them next to the jobs). Default: files.",
        ),
    ] = None,
) -> None:
    """Convert SSIS / KingswaySoft packages into YAML jobs (same as `d365 import ssis`).

    OUT becomes a project folder (see `d365 project list`)."""
    importcmd.ssis(path, out, report_only, files_folder)
