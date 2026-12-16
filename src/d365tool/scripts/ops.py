"""Script step operations shared by the CLI and the designer: convert a C# or VB.NET step to
Python (keeping the original as `original:`), switch back, and compare the two versions on
the same rows."""

from __future__ import annotations

import math
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from d365tool.jobs.io import JobDocument, merge_into, to_plain
from d365tool.jobs.script import ScriptError, run_script_ex, script_source
from d365tool.jobs.transforms import ScriptOriginal, ScriptStep
from d365tool.translate.csharp_to_python import TODO_MARK, Translation, translate
from d365tool.translate.vb_to_python import TODO_MARK as VB_TODO_MARK

REVIEW_TODO = f"review the {TODO_MARK} lines of the converted Python"
REVIEW_TODO_VB = f"review the {VB_TODO_MARK} lines of the converted Python"
REVIEW_TODOS = {REVIEW_TODO, REVIEW_TODO_VB}
LABELS = {"csharp": "C#", "vb": "VB.NET"}


def label(language: str | None) -> str:
    """How a script language is named in messages (C#, VB.NET)."""
    return LABELS.get(language or "csharp", "C#")


class ScriptOpError(ValueError):
    pass


def _step_node(doc: JobDocument, name: str) -> Any:
    for s in doc.doc.get("steps") or []:
        if isinstance(s, dict) and str(s.get("name", "")).lower() == name.lower():
            if not isinstance(s.get("script"), dict):
                raise ScriptOpError(f"step {name} is not a script step")
            return s
    raise ScriptOpError(f"no step named {name}")


def translate_spec(
    spec: ScriptStep, base_dir: Path, columns: list[str] | None = None
) -> Translation:
    code, _ = script_source(spec, base_dir)
    return translate(
        code,
        language=spec.language,
        output=spec.output,
        columns=columns,
        column_types=spec.column_types,
    )


def convert_step(
    doc: JobDocument, name: str, base_dir: Path, columns: list[str] | None = None
) -> Translation:
    """Replace a C# or VB.NET step's code with Python; the original stays as `original:`
    (not saved here)."""
    node = _step_node(doc, name)
    spec = ScriptStep.model_validate(to_plain(node["script"]))
    if spec.language == "python":
        raise ScriptOpError(f"step {name} is already Python")
    tr = translate_spec(spec, base_dir, columns)
    if not tr.python:
        raise ScriptOpError("; ".join(tr.warnings) or "nothing converted")
    original: dict[str, Any] = {"language": spec.language}
    if spec.file:
        original["file"] = spec.file
    else:
        original["code"] = spec.code
    merge_into(
        node["script"],
        {"language": "python", "mode": "rows", "code": tr.python, "original": original},
        remove=["file"],
    )
    todo = [t for t in (to_plain(node.get("todo")) or []) if t not in REVIEW_TODOS]
    if tr.needs_review:
        todo.append(REVIEW_TODO_VB if spec.language == "vb" else REVIEW_TODO)
    if todo:
        merge_into(node, {"todo": todo})
    elif "todo" in node:
        del node["todo"]
    return tr


def revert_step(doc: JobDocument, name: str) -> None:
    """Back to the original C# / VB.NET code kept in `original:`."""
    node = _step_node(doc, name)
    spec = ScriptStep.model_validate(to_plain(node["script"]))
    if spec.original is None:
        raise ScriptOpError(f"step {name} has no original code to go back to")
    o = spec.original
    new: dict[str, Any] = {"language": o.language}
    remove = ["original", "code", "file", "mode"]
    if o.file:
        new["file"] = o.file
    else:
        new["code"] = o.code
    remove = [k for k in remove if k not in new]
    merge_into(node["script"], new, remove=remove)
    todo = [t for t in (to_plain(node.get("todo")) or []) if t not in REVIEW_TODOS]
    if todo:
        merge_into(node, {"todo": todo})
    elif "todo" in node:
        del node["todo"]


def todo_lines(code: str) -> int:
    """TODO(C#) / TODO(VB) lines left in converted Python."""
    marks = (f"# {TODO_MARK}", f"# {VB_TODO_MARK}")
    return sum(1 for ln in code.splitlines() if ln.strip().startswith(marks))


# Compare


@dataclass
class CellDiff:
    row: int
    column: str
    csharp: Any
    python: Any


@dataclass
class FileDiff:
    name: str
    status: str  # identical | different | only C# (or VB.NET) | only Python
    detail: str = ""


