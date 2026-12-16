"""`d365 script`: SSIS script compatibility (C# / VB.NET script steps): check .NET, compile,
convert to Python, switch back, and compare the two versions."""

from __future__ import annotations

import asyncio
import csv
import sqlite3
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from d365tool.cli._common import console, fail

app = typer.Typer(no_args_is_help=True)

StepOpt = Annotated[str, typer.Option("--step", "-s", help="Name of the script step.")]


def _open(path: Path):  # noqa: ANN202
    from d365tool.jobs.io import JobDocument

    if not path.is_file():
        raise fail(f"{path}: not found")
    try:
        doc = JobDocument.open(path)
        return doc, doc.job()
    except Exception as e:  # noqa: BLE001
        raise fail(f"{path}: {e}") from None


def _step(job, name: str):  # noqa: ANN001, ANN202
    step = next((s for s in job.steps if s.name.lower() == name.lower()), None)
    if step is None or step.script is None:
        raise fail(f"no script step named {name}")
    return step


def _print_diags(res) -> None:  # noqa: ANN001
    for d in res.diagnostics:
        color = "red" if d.severity == "error" else "yellow"
        console.print(f"[{color}]{d.severity}[/{color}] {escape(str(d))}")


@app.command("check")
def check() -> None:
    """Is .NET installed for C# / VB.NET scripts, and is the script host built?"""
    from d365tool.scripts import csharp

    d = csharp.find_dotnet(refresh=True)
    if d is None or not d.usable:
        console.print(escape(csharp.missing_message(d)))
        raise typer.Exit(1)
    rts = ", ".join(".".join(map(str, v)) for v in d.runtimes)
    console.print(f"dotnet: {d.path} (runtimes {rts})")
    try:
        console.print(f"script host: {csharp.host_dll()}")
    except csharp.DotnetMissing as e:
        console.print(f"[red]script host:[/red] {escape(str(e))}")
        raise typer.Exit(1) from None


@app.command("compile")
def compile_cmd(
    path: Annotated[Path, typer.Argument(help="A job file, or a .cs / .vb file.")],
    step: Annotated[str | None, typer.Option("--step", "-s", help="Script step (jobs).")] = None,
    task: Annotated[bool, typer.Option(help="A .cs / .vb file is a Script Task.")] = False,
) -> None:
    """Compile C# / VB.NET script code with the .NET host and list the diagnostics."""
    from d365tool.scripts import csharp

    try:
        if path.suffix.lower() in (".cs", ".vb"):
            language = "vb" if path.suffix.lower() == ".vb" else "csharp"
            code = path.read_text(encoding="utf-8-sig")
            if task:
                header = csharp.task_header(language, code, vars={}, base_dir=path.parent)
            else:
                from d365tool.jobs.transforms import ScriptStep

                spec = ScriptStep(language=language, code=code, output="none")
                header = csharp.component_header(
                    spec, code, con=None, input_table=None, input_cols=None, out_cols=[],
                    vars={}, base_dir=path.parent,
                )  # fmt: skip
            header["files"][0]["name"] = path.name
            res = csharp.compile_request(header)
        else:
            if not step:
                raise fail("--step is needed for a job file")
            _, job = _open(path)
            s = _step(job, step)
            if s.script.language == "python":
                raise fail(f"step {s.name} is Python")
            res = csharp.compile_job_step(job, s, path.parent)
    except csharp.DotnetMissing as e:
        raise fail(str(e)) from None
    _print_diags(res)
    if not res.ok:
        raise typer.Exit(1)
    console.print("[green]compiles[/green]")


@app.command("convert")
def convert(
    path: Annotated[Path, typer.Argument(help="Job file.")],
    step: StepOpt,
    dry_run: Annotated[bool, typer.Option(help="Print the Python; don't save.")] = False,
) -> None:
    """Convert a C# or VB.NET script step to Python (the original is kept as `original:`)."""
    from d365tool.scripts import csharp
    from d365tool.scripts.ops import ScriptOpError, convert_step, label

    doc, job = _open(path)
    s = _step(job, step)
    lang = label(s.script.language)
    try:
        cols, _ = csharp.step_columns(job, s, path.parent)
        tr = convert_step(doc, step, path.parent, cols)
        if dry_run:
            console.print(escape(tr.python))
        else:
            doc.save()
    except (ScriptOpError, OSError, ValueError) as e:
        raise fail(str(e)) from None
    console.print(escape(tr.report()))
    if not dry_run:
        console.print(f"saved {path} (back to {lang}: d365 script revert {path} --step {step})")


