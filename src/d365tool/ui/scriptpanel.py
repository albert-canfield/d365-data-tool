"""Designer actions for script steps and script tasks: compile (C# / VB.NET with the .NET
host, Python syntax), convert C# / VB.NET to Python and back, and compare the two versions."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import Response

from d365tool.jobs.io import to_plain
from d365tool.jobs.script import ScriptError, script_source
from d365tool.jobs.transforms import ScriptStep, table_ref
from d365tool.scripts import csharp
from d365tool.scripts.ops import ScriptOpError, compare_step, convert_step, label, revert_step


def posted_spec(form: Any, raw: dict[str, Any]) -> dict[str, Any]:
    """The step's script settings with the code and language from the form."""
    spec = dict(raw or {})
    code = form.get("f.script.code")
    lang = form.get("f.script.language")
    if lang:
        spec["language"] = str(lang)
    if code is not None and str(code).strip():
        spec["code"] = str(code).replace("\r\n", "\n")
        spec.pop("file", None)
    return spec


def python_diags(code: str, name: str) -> csharp.CompileResult:
    try:
        ast.parse(code, name)
    except SyntaxError as e:
        d = csharp.Diagnostic(
            name, e.lineno or 1, e.offset or 1, e.lineno or 1, e.offset or 1, "SyntaxError",
            "error", e.msg,
        )  # fmt: skip
        return csharp.CompileResult(False, [d])
    return csharp.CompileResult(True, [])


def result_view(d: Any, request: Request, res: csharp.CompileResult, what: str) -> Response:
    diags = [x.__dict__ for x in res.diagnostics]
    return d.render(
        request,
        "_script_result.html",
        ok=res.ok,
        what=what,
        diags=res.diagnostics,
        diags_json=json.dumps(diags),
    )


async def compile_step(d: Any, request: Request) -> Response:
    form = await d.form(request)
    op = d.open(d.ref(request))
    node = request.query_params.get("node", "")
    kind, key, raw = d.node_parts(op, node)
    if kind != "step" or not isinstance(raw.get("script"), dict):
        return d.render(request, "_error.html", message="Not a script step.")
    base = op.path.parent
    try:
        spec = ScriptStep.model_validate(posted_spec(form, raw["script"]))
        code, _ = script_source(spec, base)
    except (ValidationError, ScriptError) as e:
        return d.render(request, "_error.html", message=str(e))
    if spec.language == "python":
        return result_view(d, request, python_diags(code, "script.py"), "Python syntax")
    try:
        job = op.job
        if job is None:
            raise ScriptOpError("fix the job's errors first")
        step = job.steps[key].model_copy(update={"script": spec})
        res = await asyncio.to_thread(csharp.compile_job_step, job, step, base, code)
    except (csharp.DotnetMissing, ScriptOpError, OSError) as e:
        return d.render(request, "_error.html", message=str(e))
    return result_view(d, request, res, "C#" if spec.language == "csharp" else "VB.NET")


def _step_name(op: Any, key: Any) -> str:
    return str((op.data.get("steps") or [])[key].get("name"))


async def convert(d: Any, request: Request) -> Response:
    await d.form(request)
    op = d.open(d.ref(request))
    node = request.query_params.get("node", "")
    kind, key, raw = d.node_parts(op, node)
    if kind != "step" or op.job is None:
        return d.render(request, "_error.html", message="Not a valid script step.")
    name = _step_name(op, key)
    base = op.path.parent
    lang = label(getattr(op.job.steps[key].script, "language", None))
    try:
        cols, _ = await asyncio.to_thread(csharp.step_columns, op.job, op.job.steps[key], base)
        tr = convert_step(op.doc, name, base, cols)
        op.doc.save()
    except (ScriptOpError, ScriptError, ValueError, OSError) as e:
        return await d.panel(request, op, node, errors=[str(e)], oob=False)
    msg = (
        f"Converted to Python: {tr.percent}% of {tr.statements} statements"
        + (f", {tr.needs_review} line(s) marked {tr.mark} to review" if tr.needs_review else "")
        + f". The {lang} is kept as original (Back to {lang} restores it)."
    )
    if tr.hints:
        msg += " Simpler without code: " + "; ".join(tr.hints) + "."
    return await d.panel(request, d.open(op.ref), node, message=msg)


