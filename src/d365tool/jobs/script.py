"""Run a script step: Python code over a table, in a separate process.

The code runs in a child process started with the same interpreter
(`sys.executable -I -m d365tool.jobs.script_worker`; in a frozen app the executable with
`--d365-script-worker`). Rows stream to it as JSON lines on stdin and come back on stdout,
so a rows-mode script never holds the whole table in memory; a timeout stops it.

Scripts are trusted code: the separate process keeps a crash or a hang from taking the
job down, but it is not a sandbox (the code can read files and use the network).
"""

from __future__ import annotations

import ast
import json
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from d365tool.jobs.script_worker import WORKER_FLAG
from d365tool.jobs.transforms import ScriptStep, table_ref
from d365tool.oscompat import no_window_flags, user_path

BATCH = 500
MAX_LOG_LINES = 200


class ScriptError(Exception):
    def __init__(self, message: str, row: int | None = None, tb: str = ""):
        super().__init__(message)
        self.row = row
        self.traceback = tb

    def __str__(self) -> str:
        head = f"row {self.row}: " if self.row else ""
        tail = f"\n{self.traceback}" if self.traceback else ""
        return f"{head}{self.args[0]}{tail}"


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def worker_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, WORKER_FLAG]
    return [sys.executable, "-I", "-m", "d365tool.jobs.script_worker"]


def script_source(spec: Any, base_dir: Path) -> tuple[str, str]:
    """(code, file name for tracebacks)."""
    if spec.code:
        return spec.code, "<script>"
    assert spec.file is not None
    p = user_path(spec.file, base_dir)
    try:
        return p.read_text(encoding="utf-8-sig"), str(p)
    except OSError as e:
        raise ScriptError(f"can't read {spec.file}: {e.strerror or e}") from None


def check_script(spec: ScriptStep, base_dir: Path) -> list[str]:
    """Problems found without running the code: syntax, and a top-level process().
    C# / VB.NET code is only read here (compiling needs .NET; see `d365 script compile`)."""
    try:
        code, filename = script_source(spec, base_dir)
    except ScriptError as e:
        return [str(e)]
    if spec.language != "python":
        return [] if code.strip() else ["the script is empty"]
    try:
        tree = ast.parse(code, filename)
    except SyntaxError as e:
        return [f"syntax error on line {e.lineno}: {e.msg}"]
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "process":
            want = 2
            if len(node.args.args) != want:
                first = "row" if spec.mode == "rows" else "rows"
                return [f"process should take {want} arguments ({first}, ctx)"]
            return []
    return ["the script must define a top-level function process(...)"]


def _columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [c[0] for c in con.execute(f"SELECT * FROM {q(table)} LIMIT 0").description]


def _plain(v: Any) -> Any:
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return v


class ScriptStopped(ScriptError):
    """The run was stopped while the script was running."""


@dataclass
class ScriptOutcome:
    rows: dict[str, int] = field(default_factory=dict)  # table -> rows written
    vars: dict[str, Any] = field(default_factory=dict)  # vars the script changed
    result: int | None = None  # Script Task result (0 success)
    read: int = 0


def run_script(
    con: sqlite3.Connection,
    name: str,
    spec: ScriptStep,
    *,
    vars: dict[str, Any],
    base_dir: Path,
    log: Callable[[str], None] | None = None,
    stop: Callable[[], bool] | None = None,
) -> int:
    """Create table `name` from the script's output; returns its row count."""
    return run_script_ex(con, name, spec, vars=vars, base_dir=base_dir, log=log, stop=stop).rows[
        name
    ]


def run_script_ex(
    con: sqlite3.Connection,
    name: str,
    spec: ScriptStep,
    *,
    vars: dict[str, Any],
    base_dir: Path,
    log: Callable[[str], None] | None = None,
    stop: Callable[[], bool] | None = None,
) -> ScriptOutcome:
    """Run a script step: its output tables, the vars it changed."""
    code, filename = script_source(spec, base_dir)
    inputs = [table_ref(i) for i in spec.inputs]
    try:
        main_cols = _columns(con, inputs[0]) if inputs else None
        tables = {}
        if spec.language == "python":
            for t in inputs[1:]:
                cur = con.execute(f"SELECT * FROM {q(t)}")
                cols = [c[0] for c in cur.description]
                tables[t] = {"columns": cols, "rows": [[_plain(v) for v in r] for r in cur]}
    except sqlite3.Error as e:
        raise ScriptError(f"input: {e}") from None
    out_cols = list(spec.columns) or list(main_cols or []) or ["_"]
    targets: dict[str | None, tuple[str, list[str]]] = {None: (name, out_cols)}
    from d365tool.scripts import csharp

    for o, table in spec.output_tables(name).items():
        if o is not None:
            targets[o] = (table, list(spec.extra_outputs[o]) or ["_"])
    if spec.language == "python":
        header: dict[str, Any] = {
            "mode": spec.mode,
            "code": code,
            "filename": filename,
            "columns": main_cols,
            "out_columns": out_cols,
            "vars": vars,
            "tables": tables,
            "on_error": spec.on_error,
            "path_map": csharp.resolve_path_map(spec.path_map, base_dir),
            "connections": csharp.resolve_connections(spec.connections, base_dir),
            "outputs": {o: list(cols) for o, cols in spec.extra_outputs.items()},
            "column_types": dict(spec.column_types),
        }
        cmd, env = worker_command(), None
    else:
        try:
            cmd, env = csharp.host_command(), csharp.host_env()
        except csharp.DotnetMissing as e:
            raise ScriptError(str(e)) from None
        header = csharp.component_header(
            spec,
            code,
            con=con,
            input_table=inputs[0] if inputs else None,
            input_cols=main_cols,
            out_cols=out_cols,
            vars=vars,
            base_dir=base_dir,
        )
    csharp.make_mapped_dirs(header.get("path_map") or [])
    for table, cols in targets.values():
        con.execute(f"DROP TABLE IF EXISTS {q(table)}")
        con.execute(f"CREATE TABLE {q(table)} ({', '.join(q(c) for c in cols)})")
    return stream_process(
        cmd,
        header,
        con=con,
        input_table=inputs[0] if inputs else None,
        targets=targets,
        timeout=spec.timeout,
        cwd=base_dir,
        label=f"step {name}",
        log=log,
        stop=stop,
        env=env,
    )


