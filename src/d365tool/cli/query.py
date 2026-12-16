"""`d365 query` command: SQL → FetchXML (+ local SQLite), DML through the write engine, TDS."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.table import Table

from d365tool.cli._common import (
    ProfileOpt,
    console,
    err_console,
    fail,
    load_profile,
    make_client,
    run,
)
from d365tool.config import Profile, ProfileKind
from d365tool.metadata.models import UnknownEntityError
from d365tool.query_runner import (
    DEFAULT_MAX_LOCAL_ROWS,
    DmlResult,
    QueryResult,
    TdsUnavailableError,
    execute_dml,
    explain_query,
    fetchxml_sql,
    plan_dml,
    run_query,
    run_tds,
)
from d365tool.sql import SqlTranslationError, is_dml

PREVIEW_ROWS = 100
DEFAULT_COMPARE_ROWS = 10_000
DML_CONFIRM_ABOVE = 50


def _write(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    match path.suffix.lower():
        case ".xlsx":
            from openpyxl import Workbook

            wb = Workbook(write_only=True)
            ws = wb.create_sheet("query")
            ws.append(header)
            for r in rows:
                ws.append(r)
            wb.save(path)
        case ".parquet":
            try:
                import pyarrow as pa
                import pyarrow.parquet as pq
            except ImportError as e:
                raise fail("Parquet needs the extra: uv sync --extra parquet") from e
            cols = {h: [r[i] for r in rows] for i, h in enumerate(header)}
            pq.write_table(pa.table(cols), path)
        case _:
            with path.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(header)
                w.writerows(["" if v is None else v for v in r] for r in rows)


def _call(coro: Any) -> Any:
    try:
        return run(coro)
    except SqlTranslationError as e:
        raise fail(str(e)) from e
    except UnknownEntityError as e:
        raise fail(str(e.args[0]) if e.args else str(e)) from e
    except TdsUnavailableError as e:
        raise fail(str(e)) from e


def _show(result: QueryResult, out: Path | None) -> None:
    for w in result.warnings:
        err_console.print(f"[yellow]Warning:[/yellow] {w}")
    header, rows = result.header, result.rows
    if out:
        _write(out, header, rows)
        console.print(f"Wrote {len(rows)} rows to {out}")
        return
    table = Table(*header, show_lines=False)
    for r in rows[:PREVIEW_ROWS]:
        table.add_row(*("" if v is None else str(v) for v in r))
    console.print(table)
    more = f" (showing first {PREVIEW_ROWS}; use --out for all)" if len(rows) > PREVIEW_ROWS else ""
    console.print(f"{len(rows)} rows{more}")


def _dml(
    name: str,
    prof: Profile,
    sql: str,
    execute: bool,
    yes: bool,
    max_local_rows: int | None,
    logs: Path | None,
) -> None:
    from d365tool.cli.load import _exit_code, print_plan, print_result
    from d365tool.write import WriteGuardError, WriteSpecError

    if execute and not prof.allow_writes:
        raise fail(
            f"Profile '{name}' is read-only. Set allow_writes: true on it to write, "
            "or leave out --execute for a dry run."
        )
    try:
        res: DmlResult = _call(
            plan_dml(name, prof, sql, max_local_rows=max_local_rows, client_factory=make_client)
        )
    except WriteSpecError as e:
        raise fail(str(e)) from None
    for w in res.warnings:
        err_console.print(f"[yellow]Warning:[/yellow] {w}")
    plan = res.plan
    print_plan(plan, not execute)
    if not execute:
        console.print(
            f"Dry run: nothing written. {res.statement.action} would affect {plan.total} "
            f"records of {plan.entity}. Add --execute to write."
        )
        return
    if plan.invalid_count and plan.spec.errors.mode == "fail":
        raise fail(f"{plan.invalid_count} invalid rows; nothing written.")
    if plan.total == 0:
        console.print("Nothing to write.")
        return
    if plan.total > DML_CONFIRM_ABOVE and not yes:
        typer.confirm(
            f"{res.statement.action.capitalize()} {plan.total} records of {plan.entity} "
            f"in profile '{name}'?",
            abort=True,
        )
    try:
        result = run(execute_dml(name, prof, plan.id, log_root=logs, client_factory=make_client))
    except WriteGuardError as e:
        raise fail(str(e)) from None
    print_result(result)
    raise typer.Exit(_exit_code(result))


def _compare(name: str, prof: Profile, sql: str | None, max_rows: int | None) -> None:
    from d365tool.sqlcompare import GOLDEN_QUERIES, Comparison, compare_tds

    if sql and is_dml(sql):
        raise fail("--compare-tds only runs SELECT statements; nothing is written")
    queries = [("query", sql)] if sql else GOLDEN_QUERIES
    colour = {"same": "green", "different": "red", "failed": "red", "skipped": "yellow"}

    def show(c: Comparison) -> None:
        counts = "" if c.fetch_rows is None else f" FetchXML {c.fetch_rows:,}"
        counts += "" if c.tds_rows is None else f" / TDS {c.tds_rows:,} rows"
        console.print(
            f"[{colour[c.status]}]{c.status:<9}[/{colour[c.status]}] {c.name}{counts}",
            highlight=False,
        )
        lines = c.differences if c.status != "skipped" else []
        if c.status in ("skipped", "failed") and c.detail:
            lines = [c.detail]
        for line in lines:
            console.print(f"          {line}", markup=False, highlight=False)

    results = _call(
        compare_tds(
            name, prof, queries, max_rows=max_rows, client_factory=make_client, on_result=show
        )
    )
    tally = {s: sum(r.status == s for r in results) for s in colour}
    console.print(", ".join(f"{n} {s}" for s, n in tally.items() if n) or "nothing compared")
    if tally["different"] or tally["failed"]:
        raise typer.Exit(1)


def query(
    sql: Annotated[
        str | None, typer.Argument(help="T-SQL: SELECT, or INSERT / UPDATE / DELETE")
    ] = None,
    profile: ProfileOpt = None,
    out: Annotated[
        Path | None, typer.Option("--out", "-o", help="Write results to .csv, .xlsx or .parquet")
    ] = None,
    explain_: Annotated[
        bool,
        typer.Option("--explain", help="Show the FetchXML, local SQLite step and back end"),
    ] = False,
    page_size: Annotated[int | None, typer.Option(help="FetchXML page size")] = None,
    max_local_rows: Annotated[
        int,
        typer.Option(help="Most rows read from the server for local evaluation (0: no limit)"),
    ] = DEFAULT_MAX_LOCAL_ROWS,
    from_fetchxml: Annotated[
        Path | None,
        typer.Option("--from-fetchxml", help="Read a FetchXML file, convert it to SQL and run it"),
    ] = None,
    tds: Annotated[
        bool, typer.Option("--tds", help="Run read-only SQL as-is on the TDS (SQL) endpoint")
    ] = False,
    execute: Annotated[
        bool, typer.Option("--execute", help="INSERT / UPDATE / DELETE: write (default: dry run)")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation")] = False,
    logs: Annotated[
        Path | None, typer.Option(help="Write log folder root (default ./logs)")
    ] = None,
    compare_tds: Annotated[
        bool,
        typer.Option(
            "--compare-tds",
            help="Run the SELECT (or, without SQL, the built-in golden set) through FetchXML "
            "and through the TDS endpoint and report differences; read-only",
        ),
    ] = False,
    max_rows: Annotated[
        int, typer.Option(help="With --compare-tds: most rows read per side (0: no limit)")
    ] = DEFAULT_COMPARE_ROWS,
) -> None:
    """Run SQL against Dataverse (or --explain it). Data changes are dry runs unless --execute."""
    name, prof = load_profile(profile)
    cap = max_local_rows or None
    if compare_tds:
        if prof.kind != ProfileKind.DATAVERSE:
            raise fail(f"--compare-tds needs a Dataverse profile ('{name}' is {prof.kind_label})")
        if explain_ or execute or tds or out:
            raise fail("--compare-tds can't be combined with --explain, --execute, --tds or --out")
    if prof.kind != ProfileKind.DATAVERSE:
        if from_fetchxml is not None or tds:
            raise fail(
                f"--from-fetchxml and --tds need a Dataverse profile ('{name}' is "
                f"{prof.kind_label})"
            )
        if sql and is_dml(sql):
            raise fail(
                f"INSERT / UPDATE / DELETE are not available on {prof.kind_label} profiles; "
                "write with a job destination (type: fo / bc)"
            )
    if from_fetchxml is not None:
        if sql:
            raise fail("Give either SQL or --from-fetchxml, not both")
        try:
            xml = from_fetchxml.read_text(encoding="utf-8")
        except OSError as e:
            raise fail(f"Cannot read {from_fetchxml}: {e}") from None
        sql, fetch_page = _call(fetchxml_sql(name, prof, xml, client_factory=make_client))
        page_size = page_size or fetch_page
        err_console.print(f"SQL: {sql}", markup=False, highlight=False)
    if compare_tds:
        _compare(name, prof, sql, max_rows or None)
        return
    if not sql:
        raise fail("Give a SQL statement or --from-fetchxml FILE")

    if tds:
        if explain_:
            raise fail("--explain is not available with --tds")
        _show(_call(run_tds(prof, sql)), out)
        return
    if explain_:
        text = _call(
            explain_query(name, prof, sql, page_size=page_size, client_factory=make_client)
        )
        console.print(text, markup=False, highlight=False)
        return
    if is_dml(sql):
        _dml(name, prof, sql, execute, yes, cap, logs)
        return
    if execute:
        raise fail("--execute only applies to INSERT, UPDATE and DELETE")
    result = _call(
        run_query(
            name,
            prof,
            sql,
            page_size=page_size,
            max_local_rows=cap,
            client_factory=make_client,
        )
    )
    _show(result, out)
