"""Script files in the designer: a step that uses `file:` edits that file in place (a
header names it and the jobs that share it; Save writes it back with the Code view's
conflict check and a version in the file history), Validate and Test in the step editor,
Move to a file, and the Scripts page of a project (list, edit, new, rename)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from d365tool.jobs import history
from d365tool.jobs.io import JobDocument, merge_into
from d365tool.jobs.transforms import ScriptStep
from d365tool.oscompat import user_path
from d365tool.scripts import files, testrun
from d365tool.scripts.check import LABELS, CheckResult, check_code
from d365tool.ui.workspace import PathError

if TYPE_CHECKING:
    from d365tool.ui.designer import Designer

MAX_CODE = 2 * 1024 * 1024


class Blocked(Exception):
    """A step save that did not happen: the script file changed on disk since the editor
    read it, or the code has errors. The panel shows `draft` again."""

    def __init__(
        self,
        message: str,
        draft: str,
        check: CheckResult | None = None,
        base: str | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.draft = draft
        self.check = check
        self.base = base


@dataclass
class PendingWrite:
    """A script file write that follows a step save."""

    path: Path
    code: str
    rel: str
    summary: str
    created: bool = False

    def run(self) -> files.SaveResult:
        return files.save_script(self.path, self.code, force=True, create=self.created)


# shared views


def check_ctx(res: CheckResult) -> dict[str, Any]:
    """Variables for `_script_result.html` from a check."""
    label = LABELS.get(res.language, res.language)
    n_err, n_warn = len(res.errors), len(res.warnings)
    if not res.compiled:
        heading = f"{label}: not compiled."
    elif res.language != "python":
        heading = f"{label}: " + (
            "does not compile."
            if n_err
            else f"compiles, {n_warn} warning{'' if n_warn == 1 else 's'}."
            if n_warn
            else "compiles, no warnings."
        )
    elif res.syntax:
        heading = f"{label}: does not compile."
    elif n_err:
        heading = f"{label}: {n_err} problem{'' if n_err == 1 else 's'} to fix."
    elif n_warn:
        heading = f"{label}: no errors, {n_warn} warning{'' if n_warn == 1 else 's'}."
    else:
        heading = f"{label}: no problems found."
    diags = [x.__dict__ for x in res.diagnostics]
    return {
        "ok": res.ok,
        "what": label,
        "diags": res.diagnostics,
        "diags_json": json.dumps(diags),
        "heading": heading,
        "note": res.note,
    }


def _uses_view(d: Designer, uses: list[files.ScriptUse], here: Path | None = None) -> list[dict]:
    out = []
    for u in uses:
        try:
            ref = d.ws.ref(u.file)
        except ValueError:
            ref = None
        href = None
        if ref is not None:
            if u.kind == "job":
                href = d.url("/jobs/edit", job=ref, node=f"step:{u.index}")
            else:
                href = d.url("/flows/edit", flow=ref)
        out.append(
            {
                "label": u.label,
                "kind": u.kind,
                "ref": ref or str(u.file),
                "href": href,
                "role": u.role,
                "mode": u.mode,
                "language": u.language,
                "here": here is not None and files.same_file(u.file, here),
            }
        )
    return out


def _loader(d: Designer) -> Any:
    def load(p: Path) -> Any:
        data = d.ws._parse(p)
        return data if isinstance(data, dict) else None

    return load


def project_uses(d: Designer, home: Path) -> dict[str, list[files.ScriptUse]]:
    return files.all_uses(home, load=_loader(d))


# the step editor


def file_ctx(d: Designer, op: Any, sc: dict[str, Any], draft: dict | None = None) -> dict | None:
    """The file header of a script step that uses `file:` (None for inline code): the
    file, whether it can be saved here, its code and hash, and the jobs that share it."""
    ref = sc.get("file")
    if not isinstance(ref, str) or not ref.strip():
        return None
    if isinstance(sc.get("code"), str) and sc["code"].strip():
        return None
    base = d.ws.base_dir(op.ref)
    path = user_path(ref, base)
    home = d.ws.home_for(op.ref)
    try:
        rel = path.resolve().relative_to(home.resolve()).as_posix()
    except ValueError:
        rel = None
    info: dict[str, Any] = {
        "ref": ref,
        "rel": rel or ref,
        "exists": path.is_file(),
        "editable": False,
        "code": None,
        "hash": "",
        "error": None,
        "uses": [],
        "summary": "",
        "scripts_url": None,
    }
    if files.language_of(path) is None:
        info["error"] = "not a .py, .cs or .vb file"
    elif not d.ws.inside(path) or rel is None:
        info["error"] = "outside the project folder: edit it in another program"
    elif path.is_symlink():
        info["error"] = "a symbolic link: edit the file it points to in another program"
    elif not path.is_file():
        info["error"] = "the file does not exist; Save creates it with the code below"
        info["editable"] = True
    else:
        info["editable"] = True
    if path.is_file():
        try:
            info["code"], info["hash"] = files.read_script(path)
        except files.ScriptFileError as e:
            info["error"] = str(e)
            info["editable"] = False
    if draft:
        info["code"] = draft.get("code", info["code"])
        info["hash"] = draft.get("base") or info["hash"]
    uses = project_uses(d, home).get(files._key(path), [])
    info["uses"] = _uses_view(d, uses)
    info["summary"] = files.describe_users(uses)
    info["count"] = len({u.file for u in uses if u.role == "runs"})
    if rel is not None and info["editable"]:
        info["scripts_url"] = d.url("/scripts/edit", job=op.ref, file=rel)
    return info


def prepare_save(
    d: Designer, op: Any, form: Any, old: dict[str, Any], vals: dict[str, Any]
) -> PendingWrite | None:
    """For a step whose editor showed a script file: take the code out of `vals` (the
    step keeps `file:`) and return the write to do once the job is saved. Raises Blocked
    when the file changed on disk since it was read, or has errors (unless `sf.force`)."""
    opened = str(form.get("sf.file") or "")
    if not opened or opened != str(old.get("file") or ""):
        return None
    code = vals.get("code")
    new_file = str(vals.get("file") or "")
    if not new_file:
        return None  # File cleared: the code becomes inline
    vals.pop("code", None)
    if not isinstance(code, str) or not code.strip():
        return None
    code = code.replace("\r\n", "\n")
    base = d.ws.base_dir(op.ref)
    path = user_path(new_file, base)
    home = d.ws.home_for(op.ref)
    if new_file != opened and path.is_file():
        return None  # pointed at another existing file: use it as it is
    if not d.ws.inside(path) or files.language_of(path) is None or path.is_symlink():
        raise Blocked(
            f"{new_file} can't be saved from here (outside the project, or not a .py, .cs or "
            ".vb file).",
            code,
        )
    force = str(form.get("sf.force") or "") == "1"
    created = not path.is_file()
    if not created:
        current, h = files.read_script(path)
        sent = str(form.get("sf.base") or "")
        # No override: the panel shown after a conflict carries the new hash.
        if sent and sent != h and current != code:
            raise Blocked(
                f"{new_file} changed on disk since you opened it (another job, the Scripts "
                "page or another program saved it). Save again to replace it with your "
                "version; the version on disk is kept in the file history.",
                code,
                base=h,
            )
    lang = str(vals.get("language") or old.get("language") or "python")
    uses = project_uses(d, home).get(files._key(path), [])
    n = len({u.file for u in uses if u.role == "runs"})
    if lang == "python" and not force:
        res = check_code(
            code, "python", mode=str(vals.get("mode") or "rows"), columns=vals.get("columns")
        )
        if res.errors:
            others = f" It is shared by {n} jobs." if n > 1 else ""
            raise Blocked(
                f"Not saved: {new_file} has {len(res.errors)} error(s).{others} Fix them, or "
                "Save anyway.",
                code,
                check=res,
                base=str(form.get("sf.base") or ""),
            )
    try:
        rel = path.resolve().relative_to(home.resolve()).as_posix()
    except ValueError:
        rel = new_file
    summary = files.describe_users(uses) if uses else ""
    return PendingWrite(path, code, rel, summary, created)


def saved_message(w: PendingWrite, res: files.SaveResult) -> str:
    if not res.changed:
        return "Saved."
    what = "created" if w.created else "saved"
    ver = f" ({res.version})" if res.version else ""
    tail = f"; {w.summary}" if w.summary and "used by 1 job" not in w.summary else ""
    return f"Saved. {w.rel} {what}{ver}{tail}."


def after_save_check(code: str, sc: dict[str, Any]) -> CheckResult | None:
    """Problems in Python code just saved (shown under the editor), or None."""
    if str(sc.get("language") or "python") != "python" or not code.strip():
        return None
    res = check_code(
        code, "python", mode=str(sc.get("mode") or "rows"), columns=list(sc.get("columns") or [])
    )
    return res if res.diagnostics else None


# samples for Test


async def _upload_text(form: Any, name: str = "t.file") -> tuple[str | None, str]:
    up = form.get(name)
    if not isinstance(up, UploadFile) or not up.filename:
        return None, ""
    raw = await up.read(testrun.MAX_CSV_BYTES + 1)
    if len(raw) > testrun.MAX_CSV_BYTES:
        raise testrun.SampleError("the CSV is larger than 20 MB; use a smaller sample")
    try:
        return raw.decode("utf-8-sig"), up.filename
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace"), up.filename


async def get_sample(
    d: Designer, form: Any, job_name: str | None, spec: ScriptStep
) -> testrun.Sample | None:
    n = testrun.clamp_sample(form.get("t.sample"))
    source = str(form.get("t.source") or "run")
    db = testrun.latest_run_db(d.logs, job_name) if job_name else None
    if source == "csv":
        text, fname = await _upload_text(form)
        if text is None:
            text = str(form.get("t.csv") or "")
            fname = "the pasted CSV"
        if not text.strip():
            raise testrun.SampleError("Paste CSV rows or choose a CSV file to test on.")
        sample = testrun.sample_from_csv(text, n, fname)
        if len(spec.inputs) > 1:
            if db is not None:
                names = spec.inputs[1:]
                sample.tables, missing = await asyncio.to_thread(testrun.tables_from_run, db, names)
                if missing:
                    sample.notes.append(f"ctx.tables has no {', '.join(missing)}")
            else:
                sample.notes.append("ctx.tables is empty: the job has no run to read it from")
        return sample
    if not spec.inputs:
        return None
    if db is None:
        raise testrun.SampleError(
            f"No run of {job_name or 'this job'} yet: do a dry run first (it keeps every "
            "step's table), or test on a CSV."
        )
    return await asyncio.to_thread(testrun.sample_from_run, db, list(spec.inputs), n)


def _timeout(form: Any, spec: ScriptStep) -> float:
    try:
        t = float(str(form.get("t.timeout") or testrun.DEFAULT_TIMEOUT))
    except ValueError:
        t = testrun.DEFAULT_TIMEOUT
    return max(1.0, min(t, spec.timeout, 600.0))


async def run_test_view(
    d: Designer,
    request: Request,
    *,
    spec: ScriptStep,
    code: str,
    form: Any,
    job_name: str | None,
    base: Path,
    vars: dict[str, Any],
    filename: str,
    shown: str,
) -> Response:
    try:
        sample = await get_sample(d, form, job_name, spec)
        outcome = await asyncio.to_thread(
            testrun.run_test,
            spec,
            code,
            sample,
            base_dir=base,
            vars=vars,
            timeout=_timeout(form, spec),
            filename=filename,
            shown=shown,
        )
    except testrun.SampleError as e:
        return d.render(request, "_error.html", message=str(e))
    diags = []
    if outcome.error_line:
        diags.append(
            {
                "line": outcome.error_line,
                "column": 1,
                "severity": "error",
                "id": "test",
                "message": outcome.error or "",
            }
        )
    return d.render(
        request,
        "_script_test.html",
        o=outcome,
        note=testrun.REDIRECT_NOTE,
        diags_json=json.dumps(diags),
    )


# step editor endpoints


def _step_spec(form: Any, raw: dict[str, Any]) -> tuple[ScriptStep, str | None]:
    """The step's script settings as edited in the form (code from the editor)."""
    from d365tool.ui.forms import FormErrors, parse

    old = dict(raw or {})
    try:
        vals, _ = parse(ScriptStep, form, old, prefix="f.script.", skip={"path_map"})
        vals["path_map"] = old.get("path_map") or {}
    except (FormErrors, ValueError):
        vals = dict(old)
    code = form.get("f.script.code")
    if isinstance(code, str) and code.strip():
        vals["code"] = code.replace("\r\n", "\n")
        vals.pop("file", None)
    elif not vals.get("code") and old.get("file"):
        vals["file"] = old["file"]
    file_ref = old.get("file") if isinstance(old.get("file"), str) else None
    return ScriptStep.model_validate(vals), file_ref