@dataclass
class CompareReport:
    rows_in: int = 0
    rows: dict[str, int] = field(default_factory=dict)  # side -> output rows
    identical_rows: int = 0
    different_rows: int = 0
    missing_rows: int = 0
    diffs: list[CellDiff] = field(default_factory=list)
    columns: dict[str, list[str]] = field(default_factory=dict)
    files: list[FileDiff] = field(default_factory=list)
    vars: dict[str, tuple[Any, Any]] = field(default_factory=dict)  # differing vars
    errors: dict[str, str] = field(default_factory=dict)
    todos: int = 0
    label: str = "C#"  # the original's language; also its key in rows / columns / errors

    @property
    def mark(self) -> str:
        return VB_TODO_MARK if self.label == "VB.NET" else TODO_MARK

    @property
    def identical(self) -> bool:
        return (
            not self.errors
            and not self.different_rows
            and not self.missing_rows
            and not self.vars
            and self.columns.get(self.label) == self.columns.get("Python")
            and all(f.status == "identical" for f in self.files)
        )

    def summary(self) -> str:
        o = self.label
        lines = [
            f"{self.rows_in} input row(s); output rows: {o} {self.rows.get(o, 0)}, "
            f"Python {self.rows.get('Python', 0)}",
            f"rows: {self.identical_rows} identical, {self.different_rows} different, "
            f"{self.missing_rows} missing on one side",
        ]
        for side, err in self.errors.items():
            lines.append(f"{side} failed: {err}")
        if self.columns.get(o) != self.columns.get("Python"):
            lines.append(
                f"columns differ: {o} {self.columns.get(o)} / Python {self.columns.get('Python')}"
            )
        for d in self.diffs[:20]:
            lines.append(f"  row {d.row}, {d.column}: {o} {d.csharp!r} / Python {d.python!r}")
        for f in self.files:
            lines.append(f"file {f.name}: {f.status}" + (f" ({f.detail})" if f.detail else ""))
        for k, (a, b) in self.vars.items():
            lines.append(f"var {k}: {o} {a!r} / Python {b!r}")
        if self.todos:
            lines.append(f"the Python has {self.todos} {self.mark} line(s) to review")
        lines.append("IDENTICAL" if self.identical else "DIFFERENT")
        return "\n".join(lines)


def versions(
    spec: ScriptStep, base_dir: Path, columns: list[str] | None
) -> tuple[ScriptStep, ScriptStep, int]:
    """(C# / VB.NET version, Python version, TODO count) of a script step, with inline
    code."""
    code, _ = script_source(spec, base_dir)
    if spec.language == "python":
        if spec.original is None or spec.original.language == "python":
            raise ScriptOpError("this Python step has no C# or VB.NET original to compare with")
        o = spec.original
        cs_code, _ = script_source(o, base_dir)
        cs = spec.model_copy(update={"language": o.language, "code": cs_code, "file": None})
        py = spec.model_copy(update={"code": code, "file": None})
        return cs, py, todo_lines(code)
    tr = translate(
        code,
        language=spec.language,
        output=spec.output,
        columns=columns,
        column_types=spec.column_types,
    )
    if not tr.python:
        raise ScriptOpError("; ".join(tr.warnings) or "no Python version")
    cs = spec.model_copy(update={"code": code, "file": None, "original": None})
    py = spec.model_copy(
        update={
            "language": "python",
            "mode": "rows",
            "code": tr.python,
            "file": None,
            "original": ScriptOriginal(language=spec.language, code=code),
        }
    )
    return cs, py, tr.needs_review


def _same(a: Any, b: Any) -> bool:
    if a == b:
        return True
    if isinstance(a, bool | int | float) and isinstance(b, bool | int | float):
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9)
    if isinstance(a, str) and isinstance(b, str):
        da, db = _date(a), _date(b)
        return da is not None and da == db
    if (
        isinstance(a, int | float)
        and isinstance(b, str)
        or isinstance(a, str)
        and isinstance(b, int | float)
    ):
        try:
            return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9)
        except ValueError:
            return False
    return False


def _date(s: str) -> datetime | None:
    if not re.match(r"\d{4}-\d\d-\d\d[T ]", s):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _outside(path_map: dict[str, str], base_dir: Path, work: Path) -> dict[str, str]:
    """Mapped folders redirected into the comparison's own folder."""
    out = {}
    for i, (src, dst) in enumerate(path_map.items()):
        p = Path(dst)
        out[src] = str(work / f"mapped_{i}") if p.is_absolute() else dst
    return out