def stream_process(
    cmd: list[str],
    header: dict[str, Any],
    *,
    con: sqlite3.Connection | None,
    input_table: str | None,
    targets: dict[str | None, tuple[str, list[str]]],
    timeout: float,
    cwd: Path,
    label: str,
    log: Callable[[str], None] | None = None,
    stop: Callable[[], bool] | None = None,
    env: dict[str, str] | None = None,
) -> ScriptOutcome:
    """Send the header and the input rows to a script process (Python worker or .NET host),
    write the rows it returns into the target tables (output name -> (table, columns))."""
    say = log or (lambda m: None)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd) if cwd.is_dir() else None,
        env=env,
        creationflags=no_window_flags(),
    )
    assert proc.stdin and proc.stdout and proc.stderr
    timed_out = threading.Event()
    messages: queue.Queue[dict[str, Any] | None] = queue.Queue()
    stderr_lines: list[str] = []

    def read_stdout() -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                try:
                    messages.put(json.loads(raw.decode("utf-8")))
                except ValueError:
                    messages.put({"log": raw.decode("utf-8", errors="replace").rstrip()})
        finally:
            messages.put(None)

    def read_stderr() -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            line = raw.decode("utf-8", errors="replace").rstrip()
            if len(stderr_lines) < MAX_LOG_LINES:
                stderr_lines.append(line)
                say(f"{label}: {line}")

    def watchdog() -> None:
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                timed_out.set()
                proc.kill()
                return
            time.sleep(0.05)

    threads = [
        threading.Thread(target=f, daemon=True) for f in (read_stdout, read_stderr, watchdog)
    ]
    for th in threads:
        th.start()
    inserts = {
        o: (table, f"INSERT INTO {q(table)} VALUES ({', '.join('?' for _ in cols)})", len(cols))
        for o, (table, cols) in targets.items()
    }
    out = ScriptOutcome(rows={t: 0 for t, _ in targets.values()})
    state: dict[str, Any] = {"error": None, "done": False, "skipped": 0}
    batches: dict[str | None, list[list[Any]]] = {o: [] for o in targets}

    def flush() -> None:
        assert con is not None
        for o, batch in batches.items():
            if batch:
                table, sql, _ = inserts[o]
                con.executemany(sql, batch)
                out.rows[table] += len(batch)
                batch.clear()

    def handle(msg: dict[str, Any]) -> None:
        if "r" in msg:
            o = msg.get("o")
            if o not in batches:
                return
            row = msg["r"]
            width = inserts[o][2]
            if len(row) != width:
                row = (list(row) + [None] * width)[:width]
            batches[o].append(row)
            if len(batches[o]) >= BATCH:
                flush()
        elif "log" in msg:
            say(f"{label}: {msg['log']}")
        elif "skip" in msg:
            state["skipped"] += 1
            if state["skipped"] <= 20:
                say(f"{label}: row {msg['skip']['row']} skipped: {msg['skip']['message']}")
        elif "vars" in msg:
            out.vars.update(msg["vars"] or {})
        elif "result" in msg:
            out.result = msg["result"]
        elif "error" in msg:
            state["error"] = msg["error"]
        elif "done" in msg:
            state["done"] = True
            out.read = int(msg["done"] or 0)

    def stopped() -> bool:
        return bool(stop and stop())

    def drain(block: bool) -> bool:
        """Handle queued messages; False once the output has ended."""
        while True:
            try:
                msg = messages.get(timeout=0.25) if block else messages.get_nowait()
            except queue.Empty:
                if block and stopped():
                    raise ScriptStopped("stopped") from None
                if block:
                    continue
                return True
            if msg is None:
                return False
            handle(msg)

    open_ = True
    try:
        try:
            proc.stdin.write((json.dumps(header, default=str) + "\n").encode("utf-8"))
            if input_table is not None and con is not None:
                cur = con.execute(f"SELECT * FROM {q(input_table)}")
                for i, row in enumerate(cur, start=1):
                    line = json.dumps([_plain(v) for v in row], default=str)
                    proc.stdin.write((line + "\n").encode("utf-8"))
                    if i % BATCH == 0:
                        if stopped():
                            raise ScriptStopped("stopped")
                        open_ = drain(False)
                        if not open_:
                            break
            proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass
        while open_:
            open_ = drain(True)
        if con is not None:
            flush()
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for th in threads:
            th.join(timeout=5)
    if timed_out.is_set():
        raise ScriptError(f"stopped after {timeout:g} s (timeout)")
    err = state["error"]
    if err is not None:
        raise ScriptError(err.get("message") or "error", err.get("row"), err.get("traceback") or "")
    if not state["done"] or proc.returncode != 0:
        tail = "\n".join(stderr_lines[-10:])
        raise ScriptError(
            f"the script process ended unexpectedly (exit code {proc.returncode})"
            + (f"\n{tail}" if tail else "")
        )
    if state["skipped"]:
        say(f"{label}: {state['skipped']} row(s) skipped after errors")
    return out
