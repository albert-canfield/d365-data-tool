"""Checking script code without running it.

Python: the syntax (with the line and column of an error), a top-level `process` with the
signature the step's mode calls (`process(row, ctx)` for rows, `process(rows, ctx)` for a
table), the optional hooks `setup(ctx)`, `create_rows(ctx)` and `finish(ctx)`, and, when
the rows the code returns are plain dict literals, whether their keys match the declared
`columns` (warnings only). C# / VB.NET: compiled with the .NET host when it is available.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from d365tool.scripts.csharp import CompileResult, Diagnostic

HOOKS = ("setup", "create_rows", "finish")
LABELS = {"python": "Python", "csharp": "C#", "vb": "VB.NET"}


@dataclass
class CheckResult:
    language: str
    diagnostics: list[Diagnostic] = field(default_factory=list)
    compiled: bool = True  # False: C# / VB.NET could not be compiled here
    note: str | None = None  # why it could not be compiled
    syntax: bool = False  # a syntax error (nothing else was checked)

    @property
    def errors(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == "error"]

    @property
    def warnings(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity != "error"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_compile(self) -> CompileResult:
        return CompileResult(self.ok, list(self.diagnostics))

    def lines(self) -> list[str]:
        out = [f"{d.severity}: line {d.line}:{d.column}: {d.message}" for d in self.diagnostics]
        if self.note:
            out.append(self.note)
        return out


def _diag(
    severity: str, message: str, line: int = 1, col: int = 1, code: str = "script"
) -> Diagnostic:
    return Diagnostic(None, line, col, line, col, code, severity, message)


def _positional(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, int, bool]:
    """(required positional parameters, all positional parameters, takes *args)."""
    a = fn.args
    pos = len(a.posonlyargs) + len(a.args)
    required = pos - len(a.defaults)
    return required, pos, a.vararg is not None


def _accepts(fn: ast.FunctionDef | ast.AsyncFunctionDef, n: int) -> bool:
    required, pos, star = _positional(fn)
    required_kw = [
        k for k, d in zip(fn.args.kwonlyargs, fn.args.kw_defaults, strict=False) if d is None
    ]
    return required <= n and (pos >= n or star) and not required_kw


def _dict_keys(node: ast.AST) -> set[str] | None:
    """Keys of a dict literal / dict(...) call with string keys; None when not that."""
    if isinstance(node, ast.Dict):
        keys: set[str] = set()
        for k in node.keys:
            if k is None:  # {**other}
                return None
            if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
                return None
            keys.add(k.value)
        return keys
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "dict"
        and not node.args
        and all(kw.arg for kw in node.keywords)
    ):
        return {str(kw.arg) for kw in node.keywords}
    return None


def _row_keys(value: ast.AST | None) -> tuple[list[set[str]], bool]:
    """(key sets of the rows a returned value holds, every row was a literal)."""
    if value is None or (isinstance(value, ast.Constant) and value.value is None):
        return [], True
    keys = _dict_keys(value)
    if keys is not None:
        return [keys], True
    if isinstance(value, ast.List | ast.Tuple):
        out: list[set[str]] = []
        for elt in value.elts:
            k = _dict_keys(elt)
            if k is None:
                return out, False
            out.append(k)
        return out, True
    if isinstance(value, ast.ListComp | ast.GeneratorExp):
        k = _dict_keys(value.elt)
        return ([k], True) if k is not None else ([], False)
    return [], False


class _Returns(ast.NodeVisitor):
    """Rows a function returns, yields or emits, without descending into nested functions."""

    def __init__(self) -> None:
        self.rows: list[tuple[set[str], int]] = []
        self.complete = True
        self.any = False

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        pass

    visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815
    visit_Lambda = visit_FunctionDef  # type: ignore[assignment]  # noqa: N815

    def _value(self, value: ast.AST | None, line: int) -> None:
        self.any = True
        keys, complete = _row_keys(value)
        self.rows += [(k, line) for k in keys]
        self.complete = self.complete and complete

    def visit_Return(self, node: ast.Return) -> None:
        self._value(node.value, node.lineno)

    def visit_Yield(self, node: ast.Yield) -> None:
        self._value(node.value, node.lineno)

    def visit_YieldFrom(self, node: ast.YieldFrom) -> None:
        self.any = True
        self.complete = False

    def visit_Call(self, node: ast.Call) -> None:
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in ("emit", "add_row"):
            output = node.args[1] if len(node.args) > 1 else None
            for kw in node.keywords:
                if kw.arg == "output":
                    output = kw.value
            if output is None or (isinstance(output, ast.Constant) and output.value is None):
                if f.attr == "emit" and node.args:
                    self._value(node.args[0], node.lineno)
                else:
                    self.any = True
                    self.complete = False
        self.generic_visit(node)


def check_python(
    code: str, mode: str = "rows", columns: list[str] | None = None, filename: str = "<script>"
) -> CheckResult:
    res = CheckResult("python")
    try:
        tree = ast.parse(code, filename)
    except SyntaxError as e:
        res.syntax = True
        res.diagnostics.append(_diag("error", e.msg, e.lineno or 1, e.offset or 1, "SyntaxError"))
        return res
    funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            funcs[node.name] = node
    first = "rows" if mode == "table" else "row"
    proc = funcs.get("process")
    if proc is None:
        res.diagnostics.append(
            _diag(
                "error",
                f"the script must define a top-level function process({first}, ctx)",
                code="process",
            )
        )
    else:
        if isinstance(proc, ast.AsyncFunctionDef):
            res.diagnostics.append(
                _diag(
                    "error",
                    "process can't be async (async def)",
                    proc.lineno,
                    proc.col_offset + 1,
                    "process",
                )
            )
        if not _accepts(proc, 2):
            res.diagnostics.append(
                _diag(
                    "error",
                    f"process should take 2 arguments: process({first}, ctx) in {mode} mode",
                    proc.lineno,
                    proc.col_offset + 1,
                    "process",
                )
            )
        else:
            names = [a.arg for a in proc.args.posonlyargs + proc.args.args]
            if names and mode == "rows" and names[0] == "rows":
                res.diagnostics.append(
                    _diag(
                        "warning",
                        "process(rows, ...) looks like table mode, but the step runs in rows "
                        "mode: process gets one row at a time",
                        proc.lineno,
                        proc.col_offset + 1,
                        "mode",
                    )
                )
            elif names and mode == "table" and names[0] == "row":
                res.diagnostics.append(
                    _diag(
                        "warning",
                        "process(row, ...) looks like rows mode, but the step runs in table "
                        "mode: process gets the list of all rows",
                        proc.lineno,
                        proc.col_offset + 1,
                        "mode",
                    )
                )
    for hook in HOOKS:
        fn = funcs.get(hook)
        if fn is None:
            continue
        if isinstance(fn, ast.AsyncFunctionDef):
            res.diagnostics.append(
                _diag(
                    "error",
                    f"{hook} can't be async (async def)",
                    fn.lineno,
                    fn.col_offset + 1,
                    hook,
                )
            )
        elif not _accepts(fn, 1):
            res.diagnostics.append(
                _diag(
                    "error",
                    f"{hook} should take 1 argument: {hook}(ctx)",
                    fn.lineno,
                    fn.col_offset + 1,
                    hook,
                )
            )
    if columns:
        res.diagnostics += _column_checks(funcs, list(columns))
    return res


def _column_checks(
    funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef], columns: list[str]
) -> list[Diagnostic]:
    declared = {c.lower() for c in columns}
    out: list[Diagnostic] = []
    seen: set[str] = set()
    complete = True
    produced = False
    for name in ("process", *HOOKS):
        fn = funcs.get(name)
        if fn is None:
            continue
        v = _Returns()
        for stmt in fn.body:
            v.visit(stmt)
        if name == "setup" and not v.rows:
            continue
        complete = complete and v.complete
        produced = produced or v.any
        for keys, line in v.rows:
            seen |= {k.lower() for k in keys}
            extra = sorted(k for k in keys if k.lower() not in declared)
            if extra:
                out.append(
                    _diag(
                        "warning",
                        f"{', '.join(extra)} {'is' if len(extra) == 1 else 'are'} not in the "
                        "step's columns, so the value is dropped",
                        line,
                        1,
                        "columns",
                    )
                )
    if complete and produced and seen:
        missing = [c for c in columns if c.lower() not in seen]
        if missing:
            fn = funcs.get("process")
            out.append(
                _diag(
                    "warning",
                    f"column{'s' if len(missing) > 1 else ''} {', '.join(missing)} "
                    f"{'are' if len(missing) > 1 else 'is'} declared but no returned row sets "
                    f"{'them' if len(missing) > 1 else 'it'} (always empty)",
                    fn.lineno if fn else 1,
                    1,
                    "columns",
                )
            )
    return out


def check_code(
    code: str,
    language: str = "python",
    *,
    mode: str = "rows",
    columns: list[str] | None = None,
    spec: Any = None,
    base_dir: Path | None = None,
    compile_dotnet: bool = True,
    compiler: Callable[[str], CompileResult] | None = None,
) -> CheckResult:
    """Check script code. C# / VB.NET compile with the .NET host when it is available:
    with `compiler(code)` (a job step with its real columns), else as a Script Component
    with `spec`'s settings. Without .NET the result says it was not compiled, and why."""
    if not code.strip():
        res = CheckResult(language)
        res.diagnostics.append(_diag("error", "the script is empty", code="empty"))
        return res
    if language == "python":
        return check_python(code, mode, columns)
    res = CheckResult(language, compiled=False)
    if not compile_dotnet:
        res.note = f"{LABELS.get(language, language)} is compiled with .NET; not checked here."
        return res
    from d365tool.scripts import csharp

    try:
        cr = compiler(code) if compiler is not None else _compile_alone(code, spec, base_dir)
    except csharp.DotnetMissing as e:
        res.note = f"Can't be compiled here: {e}"
        return res
    except (OSError, ValueError) as e:
        res.note = f"Can't be compiled here: {e}"
        return res
    res.compiled = True
    res.diagnostics = list(cr.diagnostics)
    if not cr.ok and not cr.errors:
        res.diagnostics.append(_diag("error", "the code does not compile", code="compile"))
    return res


def _compile_alone(code: str, spec: Any, base_dir: Path | None) -> CompileResult:
    """C# / VB.NET compiled as a Script Component on its own (no job around it)."""
    from d365tool.jobs.transforms import ScriptStep
    from d365tool.scripts import csharp

    if spec is None:
        spec = ScriptStep(language="csharp", code=code, output="none")
    header = csharp.component_header(
        spec.model_copy(update={"code": code, "file": None}),
        code,
        con=None,
        input_table=None,
        input_cols=list(spec.column_types) or None,
        out_cols=list(spec.columns),
        vars={},
        base_dir=base_dir or Path.cwd(),
    )
    return csharp.compile_request(header)