def compare_step(
    con: sqlite3.Connection,
    input_table: str | None,
    name: str,
    spec: ScriptStep,
    *,
    vars: dict[str, Any],
    base_dir: Path,
    columns: list[str] | None = None,
    sample: int | None = None,
    log: Any = None,
) -> CompareReport:
    """Run the C# / VB.NET and the Python version of a script step on the same input rows
    (in separate folders) and compare output rows, files written and vars."""
    cs, py, todos = versions(spec, base_dir, columns)
    o = label(cs.language)
    rep = CompareReport(todos=todos, label=o)
    root = Path(tempfile.mkdtemp(prefix="d365-compare-"))
    results: dict[str, list[tuple[Any, ...]]] = {}
    out_vars: dict[str, dict[str, Any]] = {}
    try:
        rows: list[tuple[Any, ...]] = []
        cols: list[str] = []
        if input_table is not None:
            cur = con.execute(
                f'SELECT * FROM "{input_table}"' + (f" LIMIT {int(sample)}" if sample else "")
            )
            cols = [c[0] for c in cur.description]
            rows = cur.fetchall()
        rep.rows_in = len(rows)
        for side, sp in ((o, cs), ("Python", py)):
            work = root / ("original" if side == o else "python")
            work.mkdir()
            from d365tool.scripts.csharp import resolve_connections

            sp2 = sp.model_copy(
                update={
                    "path_map": _outside(sp.path_map, base_dir, work),
                    "connections": resolve_connections(sp.connections, base_dir),
                    "inputs": ["input"] if input_table is not None else [],
                }
            )
            db = sqlite3.connect(":memory:")
            try:
                if input_table is not None:
                    db.execute(f"CREATE TABLE input ({', '.join(_q(c) for c in cols or ['_'])})")
                    if rows:
                        db.executemany(
                            f"INSERT INTO input VALUES ({', '.join('?' for _ in cols)})", rows
                        )
                res = run_script_ex(db, name, sp2, vars=dict(vars), base_dir=work, log=log)
                cur = db.execute(f"SELECT * FROM {_q(name)}")
                rep.columns[side] = [c[0] for c in cur.description]
                results[side] = cur.fetchall()
                rep.rows[side] = len(results[side])
                out_vars[side] = res.vars
            except ScriptError as e:
                rep.errors[side] = str(e)
                results[side] = []
            finally:
                db.close()
        a, b = results.get(o, []), results.get("Python", [])
        names = rep.columns.get(o) or rep.columns.get("Python") or []
        for i in range(max(len(a), len(b))):
            if i >= len(a) or i >= len(b):
                rep.missing_rows += 1
                continue
            row_diffs = [
                CellDiff(i + 1, names[j] if j < len(names) else str(j), x, y)
                for j, (x, y) in enumerate(zip(a[i], b[i], strict=False))
                if not _same(x, y)
            ]
            if row_diffs:
                rep.different_rows += 1
                rep.diffs += row_diffs[: max(0, 50 - len(rep.diffs))]
            else:
                rep.identical_rows += 1
        va, vb = out_vars.get(o, {}), out_vars.get("Python", {})
        for k in sorted(set(va) | set(vb)):
            if not _same(va.get(k), vb.get(k)):
                rep.vars[k] = (va.get(k), vb.get(k))
        rep.files = _compare_files(root / "original", root / "python", o)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return rep


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _compare_files(a: Path, b: Path, o: str = "C#") -> list[FileDiff]:
    fa = {p.relative_to(a).as_posix(): p for p in a.rglob("*") if p.is_file()}
    fb = {p.relative_to(b).as_posix(): p for p in b.rglob("*") if p.is_file()}
    out = []
    for name in sorted(set(fa) | set(fb)):
        if name not in fb:
            out.append(FileDiff(name, f"only {o}"))
            continue
        if name not in fa:
            out.append(FileDiff(name, "only Python"))
            continue
        x, y = fa[name].read_bytes(), fb[name].read_bytes()
        if x == y:
            out.append(FileDiff(name, "identical", f"{len(x)} bytes"))
            continue
        detail = ""
        if x.startswith(b"\xef\xbb\xbf") != y.startswith(b"\xef\xbb\xbf"):
            detail = "one has a UTF-8 BOM"
        else:
            lx = x.decode("utf-8", "replace").splitlines()
            ly = y.decode("utf-8", "replace").splitlines()
            for i, (p, q) in enumerate(zip(lx, ly, strict=False)):
                if p != q:
                    detail = f"line {i + 1}: {o} {p[:80]!r} / Python {q[:80]!r}"
                    break
            else:
                detail = f"{len(lx)} vs {len(ly)} lines"
        out.append(FileDiff(name, "different", detail))
    return out