async def test_step(d: Designer, request: Request) -> Response:
    form = await d.form(request)
    op = d.open(d.ref(request))
    node = request.query_params.get("node", "")
    kind, _, raw = d.node_parts(op, node)
    if kind != "step" or not isinstance(raw.get("script"), dict):
        return d.render(request, "_error.html", message="Not a script step.")
    base = d.ws.base_dir(op.ref)
    try:
        spec, file_ref = _step_spec(form, raw["script"])
        from d365tool.jobs.script import ScriptError, script_source

        code, _ = script_source(spec, base)
    except (ValidationError, ValueError, ScriptError) as e:
        msgs = getattr(e, "errors", None)
        text = "; ".join(str(x.get("msg")) for x in msgs()) if callable(msgs) else str(e)
        return d.render(request, "_error.html", message=text)
    if file_ref:
        path = user_path(file_ref, base)
        filename, shown = str(path), file_ref
    else:
        filename, shown = "<script>", "script"
    vars_ = dict(op.job.vars) if op.job is not None else dict(op.data.get("vars") or {})
    return await run_test_view(
        d,
        request,
        spec=spec,
        code=code,
        form=form,
        job_name=str(op.data.get("job") or "") or None,
        base=base,
        vars=vars_,
        filename=filename,
        shown=shown,
    )