async def revert(d: Any, request: Request) -> Response:
    await d.form(request)
    op = d.open(d.ref(request))
    node = request.query_params.get("node", "")
    kind, key, _ = d.node_parts(op, node)
    if kind != "step":
        return d.render(request, "_error.html", message="Not a script step.")
    try:
        revert_step(op.doc, _step_name(op, key))
        op.doc.save()
    except (ScriptOpError, ValueError) as e:
        return await d.panel(request, op, node, errors=[str(e)], oob=False)
    return await d.panel(request, d.open(op.ref), node, message="Back to the original code.")


async def compare(d: Any, request: Request) -> Response:
    from d365tool.ui.preview import PreviewError, Sampler, node_for_table

    await d.form(request)
    op = d.open(d.ref(request))
    node = request.query_params.get("node", "")
    kind, key, _ = d.node_parts(op, node)
    if kind != "step" or op.job is None:
        return d.render(request, "_error.html", message="Not a valid script step.")
    step = op.job.steps[key]
    spec = step.script
    base: Path = op.path.parent
    pname, prof, _ = d.profile_for(request, op.data)
    sampler = None
    try:
        table = None
        if spec.inputs:
            sampler = Sampler(
                op.job,
                base,
                allowed_root=d.ws.root,
                fetch_dataverse=d.fetcher(op.job, pname, prof),
                rows=200,
            )
            table = table_ref(spec.inputs[0])
            await sampler.run_until(node_for_table(op.job, table))
            con = sampler.con
        cols: list[str] | None = None
        data: list[tuple[Any, ...]] = []
        if table:
            cur = con.execute(f'SELECT * FROM "{table}"')
            cols = [c[0] for c in cur.description]
            data = cur.fetchall()

        def go() -> Any:
            import sqlite3

            db = sqlite3.connect(":memory:")
            try:
                if cols is not None:
                    names = ", ".join('"' + c.replace('"', '""') + '"' for c in cols)
                    db.execute(f"CREATE TABLE input ({names})")
                    db.executemany(
                        f"INSERT INTO input VALUES ({', '.join('?' for _ in cols)})", data
                    )
                return compare_step(
                    db,
                    "input" if cols is not None else None,
                    step.name,
                    spec,
                    vars=dict(op.job.vars),
                    base_dir=base,
                    columns=cols,
                    sample=200,
                )
            finally:
                db.close()

        rep = await asyncio.to_thread(go)
    except (ScriptOpError, PreviewError, csharp.DotnetMissing, ScriptError, ValueError) as e:
        return d.render(request, "_error.html", message=str(e))
    finally:
        if sampler is not None:
            sampler.close()
    notes = sampler.notes if sampler else []
    return d.render(request, "_script_compare.html", rep=rep, notes=notes)


async def compile_task(fd: Any, request: Request) -> Response:
    """Compile a flow's script task (C# / VB.NET with the .NET host, or Python syntax)."""
    form = await fd.form(request)
    lang = str(form.get("f.language") or "python")
    code = str(form.get("f.code") or "").replace("\r\n", "\n")
    op = fd.open(fd.ref(request))
    base = op.path.parent
    d = fd.designer
    if not code.strip():
        return d.render(request, "_error.html", message="No code to compile (a file is used).")
    if lang == "python":
        return result_view(d, request, python_diags(code, "script.py"), "Python syntax")
    data = to_plain(op.data) if not isinstance(op.data, dict) else op.data
    values: dict[str, Any] = {}
    for section in ("params", "vars"):
        for k, v in (data.get(section) or {}).items():
            values[k] = v.get("default") if isinstance(v, dict) else v
    try:
        header = csharp.task_header(lang, code, vars=values, base_dir=base)
        res = await asyncio.to_thread(csharp.compile_request, header)
    except csharp.DotnetMissing as e:
        return d.render(request, "_error.html", message=str(e))
    return result_view(d, request, res, "C#" if lang == "csharp" else "VB.NET")
