"""Testing a Python script on sample rows, without running the job.

The sample is the step's input table from the job's latest run (its staging database
`<logs>/<job>/<run id>/job.sqlite`, dry run or real run, read only), or rows from a CSV.
The code runs in the usual script worker process with a timeout, on an in-memory copy of
the rows; nothing is written: no destinations run, and files the script writes through
`ctx.write_file` / `ctx.open_file` go to a temporary folder that is removed afterwards.
"""

from __future__ import annotations

import csv
import io
import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from d365tool.jobs.script import ScriptError, q, stream_process, worker_command
from d365tool.jobs.transforms import ScriptStep, table_ref
from d365tool.oscompat import safe_name

DEFAULT_SAMPLE = 200
MAX_SAMPLE = 10_000
SHOW_ROWS = 200
MAX_OTHER_ROWS = 50_000
DEFAULT_TIMEOUT = 60.0
MAX_LOGS = 500
MAX_CSV_BYTES = 20 * 1024 * 1024
REDIRECT_NOTE = (
    "Nothing is written: no destinations run, and files the script writes with "
    "ctx.write_file or ctx.open_file go to a temporary folder that is removed after the "
    "test. Code that writes files another way (open(), libraries) is not redirected."
)


class SampleError(ValueError):
    """No sample rows: no run database, a missing table, or an unreadable CSV."""