async def confirm_move(d: Designer, request: Request) -> Response:
    op = d.open(d.ref(request))
    node = request.query_params.get("node", "")
    kind, key, raw = d.node_parts(op, node)
    sc = raw.get("script") if kind == "step" else None
    if not isinstance(sc, dict) or not sc.get("code"):
        return d.render(request, "_error.html", message="Only a step with inline code moves.")
    home = d.ws.home_for(op.ref)
    target = files.unique_script_path(
        home, str(raw.get("name") or "script"), str(sc.get("language") or "python")
    )
    rel = target.relative_to(home).as_posix()
    return d.render(
        request,
        "_script_move.html",
        to=rel,
        nq=d.url("", job=op.ref, node=node, profile=request.query_params.get("profile")).lstrip(
            "?"
        ),
        folder=str(home),
    )


async def move_step(d: Designer, request: Request) -> Response:
    form = await d.form(request)
    op = d.open(d.ref(request))
    node = request.query_params.get("node", "")
    kind, key, raw = d.node_parts(op, node)
    sc = raw.get("script") if kind == "step" else None
    if not isinstance(sc, dict) or not sc.get("code"):
        return await d.panel(
            request, op, node, errors=["Only a step with inline code moves."], oob=False
        )
    home = d.ws.home_for(op.ref)
    to = str(form.get("to") or "").strip()
    target: Path | None = None
    try:
        if to and "/" not in to.replace("\\", "/"):
            to = f"{files.SCRIPTS_DIR}/{to}"
        if to and files.language_of(to) is None:
            to += files.LANG_SUFFIX.get(str(sc.get("language") or "python"), ".py")
        target = files.safe_rel(home, to)
        code = form.get("f.script.code")
        node_sc = op.doc.doc["steps"][key]["script"]
        if isinstance(code, str) and code.strip():
            merge_into(node_sc, {"code": code.replace("\r\n", "\n")})
        ref = files.move_to_file(op.doc, key, op.path, target)
        op.doc.save()
    except (files.ScriptFileError, ValidationError, ValueError) as e:
        if (
            target is not None
            and target.is_file()
            and not op.doc.doc["steps"][key]["script"].get("code")
        ):
            target.unlink(missing_ok=True)
        msg = (
            str(e)
            if not isinstance(e, ValidationError)
            else "; ".join(x["msg"] for x in e.errors())
        )
        return await d.panel(request, op, node, errors=[f"Not moved: {msg}"], oob=False)
    return await d.panel(
        request,
        d.open(op.ref),
        node,
        message=f"Moved the code to {target.relative_to(home).as_posix()}; the step now has "
        f"file: {ref}. Other jobs can use the same file.",
    )


