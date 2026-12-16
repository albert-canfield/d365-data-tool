"""`d365 data-profile`: profile a data file, or a table of a SQLite database (such as a
run's staging database), without writing a job.

The rows are staged in a temporary SQLite database in batches and profiled there, so a
large file is never held in memory. The same profile as a job's `profile` step.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Annotated, Any

import typer

from d365tool.cli._common import console, fail

FILE_TYPES = {
    ".csv": "csv",
    ".tsv": "csv",
    ".txt": "csv",
    ".xlsx": "xlsx",
    ".xlsm": "xlsx",
    ".parquet": "parquet",
    ".json": "json",
    ".jsonl": "json",
    ".ndjson": "json",
    ".xml": "xml",
}
DB_TYPES = (".sqlite", ".sqlite3", ".db")
TABLE = "data"
BATCH = 5000


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _value(v: Any) -> Any:
    if v is None or isinstance(v, str | int | float | bytes):
        return v
    if isinstance(v, bool):
        return int(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return json.dumps(v, default=str) if isinstance(v, dict | list) else str(v)


def stage_file(con: sqlite3.Connection, path: Path, opts: dict[str, Any]) -> int:
    """Read a data file into the table `data`; returns the rows read."""
    from pydantic import TypeAdapter

    from d365tool.jobs.files import iter_file_source
    from d365tool.jobs.models import Source

    src = TypeAdapter(Source).validate_python({"path": str(path), **opts})
    n = 0
    cols: list[str] | None = None
    for batch in iter_file_source(src, lambda p: Path(p), path.parent, size=BATCH):  # type: ignore[arg-type]
        if cols is None:
            cols = list(batch.columns)
            con.execute(f"CREATE TABLE {TABLE} ({', '.join(_q(c) for c in cols) or '_'})")
        for c in batch.columns:
            if c not in cols:
                con.execute(f"ALTER TABLE {TABLE} ADD COLUMN {_q(c)}")
                cols.append(c)
        marks = ", ".join("?" for _ in cols)
        con.executemany(
            f"INSERT INTO {TABLE} VALUES ({marks})",
            ([_value(r.get(c)) for c in cols] for r in batch.rows),
        )
        n += len(batch.rows)
    if cols is None:
        con.execute(f"CREATE TABLE {TABLE} (_)")
    con.commit()
    return n


def data_profile(
    path: Annotated[
        Path, typer.Argument(help="Data file (csv, xlsx, parquet, json, xml) or SQLite database.")
    ],
    table: Annotated[
        str | None, typer.Option(help="Table to profile, for a SQLite database (e.g. a run's).")
    ] = None,
    sheet: Annotated[str | None, typer.Option(help="Excel sheet (default: the first).")] = None,
    delimiter: Annotated[
        str | None, typer.Option(help="CSV delimiter (default: ',' or tab for .tsv).")
    ] = None,
    encoding: Annotated[str, typer.Option(help="Text encoding of a CSV file.")] = "utf-8",
    column: Annotated[
        list[str] | None, typer.Option("--column", "-c", help="Only this column (repeatable).")
    ] = None,
    top: Annotated[int, typer.Option(help="Most common values kept per column.")] = 10,
    patterns: Annotated[int, typer.Option(help="Most common patterns kept per column.")] = 5,
    keys: Annotated[bool, typer.Option(help="Look for candidate keys.")] = True,
    key_threshold: Annotated[float, typer.Option(help="Lowest key strength reported.")] = 1.0,
    dependencies: Annotated[bool, typer.Option(help="Look for dependencies.")] = True,
    dependency_threshold: Annotated[
        float, typer.Option(help="Lowest dependency strength reported.")
    ] = 0.95,
    max_pair_columns: Annotated[
        int, typer.Option(help="Columns paired for keys and dependencies.")
    ] = 12,
    json_out: Annotated[
        Path | None, typer.Option("--json", help="Write the profile as JSON to this file.")
    ] = None,
    csv_out: Annotated[
        Path | None, typer.Option("--csv", help="Write a row per column to this CSV file.")
    ] = None,
) -> None:
    """Profile a data file or a staged table: per column the empty values, distinct values,
    minimum and maximum, lengths, most common values, inferred type and patterns; candidate
    keys and dependencies between columns."""
    from d365tool.jobs.profiling import ProfileOptions, profile_table, write_profile
    from d365tool.jobs.report import print_profile

    if not path.is_file():
        raise fail(f"{path} is not a file")
    opts = ProfileOptions(
        columns=list(column or []),
        top=top,
        patterns=patterns,
        keys=keys,
        key_threshold=key_threshold,
        dependencies=dependencies,
        dependency_threshold=dependency_threshold,
        max_pair_columns=max_pair_columns,
    )
    ext = path.suffix.lower()
    with tempfile.TemporaryDirectory(prefix="d365-profile-", ignore_cleanup_errors=True) as tmp:
        if ext in DB_TYPES:
            if not table:
                raise fail("a SQLite database needs --table")
            con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
            name = table
            label = f"{path.name}:{table}"
        else:
            typ = FILE_TYPES.get(ext)
            if typ is None:
                raise fail(f"unknown file type '{ext}'; use csv, xlsx, parquet, json, xml or a .db")
            src: dict[str, Any] = {"type": typ}
            if typ == "csv":
                src["encoding"] = encoding
                src["delimiter"] = delimiter or ("\t" if ext == ".tsv" else ",")
            if typ == "xlsx" and sheet:
                src["sheet"] = sheet
            con = sqlite3.connect(str(Path(tmp) / "profile.sqlite"))
            try:
                stage_file(con, path, src)
            except Exception as e:  # noqa: BLE001 - any reader error is the user's file
                con.close()
                raise fail(f"{path.name}: {e}") from None
            name = TABLE
            label = path.name
        try:
            profile = profile_table(con, name, opts)
        except (sqlite3.Error, ValueError) as e:
            raise fail(str(e)) from None
        finally:
            con.close()
    profile["table"] = label
    if json_out:
        write_profile(profile, json_out if json_out.suffix else json_out.with_suffix(".json"))
        console.print(f"Profile written to {json_out}", soft_wrap=True)
    if csv_out:
        write_profile(
            profile, csv_out if csv_out.suffix.lower() == ".csv" else csv_out.with_suffix(".csv")
        )
        console.print(f"Columns written to {csv_out}", soft_wrap=True)
    if not (json_out or csv_out):
        print_profile(label, profile, console)
