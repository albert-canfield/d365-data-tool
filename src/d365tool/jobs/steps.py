"""Make a step's tables in a SQLite connection: SQL, compiled transform or script.

The runner, the offline check and the designer preview all run steps through
`execute_step`, so a transform behaves the same everywhere.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from d365tool.jobs.compile import (
    ColumnsFn,
    Compiled,
    CompileError,
    NeedColumns,
    compile_transform,
)
from d365tool.jobs.models import Job, Step
from d365tool.jobs.script import (
    ScriptControl,
    ScriptError,
    ScriptStopped,
    check_script,
    run_script_ex,
)
from d365tool.jobs.sqlfuncs import error_text


class StepError(Exception):
    pass


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def table_columns(con: sqlite3.Connection, table: str) -> list[str] | None:
    row = con.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') AND lower(name) = ?",
        (table.lower(),),
    ).fetchone()
    if row is None:
        return None
    return [c[0] for c in con.execute(f"SELECT * FROM {q(row[0])} LIMIT 0").description]


def compile_step(
    step: Step, columns: ColumnsFn, vars: dict[str, Any] | set[str] | None = None
) -> Compiled:
    """The SQL a step runs (a plain SQL step is one statement)."""
    if step.sql is not None:
        return Compiled([(step.name, step.sql)])
    if step.transform is None:
        raise CompileError("a script step has no SQL")
    return compile_transform(step.name, step.transform, columns, vars)


def execute_step(
    con: sqlite3.Connection,
    step: Step,
    params: dict[str, Any],
    *,
    base_dir: Path,
    log: Callable[[str], None] | None = None,
    columns: ColumnsFn | None = None,
    run_scripts: bool = True,
    stop: Callable[[], bool] | None = None,
    script_control: ScriptControl | None = None,
) -> dict[str, int]:
    """Create the step's tables; returns rows per table. A row count's var is set in
    `params`. `columns` overrides how input columns are found (the offline check passes
    None for inputs it doesn't know). Without `run_scripts` a script step only gets an
    empty output table, after a syntax check. `stop` is polled while a script runs; when it
    returns true the script is ended and ScriptStopped raised."""
    cols = columns or (lambda t: table_columns(con, t))
    try:
        if step.script is not None:
            return _script(
                con, step, params, base_dir, log, cols, run_scripts, stop, script_control
            )
        compiled = compile_step(step, cols, params)
    except (NeedColumns, ScriptStopped):
        raise
    except (CompileError, ScriptError) as e:
        raise StepError(str(e)) from None
    out: dict[str, int] = {}
    try:
        for stmt in compiled.prep:
            con.execute(stmt)
        for op in compiled.ops:
            op.run(con, params)
        for table, select in compiled.tables:
            con.execute(f"DROP TABLE IF EXISTS {q(table)}")
            con.execute(f"CREATE TABLE {q(table)} AS {select}", params)
            out[table] = con.execute(f"SELECT count(*) FROM {q(table)}").fetchone()[0]
        for select, message in compiled.checks:
            n = con.execute(select, params).fetchone()[0]
            if n:
                raise StepError(f"{n} {message}")
        if compiled.var:
            var, select = compiled.var
            params[var] = con.execute(select, params).fetchone()[0]
            if log:
                log(f"step {step.name}: :{var} = {params[var]}")
    except (sqlite3.Error, ValueError) as e:
        raise StepError(error_text(e)) from None
    finally:
        for t in compiled.drop:
            try:
                con.execute(f"DROP TABLE IF EXISTS temp.{q(t)}")
            except sqlite3.Error:
                pass
    return out


def _script(
    con: sqlite3.Connection,
    step: Step,
    params: dict[str, Any],
    base_dir: Path,
    log: Callable[[str], None] | None,
    cols: ColumnsFn,
    run: bool,
    stop: Callable[[], bool] | None = None,
    control: ScriptControl | None = None,
) -> dict[str, int]:
    spec = step.script
    assert spec is not None
    if not run:
        problems = check_script(spec, base_dir)
        if problems:
            raise ScriptError("; ".join(problems))
        out = list(spec.columns) or (cols(spec.inputs[0]) if spec.inputs else ["_"])
        if out is None:
            raise NeedColumns(f"the columns of '{spec.inputs[0]}' are not known")
        tables = {step.name: out or ["_"]}
        for o, table in spec.output_tables(step.name).items():
            if o is not None:
                tables[table] = list(spec.extra_outputs[o]) or ["_"]
        for table, tcols in tables.items():
            con.execute(f"DROP TABLE IF EXISTS {q(table)}")
            con.execute(f"CREATE TABLE {q(table)} ({', '.join(q(c) for c in tcols)})")
        return dict.fromkeys(tables, 0)
    res = run_script_ex(
        con,
        step.name,
        spec,
        vars=dict(params),
        base_dir=base_dir,
        log=log,
        stop=stop,
        control=control,
    )
    for k, v in res.vars.items():
        known = next((p for p in params if p.lower() == k.lower()), None)
        if known is not None:
            params[known] = v
            if log:
                log(f"step {step.name}: :{known} = {v}")
    return res.rows


def row_count_vars(job: Job) -> dict[str, int]:
    """Vars set by row-count steps (0 until the step runs)."""
    out: dict[str, int] = {}
    for s in job.steps:
        if s.transform is not None and s.transform.type == "row_count":
            out[s.transform.variable] = 0  # type: ignore[union-attr]
    return out
