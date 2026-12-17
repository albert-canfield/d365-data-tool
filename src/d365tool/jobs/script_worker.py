"""The process that runs a script step's Python code (see `d365tool.jobs.script`).

Protocol, one JSON value per line, UTF-8:

- stdin: a header object (mode, code, filename, columns, out_columns, vars, tables,
  on_error, path_map, connections, outputs; `row_offset` and `resumed` when continuing an
  earlier attempt; `sandbox`, a folder that files written through ctx go to in a test run),
  then one JSON array per input row (values in `columns` order). In rows
  mode a {"sync": n} line may come between rows.
- stdout: {"r": [...]} per output row (values in `out_columns` order; {"o": name, "r": [...]}
  for another output), {"log": text}, {"skip": {...}} for a skipped row, {"vars": {...}} for
  changed vars, {"synced": n} once the output of the rows before a sync was sent,
  {"error": {"row", "message", "traceback"}} and finally {"done": rows_read}.

The script defines `process(row, ctx)` (or `process(rows, ctx)` in table mode) and may define
`setup(ctx)` (before the rows), `create_rows(ctx)` (after setup) and `finish(ctx)` (after the
last row; it may return rows too). `print()` goes to stderr, which the parent logs; stdout is
the protocol.
"""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import traceback
from collections.abc import Iterable, Iterator
from decimal import Decimal
from typing import Any

WORKER_FLAG = "--d365-script-worker"
_MISSING = object()
PARENT_POLL_S = 1.0


def _watch_parent() -> None:
    """End this process when the one that started it is gone (killed without the chance
    to end its workers), so a busy script doesn't run on as an orphan."""
    import threading
    import time

    parent = os.getppid()

    def alive() -> bool:
        if os.name == "nt":
            from d365tool.oscompat import pid_alive

            return pid_alive(parent)
        return os.getppid() == parent

    def watch() -> None:
        while True:
            time.sleep(PARENT_POLL_S)
            if not alive():
                os._exit(3)

    if parent > 1:
        threading.Thread(target=watch, daemon=True, name="d365-parent-watch").start()


class Context:
    """The `ctx` argument: job vars, the other input tables, a logger and file helpers."""

    def __init__(
        self,
        vars: dict[str, Any],
        tables: dict[str, list[dict[str, Any]]],
        emit: Any,
        path_map: list[list[str]] | None = None,
        connections: dict[str, str] | None = None,
        sandbox: str | None = None,
    ):
        self.vars = vars
        self.tables = tables
        self.connections = dict(connections or {})
        self._emit = emit
        self._path_map = sorted(path_map or [], key=lambda m: -len(m[0]))
        self.row_number = 0
        self.errors: list[str] = []
        self.pending: list[tuple[str | None, dict[str, Any]]] = []
        # A test run: files the script writes through ctx go to this folder instead.
        self._sandbox = sandbox
        self._redirected: set[str] = set()

    def _redirect(self, target: str) -> str:
        """Where a test run writes `target`: the same relative path under the sandbox (an
        absolute path outside the job's folder goes under `_abs/`)."""
        assert self._sandbox is not None
        full = os.path.abspath(target)
        here = os.path.abspath(os.getcwd())
        try:
            rel = os.path.relpath(full, here)
        except ValueError:
            rel = os.pardir
        if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
            drive, tail = os.path.splitdrive(full)
            rel = os.path.join("_abs", drive.replace(":", "").strip("\\/"), tail.lstrip("\\/"))
        out = os.path.join(self._sandbox, rel)
        if full not in self._redirected:
            self._redirected.add(full)
            self._emit({"log": f"test run: {target} is written to a temporary folder instead"})
        return out

    def log(self, *parts: Any) -> None:
        self._emit({"log": " ".join(str(p) for p in parts)})

    def error(self, *parts: Any) -> None:
        """Report an error and go on; the step fails when the script ends (SSIS FireError)."""
        text = " ".join(str(p) for p in parts)
        self.errors.append(text)
        self._emit({"log": "error: " + text})

    def emit(self, row: dict[str, Any], output: str | None = None) -> None:
        """Send a row to the output now (or to another output by name)."""
        self.pending.append((output, row))

    def add_row(self, output: str | None = None) -> dict[str, Any]:
        """A new, empty output row (SSIS Output0Buffer.AddRow()); fill it in place."""
        row: dict[str, Any] = {}
        self.pending.append((output, row))
        return row

    def path(self, p: str | os.PathLike[str]) -> str:
        """A path as the script wrote it, with mapped Windows folders (path_map) replaced;
        relative paths are relative to the job's folder."""
        s = os.fspath(p)
        probe = s.replace("/", "\\")
        for src, dst in self._path_map:
            src_n = src.replace("/", "\\").rstrip("\\") + "\\"
            if probe.lower().startswith(src_n.lower()) or probe.lower() + "\\" == src_n.lower():
                rest = probe[len(src_n) :].replace("\\", os.sep)
                return os.path.join(dst, rest) if rest else dst
        if os.sep == "/" and "\\" in s and not s.startswith("\\\\"):
            if len(s) > 2 and s[1] == ":":
                raise FileNotFoundError(f"'{s}' is a Windows path; add a path_map entry for it")
            s = s.replace("\\", "/")
        return s

    def open_file(self, p: str, mode: str = "w", encoding: str = "utf-8") -> Any:
        """Open a file for the script (folders are created for writing)."""
        target = self.path(p)
        if self._sandbox is not None:
            if any(m in mode for m in "wax+"):
                copy = self._redirect(target)
                if "a" in mode or "+" in mode:
                    self._seed(target, copy)
                target = copy
            elif os.path.abspath(target) in self._redirected:
                target = self._redirect(target)
        if any(m in mode for m in "wax"):
            folder = os.path.dirname(target)
            if folder:
                os.makedirs(folder, exist_ok=True)
        if "b" in mode:
            return open(target, mode)  # noqa: SIM115
        return open(target, mode, encoding=encoding)  # noqa: SIM115

    def write_file(self, p: str, text: str, append: bool = False, encoding: str = "utf-8") -> None:
        """Write (or append) text to a file in the job's folder (or a mapped folder)."""
        with self.open_file(p, "a" if append else "w", encoding=encoding) as f:
            f.write(text)

    def read_file(self, p: str, encoding: str = "utf-8-sig") -> str:
        with self.open_file(p, "r", encoding=encoding) as f:
            return f.read()

    @staticmethod
    def _seed(original: str, copy: str) -> None:
        """Start a test run's copy of a file it appends to or updates from the original."""
        import shutil

        folder = os.path.dirname(copy)
        if folder:
            os.makedirs(folder, exist_ok=True)
        if not os.path.exists(copy) and os.path.isfile(original):
            shutil.copyfile(original, copy)