# the Scripts page


class ScriptsPage:
    """`/scripts`: the script files of a project folder and the jobs that use each one."""

    def __init__(self, designer: Designer):
        self.d = designer
        self.ws = designer.ws

    def routes(self) -> list[Route]:
        from d365tool.ui.codeview import tag_routes

        return tag_routes(
            [
                Route("/scripts", self.page),
                Route("/scripts/edit", self.edit),
                Route("/scripts/save", self.save, methods=["POST"]),
                Route("/scripts/check", self.check, methods=["POST"]),
                Route("/scripts/test", self.test, methods=["POST"]),
                Route("/scripts/new", self.new, methods=["POST"]),
                Route("/scripts/rename/confirm", self.confirm_rename),
                Route("/scripts/rename", self.rename, methods=["POST"]),
            ],
            "scripts",
        )

    # scope: a job or flow ref (its project), or a project id

    def scope(self, request: Request) -> tuple[Path, dict[str, str]]:
        q = request.query_params
        try:
            for k in ("job", "flow"):
                ref = q.get(k)
                if ref:
                    self.ws.resolve(ref)
                    return self.ws.home_for(ref).resolve(), {k: ref}
            pid = q.get("project") or None
            return self.ws.project_root(pid).resolve(), ({"project": pid} if pid else {})
        except PathError as e:
            raise HTTPException(400, str(e)) from e

    def target(self, request: Request, *, must_exist: bool = True) -> tuple[Path, dict, Path, str]:
        home, sq = self.scope(request)
        rel = request.query_params.get("file", "")
        try:
            path = files.safe_rel(home, rel, must_exist=must_exist)
        except files.ScriptFileError as e:
            raise HTTPException(404 if "no script file" in str(e) else 400, str(e)) from e
        return home, sq, path, path.relative_to(home).as_posix()

    def crumbs(self, request: Request, sq: dict[str, str], file: str | None = None) -> list:
        from d365tool.ui import jobfolders as jf

        profile = request.query_params.get("profile")
        ref = sq.get("job") or sq.get("flow")
        if ref:
            out = list(self.d.folder_crumbs(ref, profile))
        elif sq.get("project"):
            e = self.ws.registry.get(sq["project"])
            out = [("Jobs", jf.href("", profile=profile))]
            out.append(
                (e.name if e else sq["project"], jf.href("@" + sq["project"], profile=profile))
            )
        else:
            out = [("Jobs", jf.href("", profile=profile))]
        out.append(("Scripts", self.d.url("/scripts", **sq) if file else None))
        if file:
            out.append((file, None))
        return out

    async def page(self, request: Request) -> Response:
        home, sq = self.scope(request)
        uses = project_uses(self.d, home)

        def listing() -> tuple[list[files.ScriptInfo], list[dict]]:
            scripts = files.list_scripts(home, uses=uses)
            listed = {files._key(s.path) for s in scripts}
            others = []
            for key, us in sorted(uses.items()):
                p = files.resolve_use(us[0])
                if key in listed or not p.is_file():
                    continue
                try:
                    rel = p.resolve().relative_to(home).as_posix()
                except ValueError:
                    continue
                if files.language_of(p) is None:
                    continue
                others.append({"rel": rel, "language": files.language_of(p), "uses": us})
            return scripts, others

        from d365tool.ui.cloud import off_loop

        scripts, others = await off_loop(listing)
        rows = [
            {
                "rel": s.rel,
                "language": s.language,
                "size": s.size,
                "mtime": s.mtime,
                "uses": _uses_view(self.d, s.uses),
                "summary": files.describe_users(s.uses),
                "count": len(s.jobs),
            }
            for s in scripts
        ]
        rows += [
            {
                "rel": o["rel"],
                "language": o["language"],
                "size": None,
                "mtime": None,
                "uses": _uses_view(self.d, o["uses"]),
                "summary": files.describe_users(o["uses"]),
                "count": len({u.file for u in o["uses"] if u.role == "runs"}),
                "outside": True,
            }
            for o in others
        ]
        return self.d.render(
            request,
            "scripts.html",
            rows=rows,
            folder=str(home),
            sq=sq,
            q=self.d.url("", **sq).lstrip("?"),
            crumbs=self.crumbs(request, sq),
            message=request.query_params.get("msg"),
        )

    def _uses(self, home: Path, path: Path) -> list[files.ScriptUse]:
        return project_uses(self.d, home).get(files._key(path), [])

    async def edit(self, request: Request) -> Response:
        home, sq, path, rel = self.target(request)
        try:
            code, h = files.read_script(path)
        except files.ScriptFileError as e:
            raise HTTPException(400, str(e)) from e
        uses = self._uses(home, path)
        lang = files.language_of(path) or "python"
        runs = [u for u in uses if u.role == "runs" and u.kind == "job"]
        q = self.d.url("", **sq, file=rel).lstrip("?")
        return self.d.render(
            request,
            "script_edit.html",
            rel=rel,
            code=code,
            base_hash=h,
            language=lang,
            label=LABELS.get(lang, lang),
            uses=_uses_view(self.d, uses),
            summary=files.describe_users(uses),
            tests=[
                {"value": f"{self.ws.ref(u.file)}#{u.index}", "label": u.label, "mode": u.mode}
                for u in runs
                if self._ref_ok(u.file)
            ],
            q=q,
            sq=sq,
            sq_q=self.d.url("", **sq).lstrip("?"),
            crumbs=self.crumbs(request, sq, rel),
            nversions=len(history.FileHistory(path).versions()),
            message=request.query_params.get("msg"),
            sample=testrun.DEFAULT_SAMPLE,
            timeout=int(testrun.DEFAULT_TIMEOUT),
        )

    def _ref_ok(self, p: Path) -> bool:
        try:
            self.ws.ref(p)
            return True
        except ValueError:
            return False

    async def _code(self, request: Request) -> tuple[Any, str]:
        form = await self.d.form(request)
        code = str(form.get("code") or "")
        if len(code) > MAX_CODE:
            raise HTTPException(413, "The script is too large.")
        return form, code.replace("\r\n", "\n")

    def _use_step(self, value: str) -> tuple[Any, Any, Path, Any] | None:
        """(job, step, job file, raw script settings) for a `ref#index` test choice."""
        ref, _, idx = str(value or "").rpartition("#")
        if not ref or not idx.isdigit():
            return None
        try:
            path = self.ws.resolve(ref)
            doc = JobDocument.open(path)
        except (PathError, OSError, ValueError):
            return None
        data = doc.plain()
        steps = data.get("steps") or []
        i = int(idx)
        if (
            i >= len(steps)
            or not isinstance(steps[i], dict)
            or not isinstance(steps[i].get("script"), dict)
        ):
            return None
        try:
            job = doc.job()
        except (ValidationError, ValueError):
            job = None
        return job, steps[i], path, steps[i]["script"]

    def _check(self, code: str, lang: str, form: Any, home: Path, path: Path) -> CheckResult:
        choice = str(form.get("use") or "")
        uses = [u for u in self._uses(home, path) if u.role == "runs"]
        mode, columns, compiler = "rows", None, None
        picked = self._use_step(choice) if choice else None
        if picked is None and uses and uses[0].kind == "job":
            u = uses[0]
            try:
                picked = self._use_step(f"{self.ws.ref(u.file)}#{u.index}")
            except ValueError:
                picked = None
        if picked is not None:
            job, step, jpath, raw = picked
            mode = str(raw.get("mode") or "rows")
            columns = list(raw.get("columns") or [])
            if lang != "python" and job is not None:
                from d365tool.scripts import csharp

                st = next((s for s in job.steps if s.name == step.get("name")), None)
                if st is not None:
                    base = jpath.parent

                    def compiler(c: str) -> Any:
                        return csharp.compile_job_step(job, st, base, c)
        elif uses and uses[0].kind == "flow":
            mode = "table"
        elif str(form.get("t.mode") or "") in ("rows", "table"):
            mode = str(form.get("t.mode"))
        return check_code(
            code, lang, mode=mode, columns=columns, compiler=compiler, base_dir=path.parent
        )

    async def check(self, request: Request) -> Response:
        form, code = await self._code(request)
        home, _, path, _ = self.target(request)
        lang = files.language_of(path) or "python"
        res = await asyncio.to_thread(self._check, code, lang, form, home, path)
        return self.d.render(request, "_script_result.html", **check_ctx(res))

    async def save(self, request: Request) -> Response:
        form, code = await self._code(request)
        home, sq, path, rel = self.target(request)
        q = self.d.url("", **sq, file=rel).lstrip("?")
        lang = files.language_of(path) or "python"
        force = str(form.get("force") or "") == "1"
        keep_errors = force or str(form.get("force_check") or "") == "1"
        res = None
        if lang == "python":
            res = await asyncio.to_thread(self._check, code, lang, form, home, path)
        if res is not None and res.errors and not keep_errors:
            n = len({u.file for u in self._uses(home, path) if u.role == "runs"})
            return self.d.render(
                request,
                "_script_saved.html",
                state="errors",
                q=q,
                message=f"Not saved: the script has {len(res.errors)} error(s)"
                + (f" and is used by {n} jobs" if n > 1 else "")
                + ". Fix them, or save anyway.",
                check=check_ctx(res),
            )
        try:
            saved = files.save_script(path, code, base=str(form.get("base") or ""), force=force)
        except files.ScriptConflict as e:
            return self.d.render(
                request, "_script_saved.html", state="conflict", q=q, message=str(e)
            )
        except files.ScriptFileError as e:
            return self.d.render(request, "_script_saved.html", state="failed", q=q, message=str(e))
        n = len({u.file for u in self._uses(home, path) if u.role == "runs"})
        if not saved.changed:
            msg = "No changes to save."
        else:
            msg = f"Saved {rel}" + (f" ({saved.version})" if saved.version else "")
            msg += f"; {n} jobs use it." if n > 1 else "."
        return self.d.render(
            request,
            "_script_saved.html",
            state="saved",
            message=msg,
            hash=saved.hash,
            check=check_ctx(res) if res is not None and res.diagnostics else None,
            nversions=saved.versions or len(history.FileHistory(path).versions()),
        )

    async def test(self, request: Request) -> Response:
        form, code = await self._code(request)
        home, _, path, rel = self.target(request)
        lang = files.language_of(path) or "python"
        picked = self._use_step(str(form.get("use") or ""))
        job_name = None
        vars_: dict[str, Any] = {}
        try:
            if picked is not None:
                job, step, jpath, raw = picked
                vals = {**raw, "code": code}
                vals.pop("file", None)
                spec = ScriptStep.model_validate(vals)
                job_name = str(job.job) if job is not None else None
                vars_ = dict(job.vars) if job is not None else {}
                base = jpath.parent
            else:
                mode = str(form.get("t.mode") or "rows")
                spec = ScriptStep(
                    language=lang,  # type: ignore[arg-type]
                    mode="table" if mode == "table" else "rows",
                    inputs=["input"],
                    code=code,
                )
                base = home
                if str(form.get("t.source") or "run") != "csv":
                    form = _Override(form, {"t.source": "csv"})
        except (ValidationError, ValueError) as e:
            return self.d.render(request, "_error.html", message=str(e))
        return await run_test_view(
            self.d,
            request,
            spec=spec,
            code=code,
            form=form,
            job_name=job_name,
            base=base,
            vars=vars_,
            filename=str(path),
            shown=rel,
        )

    async def new(self, request: Request) -> Response:
        from d365tool.ui.stepforms import SCRIPT_TEMPLATES

        form = await self.d.form(request)
        home, sq = self.scope(request)
        lang = str(form.get("language") or "python")
        if lang not in files.LANG_SUFFIX:
            lang = "python"
        name = str(form.get("name") or "").strip().replace("\\", "/")
        if name and "/" not in name:
            name = f"{files.SCRIPTS_DIR}/{name}"
        if name and files.language_of(name) is None:
            name += files.LANG_SUFFIX[lang]
        try:
            with history.source("scripts"):
                path = files.new_script(home, name, SCRIPT_TEMPLATES.get(lang, ""))
        except files.ScriptFileError as e:
            return self.d.render(request, "_error.html", message=str(e))
        rel = path.relative_to(home).as_posix()
        return self.d.redirect(
            request, self.d.url("/scripts/edit", **sq, file=rel, msg=f"Created {rel}.")
        )

    async def confirm_rename(self, request: Request) -> Response:
        home, sq, path, rel = self.target(request)
        uses = self._uses(home, path)
        return self.d.render(
            request,
            "_script_rename.html",
            rel=rel,
            uses=_uses_view(self.d, uses),
            files_count=len({u.file for u in uses}),
            q=self.d.url("", **sq, file=rel).lstrip("?"),
        )

    async def rename(self, request: Request) -> Response:
        form = await self.d.form(request)
        home, sq, path, rel = self.target(request)
        to = str(form.get("to") or "").strip().replace("\\", "/")
        if to and "/" not in to:
            to = f"{Path(rel).parent.as_posix()}/{to}" if "/" in rel else to
        if to and files.language_of(to) is None:
            to += path.suffix
        try:
            new = files.safe_rel(home, to)
            if new == path:
                return self.d.render(request, "_error.html", message="That is the current name.")
            with history.source("scripts"):
                res = files.rename_script(home, path, new, update=form.get("update") == "1")
        except files.ScriptFileError as e:
            return self.d.render(request, "_error.html", message=str(e))
        new_rel = new.relative_to(home).as_posix()
        msg = f"Renamed {rel} to {new_rel}"
        if res.updated:
            msg += f"; updated {res.references} reference(s) in {len(res.updated)} file(s)"
        return self.d.redirect(
            request, self.d.url("/scripts/edit", **sq, file=new_rel, msg=msg + ".")
        )


class _Override:
    """A form with some values replaced."""

    def __init__(self, form: Any, values: dict[str, str]):
        self._form = form
        self._values = values

    def get(self, key: str, default: Any = None) -> Any:
        if key in self._values:
            return self._values[key]
        return self._form.get(key, default)