@dataclass
class Sample:
    columns: list[str]
    rows: list[list[Any]]
    source: str
    total: int | None = None  # rows in the whole table
    tables: dict[str, tuple[list[str], list[list[Any]]]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def clamp_sample(n: Any, default: int = DEFAULT_SAMPLE) -> int:
    try:
        v = int(str(n).strip())
    except (TypeError, ValueError):
        return default
    return max(1, min(v, MAX_SAMPLE))


def run_folder(logs: Path, job_name: str) -> Path:
    return logs / safe_name(job_name, default="job", strict=True, max_len=60)


def latest_run_db(logs: Path, job_name: str) -> Path | None:
    """The staging database of the job's latest run (dry or real) under `logs`."""
    folder = run_folder(logs, job_name)
    try:
        dbs = [p / "job.sqlite" for p in folder.iterdir() if (p / "job.sqlite").is_file()]
    except OSError:
        return None
    if not dbs:
        return None
    return max(dbs, key=lambda p: (p.stat().st_mtime, p.parent.name))


def _ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
    con.execute("PRAGMA query_only = 1")
    return con


def _plain(v: Any) -> Any:
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return v


def _tables(con: sqlite3.Connection) -> dict[str, str]:
    rows = con.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
    return {r[0].lower(): r[0] for r in rows}


def other_tables(
    con: sqlite3.Connection, names: list[str]
) -> tuple[dict[str, tuple[list[str], list[list[Any]]]], list[str]]:
    """The step's other inputs (ctx.tables) from a run database, and what was missing."""
    have = _tables(con)
    out: dict[str, tuple[list[str], list[list[Any]]]] = {}
    missing = []
    for t in names:
        real = have.get(t.lower())
        if real is None:
            missing.append(t)
            continue
        cur = con.execute(f"SELECT * FROM {q(real)} LIMIT {MAX_OTHER_ROWS}")
        out[t] = ([c[0] for c in cur.description], [[_plain(v) for v in r] for r in cur])
    return out, missing


def tables_from_run(
    db: Path, names: list[str]
) -> tuple[dict[str, tuple[list[str], list[list[Any]]]], list[str]]:
    """Other input tables (ctx.tables) from a run database, and the names it lacks."""
    try:
        con = _ro(db)
    except sqlite3.Error:
        return {}, list(names)
    try:
        return other_tables(con, [table_ref(n) for n in names])
    except sqlite3.Error:
        return {}, list(names)
    finally:
        con.close()


def sample_from_run(db: Path, inputs: list[str], n: int = DEFAULT_SAMPLE) -> Sample:
    """The first `n` rows of the step's input table in a run database (read only)."""
    if not inputs:
        raise SampleError("the step has no input table")
    names = [table_ref(i) for i in inputs]
    run = db.parent.name
    when = datetime.fromtimestamp(db.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    try:
        con = _ro(db)
    except sqlite3.Error as e:
        raise SampleError(f"can't open the database of run {run}: {e}") from None
    try:
        have = _tables(con)
        real = have.get(names[0].lower())
        if real is None:
            raise SampleError(
                f"run {run} has no table '{names[0]}' (it stopped before that step, or the "
                "step's input changed since); run the job again (a dry run is enough) or use "
                "a CSV"
            )
        total = con.execute(f"SELECT count(*) FROM {q(real)}").fetchone()[0]
        cur = con.execute(f"SELECT * FROM {q(real)} LIMIT ?", (n,))
        cols = [c[0] for c in cur.description]
        rows = [[_plain(v) for v in r] for r in cur]
        tables, missing = other_tables(con, names[1:])
    except sqlite3.Error as e:
        raise SampleError(f"can't read the database of run {run}: {e}") from None
    finally:
        con.close()
    s = Sample(
        cols,
        rows,
        f"the first {len(rows)} of {total} rows of '{names[0]}' from run {run} ({when})",
        total,
        tables,
    )
    if missing:
        s.notes.append(f"ctx.tables has no {', '.join(missing)}: not in run {run}")
    return s


def sample_from_csv(text: str, n: int = DEFAULT_SAMPLE, name: str = "CSV") -> Sample:
    """Rows from CSV text (the first line holds the column names; values stay text)."""
    text = text.lstrip("﻿")
    if not text.strip():
        raise SampleError("the CSV is empty")
    head = text[:4096]
    try:
        dialect: Any = csv.Sniffer().sniff(head.split("\n", 1)[0] + "\n", delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    try:
        header = next(reader)
    except (StopIteration, csv.Error) as e:
        raise SampleError(f"can't read the CSV: {e}") from None
    cols = [c.strip() or f"column{i + 1}" for i, c in enumerate(header)]
    if len({c.lower() for c in cols}) != len(cols):
        raise SampleError("the CSV has the same column name twice")
    rows: list[list[Any]] = []
    total = 0
    try:
        for r in reader:
            if not any(x.strip() for x in r):
                continue
            total += 1
            if len(rows) < n:
                rows.append((list(r) + [None] * len(cols))[: len(cols)])
    except csv.Error as e:
        raise SampleError(f"can't read the CSV: {e}") from None
    return Sample(cols, rows, f"the first {len(rows)} of {total} rows of {name}", total)


@dataclass
class Frame:
    line: int
    where: str
    text: str


@dataclass
class TestOutcome:
    ok: bool
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    rows_in: int = 0
    rows_out: int = 0
    outputs: dict[str, int] = field(default_factory=dict)  # other outputs -> rows
    logs: list[str] = field(default_factory=list)
    error: str | None = None
    error_row: int | None = None
    error_line: int | None = None
    frames: list[Frame] = field(default_factory=list)
    traceback: str = ""
    seconds: float = 0.0
    files: list[tuple[str, int]] = field(default_factory=list)  # redirected writes
    vars: dict[str, Any] = field(default_factory=dict)
    timed_out: bool = False
    source: str = ""
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        head = f"{self.rows_in} row(s) in, {self.rows_out} row(s) out in {self.seconds:.1f} s"
        if self.ok:
            return head
        where = f" (row {self.error_row})" if self.error_row else ""
        return f"failed{where}: {self.error}"


_FRAME_RE = re.compile(r'File "(?P<file>[^"]+)", line (?P<line>\d+)(?:, in (?P<fn>\S+))?')


def map_traceback(tb: str, filename: str, code: str, shown: str) -> tuple[list[Frame], str]:
    """The traceback frames that are in the script (line numbers of the code in the
    editor), and the traceback with the script's path shown as `shown`."""
    lines = code.splitlines()
    frames: list[Frame] = []
    kept: list[str] = []
    keep = True
    for ln in tb.splitlines():
        m = _FRAME_RE.search(ln) if ln.startswith("  File ") else None
        if m is not None:
            keep = m.group("file") == filename
            if keep:
                n = int(m.group("line"))
                text = lines[n - 1].strip() if 0 < n <= len(lines) else ""
                frames.append(Frame(n, m.group("fn") or "", text))
        elif ln.startswith("Traceback ("):
            kept.append(ln)
            keep = False  # lines of the worker's own frames come next
            continue
        elif not ln.startswith(" "):
            keep = True
        if keep:
            kept.append(ln)
    return frames, "\n".join(kept).replace(f'"{filename}"', f'"{shown}"')


def run_test(
    spec: ScriptStep,
    code: str,
    sample: Sample | None,
    *,
    base_dir: Path,
    vars: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    filename: str = "<script>",
    shown: str | None = None,
    show: int = SHOW_ROWS,
) -> TestOutcome:
    """Run Python script code on the sample in the script worker; nothing is written."""
    from d365tool.scripts import csharp

    if spec.language != "python":
        raise SampleError(
            "Test runs Python scripts; C# and VB.NET run in a dry run of the job (or "
            "Compare after converting to Python)"
        )
    out = TestOutcome(ok=False, source=sample.source if sample else "no input rows")
    if sample is not None:
        out.notes += sample.notes
    con = sqlite3.connect(":memory:")
    sandbox = Path(tempfile.mkdtemp(prefix="d365-script-test-"))
    input_table = None
    try:
        main_cols: list[str] | None = None
        if sample is not None:
            main_cols = list(sample.columns)
            con.execute(f"CREATE TABLE input ({', '.join(q(c) for c in main_cols)})")
            con.executemany(
                f"INSERT INTO input VALUES ({', '.join('?' for _ in main_cols)})", sample.rows
            )
            input_table = "input"
            out.rows_in = len(sample.rows)
        out_cols = list(spec.columns) or list(main_cols or []) or ["_"]
        targets: dict[str | None, tuple[str, list[str]]] = {None: ("output", out_cols)}
        for o, cols in spec.extra_outputs.items():
            targets[o] = (f"output__{len(targets)}", list(cols) or ["_"])
        for table, cols in targets.values():
            con.execute(f"CREATE TABLE {q(table)} ({', '.join(q(c) for c in cols)})")
        tables = {
            t: {"columns": cols, "rows": rows}
            for t, (cols, rows) in (sample.tables if sample else {}).items()
        }
        header: dict[str, Any] = {
            "mode": spec.mode,
            "code": code,
            "filename": filename,
            "columns": main_cols,
            "out_columns": out_cols,
            "vars": dict(vars or {}),
            "tables": tables,
            "on_error": spec.on_error,
            "path_map": csharp.resolve_path_map(spec.path_map, base_dir),
            "connections": csharp.resolve_connections(spec.connections, base_dir),
            "outputs": {o: list(cols) for o, cols in spec.extra_outputs.items()},
            "column_types": dict(spec.column_types),
            "sandbox": str(sandbox),
        }

        def log(m: str) -> None:
            if len(out.logs) < MAX_LOGS:
                out.logs.append(m.removeprefix("test: "))

        start = time.monotonic()
        try:
            res = stream_process(
                worker_command(),
                header,
                con=con,
                input_table=input_table,
                targets=targets,
                timeout=timeout,
                cwd=base_dir if base_dir.is_dir() else sandbox,
                label="test",
                log=log,
            )
            out.ok = True
            out.vars = dict(res.vars)
        except ScriptError as e:
            out.error = str(e.args[0]) if e.args else "error"
            out.error_row = e.row
            out.timed_out = "(timeout)" in out.error
            if e.traceback:
                out.frames, out.traceback = map_traceback(
                    e.traceback, filename, code, shown or filename
                )
                if out.frames:
                    out.error_line = out.frames[-1].line
        out.seconds = time.monotonic() - start
        out.columns = out_cols
        cur = con.execute(f"SELECT * FROM {q('output')} LIMIT ?", (show,))
        out.rows = [list(r) for r in cur]
        out.rows_out = con.execute(f"SELECT count(*) FROM {q('output')}").fetchone()[0]
        for o, (table, _) in targets.items():
            if o is not None:
                out.outputs[o] = con.execute(f"SELECT count(*) FROM {q(table)}").fetchone()[0]
    finally:
        con.close()
        out.files = [
            (p.relative_to(sandbox).as_posix(), p.stat().st_size)
            for p in sorted(sandbox.rglob("*"))
            if p.is_file()
        ]
        shutil.rmtree(sandbox, ignore_errors=True)
    return out