def _value(v: Any) -> Any:
    if v is None or isinstance(v, bool | int | float | str):
        return v
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() and abs(v) < 2**53 else float(v)
    if isinstance(v, bytes | bytearray):
        return base64.b64encode(bytes(v)).decode("ascii")
    if isinstance(v, dict | list | tuple):
        return json.dumps(v, default=str, ensure_ascii=False)
    return str(v)


def _to_bool(v: Any) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "-1")
    return bool(v)


_CONVERT = {
    **dict.fromkeys(("int", "int32", "integer", "long", "int64", "short", "byte"), int),
    **dict.fromkeys(("double", "float", "real", "single"), float),
    **dict.fromkeys(("decimal", "numeric", "money"), lambda v: Decimal(str(v))),
    **dict.fromkeys(("bool", "boolean"), _to_bool),
    "string": str,
}


def _typed(columns: list[str], types: dict[str, str]) -> list[Any]:
    """Per input column, a converter for its declared type (column_types) or None."""
    low = {k.lower(): str(v).lower() for k, v in types.items()}
    return [_CONVERT.get(low.get(c.lower(), "")) for c in columns]


def _row(columns: list[str], conv: list[Any], values: list[Any]) -> dict[str, Any]:
    row = dict(zip(columns, values, strict=False))
    for c, f in zip(columns, conv, strict=False):
        v = row.get(c)
        if (
            f is not None
            and v is not None
            and not (isinstance(v, str) and v == "" and f is not str)
        ):
            row[c] = f(v)
        elif f is not None and v == "":
            row[c] = None
    return row


def _rows(result: Any) -> Iterator[dict[str, Any]]:
    if result is None:
        return
    if isinstance(result, dict):
        yield result
        return
    if isinstance(result, Iterable) and not isinstance(result, str | bytes):
        for r in result:
            if not isinstance(r, dict):
                raise TypeError(f"process returned a {type(r).__name__} in a list; expected dicts")
            yield r
        return
    raise TypeError(
        f"process returned a {type(result).__name__}; expected a dict, a list of dicts or None"
    )


