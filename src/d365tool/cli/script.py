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
def check(
    job: Annotated[
        Path | None,
        typer.Argument(help="A job file: check its script steps. Without one: check .NET."),
    ] = None,
    step: Annotated[str | None, typer.Argument(help="Only this script step.")] = None,
) -> None:
    """Check script steps without running them (Python syntax, process() and its
    signature for the mode, the hooks, returned columns; C# / VB.NET compiled with .NET when
    it is installed). Without a job: is .NET installed for C# / VB.NET scripts, and is the
    script host built?"""
    from d365tool.scripts import csharp

    if job is not None:
        _check_job(job, step)
        return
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


def _script_steps(job, step: str | None) -> list:  # noqa: ANN001
    if step is not None:
        return [_step(job, step)]
    steps = [s for s in job.steps if s.script is not None]
    if not steps:
        raise fail(f"job {job.job} has no script steps")
    return steps


def _check_job(path: Path, step: str | None) -> None:
    from d365tool.jobs.script import ScriptError, script_source
    from d365tool.scripts import csharp
    from d365tool.scripts.check import check_code

    _, job = _open(path)
    errors = 0
    for s in _script_steps(job, step):
        spec = s.script
        where = f"{s.name}" + (f" ({spec.file})" if spec.file else "")
        try:
            code, _ = script_source(spec, path.parent)
        except ScriptError as e:
            console.print(f"[red]error[/red] {escape(where)}: {escape(str(e))}")
            errors += 1
            continue

        def compiler(c: str, s=s):  # noqa: ANN001, ANN202
            return csharp.compile_job_step(job, s, path.parent, c)

        res = check_code(
            code, spec.language, mode=spec.mode, columns=list(spec.columns), compiler=compiler
        )
        if not res.diagnostics and not res.note:
            console.print(f"[green]ok[/green] {escape(where)}")
        for d in res.diagnostics:
            color = "red" if d.severity == "error" else "yellow"
            console.print(
                f"[{color}]{d.severity}[/{color}] {escape(where)} line {d.line}:{d.column}: "
                f"{escape(d.message)}"
            )
        if res.note:
            console.print(f"[yellow]note[/yellow] {escape(where)}: {escape(res.note)}")
        errors += len(res.errors)
    if errors:
        raise typer.Exit(1)


@app.command("test")
def test(
    job: Annotated[Path, typer.Argument(help="Job file.")],
    step: Annotated[str, typer.Argument(help="Name of the script step.")],
    sample: Annotated[int, typer.Option(help="Input rows to use (at most 10000).")] = 200,
    input: Annotated[
        Path | None,
        typer.Option("--input", "-i", help="CSV of input rows (header = columns)."),
    ] = None,
    logs: Annotated[
        Path | None, typer.Option(help="Log folder root of the job's runs (default ./logs).")
    ] = None,
    timeout: Annotated[float, typer.Option(help="Seconds before the script is stopped.")] = 60.0,
    rows: Annotated[int, typer.Option(help="Output rows to print.")] = 20,
) -> None:
    """Run a Python script step on sample rows without running the job: the step's input
    from the job's latest run (dry runs count), or a CSV. Nothing is written: no
    destinations run, and files the script writes through ctx go to a temporary folder."""
    from rich.table import Table

    from d365tool.jobs.script import ScriptError, script_source
    from d365tool.oscompat import user_path
    from d365tool.scripts import testrun

    _, job_ = _open(job)
    s = _step(job_, step)
    spec = s.script
    base = job.parent
    try:
        code, _ = script_source(spec, base)
        n = testrun.clamp_sample(sample)
        if input is not None:
            if not input.is_file():
                raise fail(f"{input}: not found")
            smp = testrun.sample_from_csv(input.read_text(encoding="utf-8-sig"), n, input.name)
            db = testrun.latest_run_db(logs or Path("logs"), job_.job)
            if len(spec.inputs) > 1 and db is not None:
                smp.tables, missing = testrun.tables_from_run(db, list(spec.inputs[1:]))
                if missing:
                    smp.notes.append(f"ctx.tables has no {', '.join(missing)}")
        elif spec.inputs:
            db = testrun.latest_run_db(logs or Path("logs"), job_.job)
            if db is None:
                raise fail(
                    f"no run of {job_.job} under {logs or Path('logs')}: do a dry run first "
                    "(d365 run --dry-run), or pass --input rows.csv"
                )
            smp = testrun.sample_from_run(db, list(spec.inputs), n)
        else:
            smp = None
        filename = str(user_path(spec.file, base)) if spec.file else "<script>"
        out = testrun.run_test(
            spec,
            code,
            smp,
            base_dir=base,
            vars=dict(job_.vars),
            timeout=min(timeout, spec.timeout),
            filename=filename,
            shown=spec.file or "script",
        )
    except (testrun.SampleError, ScriptError, OSError) as e:
        raise fail(str(e)) from None
    console.print(f"[dim]sample: {escape(out.source)}[/dim]")
    for note in out.notes:
        console.print(f"[dim]{escape(note)}[/dim]")
    for line in out.logs:
        console.print(f"[dim]log:[/dim] {escape(line)}")
    if out.rows and len(out.columns) * 8 > console.width:
        # Too wide for a table: one block per row, empty values left out.
        for n, r in enumerate(out.rows[: max(rows, 0)], 1):
            filled = [(c, v) for c, v in zip(out.columns, r, strict=False) if v not in (None, "")]
            empty = len(out.columns) - len(filled)
            console.print(f"[bold]row {n}[/bold] [dim]({empty} empty)[/dim]")
            for c, v in filled:
                console.print(f"  {escape(c)}: {escape(str(v))}")
    elif out.rows:
        t = Table(*out.columns, show_lines=False)
        for r in out.rows[: max(rows, 0)]:
            t.add_row(*["" if v is None else str(v) for v in r])
        console.print(t)
        if out.rows_out > rows:
            console.print(f"[dim]({out.rows_out - rows} more row(s) not shown)[/dim]")
    for f, size in out.files:
        console.print(
            f"[dim]written to a temporary folder (removed): {escape(f)} ({size} bytes)[/dim]"
        )
    if out.ok:
        console.print(f"[green]ok[/green] {escape(out.summary())}")
        return
    console.print(f"[red]{escape(out.summary())}[/red]")
    for fr in out.frames:
        console.print(f"  line {fr.line}{' in ' + fr.where if fr.where else ''}: {escape(fr.text)}")
    if out.traceback:
        console.print(f"[dim]{escape(out.traceback)}[/dim]")
    raise typer.Exit(1)
