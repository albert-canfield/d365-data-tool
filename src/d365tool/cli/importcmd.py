"""`d365 import` commands."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Annotated

import typer
from rich.table import Table

from d365tool.cli._common import console, fail

app = typer.Typer(no_args_is_help=True)


@app.command("ssis")
def ssis(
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
    """Convert SSIS / KingswaySoft packages into YAML jobs plus a migration report.

    Works offline: nothing connects to Dataverse, and no secrets are read or written.
    """
    from d365tool.importers.ssis import SsisParseError, import_ssis

    try:
        result = import_ssis(path, out, report_only=report_only, files_folder=files_folder)
    except (SsisParseError, ValueError) as e:
        raise fail(str(e)) from None
    if not report_only:
        from d365tool import projects

        projects.Registry().add(out)

    t = Table(title=f"SSIS import: {result.project.name}")
    for col in ("Data flow", "Enabled", "Converted", "Partial", "Todo", "Job"):
        t.add_column(col, justify="right" if col in ("Converted", "Partial", "Todo") else "left")
    total: Counter[str] = Counter()
    for f in result.flows:
        c = Counter(x.status for x in f.components)
        total.update(c)
        t.add_row(
            f.executable.name,
            "yes" if f.job.enabled else "no",
            str(c["converted"]),
            str(c["partial"]),
            str(c["todo"]),
            f.file.name if f.file else "-",
        )
    console.print(t)
    console.print(
        f"{len(result.flows)} data flow(s); components: {total['converted']} converted, "
        f"{total['partial']} partial, {total['todo']} todo, {total['skipped']} skipped."
    )
    problems = [f for f in result.flows if f.problems]
    if problems:
        console.print(f"[yellow]{len(problems)} job(s) have table references to fix.[/yellow]")
    console.print(f"Report: {result.report}", soft_wrap=True)
    console.print(f"Inventory: {result.workbook}", soft_wrap=True)
    if not report_only and result.files_folder != ".":
        console.print(
            f"Files folder: {out / result.files_folder} (hard-coded package paths point here)",
            soft_wrap=True,
        )