def _tb() -> str:
    lines = traceback.format_exc().splitlines()
    # Drop the worker's own frames; keep the script's.
    keep = [ln for ln in lines if "script_worker.py" not in ln]
    return "\n".join(keep[-30:])


def main() -> int:
    proto = io.TextIOWrapper(
        os.fdopen(os.dup(1), "wb"), encoding="utf-8", newline="\n", line_buffering=False
    )
    sys.stdout = sys.stderr
    # Output written straight to the stdout file descriptor (C code, programs the script
    # starts) goes to stderr too, so it can't break the protocol.
    try:
        os.dup2(2, 1)
    except OSError:
        pass
    _watch_parent()
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass
    stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", newline="\n")

    def emit(obj: dict[str, Any]) -> None:
        proto.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def fail(row: int | None, message: str, tb: str = "") -> int:
        emit({"error": {"row": row, "message": message, "traceback": tb}})
        proto.flush()
        return 1

    header = json.loads(stdin.readline() or "{}")
    columns: list[str] = header.get("columns") or []
    out_cols: list[str] = header.get("out_columns") or columns
    skip = header.get("on_error") == "skip"
    tables = {
        name: [dict(zip(t["columns"], r, strict=False)) for r in t["rows"]]
        for name, t in (header.get("tables") or {}).items()
    }
    vars0 = dict(header.get("vars") or {})
    ctx = Context(
        dict(vars0),
        tables,
        emit,
        header.get("path_map"),
        header.get("connections"),
        sandbox=header.get("sandbox") or None,
    )
    extra = {o: list(cols) for o, cols in (header.get("outputs") or {}).items()}
    conv = _typed(columns, header.get("column_types") or {})
    ns: dict[str, Any] = {"__name__": "d365_script", "__file__": header.get("filename")}
    try:
        code = compile(header.get("code") or "", header.get("filename") or "<script>", "exec")
        exec(code, ns)  # noqa: S102 - scripts are trusted local code, documented as such
    except Exception as e:
        return fail(None, f"the script does not load: {type(e).__name__}: {e}", _tb())
    process = ns.get("process")
    if not callable(process):
        return fail(None, "the script must define a function process(...)")

    def send(row: dict[str, Any], output: str | None) -> None:
        if output is None:
            emit({"r": [_value(row.get(c)) for c in out_cols]})
        elif output in extra:
            emit({"o": output, "r": [_value(row.get(c)) for c in extra[output]]})

    def out(result: Any) -> None:
        if ctx.pending:
            pending, ctx.pending = ctx.pending, []
            for o, r in pending:
                send(r, o)
        for r in _rows(result):
            send(r, None)

    def hook(name: str) -> int | None:
        fn = ns.get(name)
        if not callable(fn):
            return None
        try:
            out(fn(ctx))
        except Exception as e:
            return fail(None, f"in {name}: {type(e).__name__}: {e}", _tb())
        return None

    for name in ("setup",) if header.get("resumed") else ("setup", "create_rows"):
        if hook(name) is not None:
            return 1
    n = int(header.get("row_offset") or 0)
    if header.get("mode") == "table":
        rows = [_row(columns, conv, json.loads(line)) for line in stdin if line.strip()]
        n = len(rows)
        try:
            out(process(rows, ctx))
        except Exception as e:
            return fail(None, f"{type(e).__name__}: {e}", _tb())
    else:
        for line in stdin:
            if not line.strip():
                continue
            values = json.loads(line)
            if isinstance(values, dict) and "sync" in values:
                emit({"synced": values["sync"]})
                proto.flush()
                continue
            n += 1
            ctx.row_number = n
            row = _row(columns, conv, values)
            try:
                out(process(row, ctx))
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                if skip:
                    emit({"skip": {"row": n, "message": msg}})
                    continue
                return fail(n, msg, _tb())
    if hook("finish") is not None:
        return 1
    if ctx.errors:
        return fail(None, f"the script reported {len(ctx.errors)} error(s): {ctx.errors[0]}")
    changed = {k: _value(v) for k, v in ctx.vars.items() if vars0.get(k, _MISSING) != v}
    if changed:
        emit({"vars": changed})
    emit({"done": n})
    proto.flush()
    return 0


def run_if_worker(argv: list[str] | None = None) -> None:
    """For a frozen app's entry point: become the script worker when asked to, and exit."""
    args = sys.argv if argv is None else argv
    if WORKER_FLAG in args[1:2]:
        sys.exit(main())


if __name__ == "__main__":
    sys.exit(main())