@app.command("revert")
def revert(path: Annotated[Path, typer.Argument(help="Job file.")], step: StepOpt) -> None:
    """Go back to the original C# / VB.NET code of a converted step."""
    from d365tool.scripts.ops import ScriptOpError, revert_step

    doc, _ = _open(path)
    try:
        revert_step(doc, step)
        doc.save()
    except (ScriptOpError, ValueError) as e:
        raise fail(str(e)) from None
    console.print(f"step {step} runs its original code again")


@app.command("convert-file")
def convert_file(
    file: Annotated[
        Path, typer.Argument(help="A .cs or .vb file (Script Component or Script Task).")
    ],
    out: Annotated[Path | None, typer.Option("--out", "-o", help="Write the Python here.")] = None,
    output: Annotated[
        str | None, typer.Option(help="sync, async or none (default: from the code).")
    ] = None,
    task: Annotated[bool, typer.Option(help="The code is a Script Task.")] = False,
) -> None:
    """Convert a C# or VB.NET script file to Python and print the report."""
    from d365tool.translate.csharp_to_python import translate

    if not file.is_file():
        raise fail(f"{file}: not found")
    tr = translate(
        file.read_text(encoding="utf-8-sig"),
        language="vb" if file.suffix.lower() == ".vb" else "csharp",
        kind="task" if task else None,
        output=output,
    )
    if out is not None:
        out.write_text(tr.python, encoding="utf-8")
        console.print(f"wrote {out}")
    else:
        console.print(escape(tr.python))
    console.print(escape(tr.report()))


def _read_csv(path: Path, con: sqlite3.Connection) -> str:
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    if not rows:
        raise fail(f"{path} is empty")
    cols = rows[0]
    con.execute(f"CREATE TABLE input ({', '.join(chr(34) + c + chr(34) for c in cols)})")
    con.executemany(
        f"INSERT INTO input VALUES ({', '.join('?' for _ in cols)})",
        [[_num(v) for v in r] for r in rows[1:]],
    )
    return "input"


def _num(v: str):  # noqa: ANN202
    if v == "":
        return None
    for t in (int, float):
        try:
            return t(v)
        except ValueError:
            pass
    return v


@app.command("compare")
def compare(
    path: Annotated[Path, typer.Argument(help="Job file.")],
    step: StepOpt,
    sample: Annotated[int, typer.Option(help="Input rows to use.")] = 1000,
    input: Annotated[
        Path | None, typer.Option("--input", "-i", help="CSV of input rows (header = columns).")
    ] = None,
) -> None:
    """Run the C# / VB.NET and the Python version of a step on the same rows and diff them."""
    from d365tool.scripts import csharp
    from d365tool.scripts.ops import ScriptOpError, compare_step

    _, job = _open(path)
    s = _step(job, step)
    spec = s.script
    con = sqlite3.connect(":memory:")
    table = None
    sampler = None
    try:
        if input is not None:
            table = _read_csv(input, con)
        elif spec.inputs:
            from d365tool.jobs.transforms import table_ref
            from d365tool.ui.preview import Sampler, node_for_table

            sampler = Sampler(job, path.parent, rows=sample)
            t = table_ref(spec.inputs[0])
            asyncio.run(sampler.run_until(node_for_table(job, t)))
            con, table = sampler.con, t
            for note in sampler.notes:
                console.print(f"[dim]{escape(note)}[/dim]")
        cols = (
            [c[0] for c in con.execute(f'SELECT * FROM "{table}" LIMIT 0').description]
            if (table)
            else None
        )
        rep = compare_step(
            con, table, s.name, spec, vars=dict(job.vars), base_dir=path.parent,
            columns=cols, sample=sample,
        )  # fmt: skip
    except (ScriptOpError, csharp.DotnetMissing, ValueError) as e:
        raise fail(str(e)) from None
    finally:
        if sampler is not None:
            sampler.close()
    console.print(escape(rep.summary()))
    if not rep.identical:
        raise typer.Exit(1)
