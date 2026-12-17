"""The Code view of the job and flow designers, version history and project bundles.

The editor saves the text exactly as typed (comments and layout are the user's), after a
syntax check; validation problems only ask for a confirmation. Every check maps findings to
lines through the ruamel tree, so the editor can mark them in the gutter. Versions come
from `d365tool.jobs.history`; every save path records them there.
"""

from __future__ import annotations

import asyncio
import glob
import hashlib
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import ValidationError
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import MarkedYAMLError as RuamelMarkedError
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from d365tool.config import ConfigError, load_data_connections, load_profiles
from d365tool.jobs import history
from d365tool.jobs.bundle import (
    MAX_FILES,
    MAX_TOTAL_BYTES,
    BundleError,
    bundle_name,
    data_files,
    export_bundle,
    import_bundle,
    size_text,
)
from d365tool.jobs.io import _yaml, write_text_atomic, yaml_load
from d365tool.oscompat import user_path
from d365tool.ui import yamlcomplete as yc
from d365tool.ui.cloud import ensure_editable, off_loop
from d365tool.ui.workspace import PathError

if TYPE_CHECKING:
    from d365tool.ui.designer import Designer

KINDS = ("job", "flow")
MAX_TEXT = 2 * 1024 * 1024
MAX_BUNDLE = MAX_TOTAL_BYTES + 16 * 1024 * 1024
SCRIPT_MODES = {"python": "python", "csharp": "text/x-csharp", "vb": "text/x-vb"}
SCRIPT_LABELS = {"python": "Python", "csharp": "C#", "vb": "VB.NET"}
_schemas: dict[str, yc.SchemaNav] = {}


@dataclass
class Problem:
    level: str  # error / warning
    message: str
    where: str = ""
    line: int | None = None  # 0-based
    col: int | None = None
    syntax: bool = False


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def schema_nav(kind: str) -> yc.SchemaNav:
    if kind not in _schemas:
        from d365tool.schema_export import build_schema

        _schemas[kind] = yc.SchemaNav(build_schema(kind))
    return _schemas[kind]


# lines of findings


def _pos(node: Any, key: Any) -> tuple[int, int] | None:
    try:
        if isinstance(node, CommentedMap):
            return tuple(node.lc.key(key))  # type: ignore[return-value]
        if isinstance(node, CommentedSeq):
            return tuple(node.lc.item(key))  # type: ignore[return-value]
    except (KeyError, IndexError, AttributeError, TypeError):
        return None
    return None


def line_of(doc: Any, loc: tuple[Any, ...] | list[Any]) -> tuple[int, int] | None:
    """(line, column) of the deepest node of `loc` in a ruamel tree; parts that are not in
    the tree (union member names) are skipped."""
    node, best = doc, None
    for seg in loc:
        if isinstance(node, CommentedMap) and not isinstance(seg, int) and str(seg) in node:
            best = _pos(node, str(seg)) or best
            node = node[str(seg)]
        elif isinstance(node, CommentedSeq) and isinstance(seg, int) and 0 <= seg < len(node):
            best = _pos(node, seg) or best
            node = node[seg]
    return best


def _named(seq: Any, name: str) -> int | None:
    if isinstance(seq, CommentedSeq):
        for i, it in enumerate(seq):
            if isinstance(it, CommentedMap) and str(it.get("name")) == name:
                return i
    return None


def job_where_line(doc: CommentedMap, where: str, message: str = "") -> tuple[int, int] | None:
    w = where.strip()
    if w == "job":
        head = message.split(":", 1)[0].strip()
        hit = job_where_line(doc, head) if head and head != "job" else None
        return hit or line_of(doc, ["job"])
    if w == "job checks":
        return line_of(doc, ["checks"])
    if ": check " in w:
        return job_where_line(doc, w.split(": check ", 1)[0])
    m = re.match(r"^(destinations|post|steps)\[(\d+)\]", w)
    if m:
        return line_of(doc, [m.group(1), int(m.group(2))])
    if w.startswith("source "):
        return line_of(doc, ["sources", w[7:]])
    if w.startswith("step "):
        i = _named(doc.get("steps"), w[5:])
        return line_of(doc, ["steps", i]) if i is not None else None
    sources = doc.get("sources")
    if isinstance(sources, CommentedMap) and w in sources:
        return line_of(doc, ["sources", w])
    i = _named(doc.get("steps"), w)
    if i is not None:
        return line_of(doc, ["steps", i])
    dests = doc.get("destinations")
    if isinstance(dests, CommentedSeq):
        for i, d in enumerate(dests):
            if isinstance(d, CommentedMap) and w in (str(d.get("name")), str(d.get("description"))):
                return line_of(doc, ["destinations", i])
    return None


def flow_where_line(doc: CommentedMap, where: str) -> tuple[int, int] | None:
    from d365tool.ui.flowdesigner import locate

    w = where.strip()
    if w == "flow":
        return line_of(doc, ["flow"])
    if w.startswith("vars."):
        return line_of(doc, ["vars", w[5:]])
    try:
        hit = locate(doc, w)
    except Exception:
        hit = None
    if hit:
        return _pos(hit[0], hit[1])
    return None


def _syntax_problem(e: Exception) -> Problem:
    mark = getattr(e, "problem_mark", None) or getattr(e, "context_mark", None)
    msg = str(getattr(e, "problem", None) or e).strip()
    ctx = getattr(e, "context", None)
    if ctx and ctx not in msg:
        msg = f"{msg} ({ctx})"
    line = getattr(mark, "line", None)
    col = getattr(mark, "column", None)
    return Problem("error", f"YAML: {msg}", "yaml", line, col, syntax=True)


def parse(text: str) -> tuple[Any, list[Problem]]:
    """The ruamel tree of `text`, or the syntax problems."""
    try:
        yaml_load(text)
    except yaml.YAMLError as e:
        return None, [_syntax_problem(e)]
    try:
        doc = _yaml(text).load(text) if text.strip() else CommentedMap()
    except (RuamelMarkedError, Exception) as e:
        return None, [_syntax_problem(e)]
    if not isinstance(doc, CommentedMap):
        return None, [
            Problem("error", "The file must be a YAML mapping (key: value).", "yaml", 0, 0, True)
        ]
    return doc, []


def tree_path(doc: Any, loc: tuple[Any, ...]) -> list[Any]:
    """The parts of a pydantic location that are keys or indexes in the tree (union member
    names dropped); a trailing unknown key (an extra field) is kept."""
    node, out = doc, []
    for i, seg in enumerate(loc):
        if isinstance(node, CommentedMap) and not isinstance(seg, int) and str(seg) in node:
            out.append(str(seg))
            node = node[str(seg)]
        elif isinstance(node, CommentedSeq) and isinstance(seg, int) and 0 <= seg < len(node):
            out.append(seg)
            node = node[seg]
        elif i == len(loc) - 1 and isinstance(node, CommentedMap) and not isinstance(seg, int):
            out.append(str(seg))
    return out


def _pydantic_problems(e: ValidationError, doc: CommentedMap, kind: str) -> list[Problem]:
    out = []
    for err in e.errors():
        loc = tuple(err.get("loc") or ())
        shown = ".".join(str(x) for x in tree_path(doc, loc))
        pos = line_of(doc, loc)
        msg = str(err.get("msg") or "")
        out.append(Problem("error", msg, shown or kind, *(pos or (None, None))))
    return out


async def check_text(
    kind: str, text: str, base_dir: Path, *, entity_of: Any = None
) -> tuple[list[Problem], Any]:
    """Syntax, model and validator problems of job or flow text, with lines."""
    early, doc, model, problems = await asyncio.to_thread(_parse_model, kind, text)
    if early is not None:
        return early, None
    if kind == "job":
        from d365tool.jobs.validate import validate_job
        from d365tool.ui.cloud import PROVIDER, cloud_inputs

        pending = cloud_inputs(model, base_dir)
        if pending:
            return [
                Problem(
                    "warning",
                    f"{p.name} is still downloading from {PROVIDER}; checks that read it run "
                    "once it has arrived.",
                    kind,
                )
                for p in pending
            ], model
        if entity_of is None:
            findings = await off_loop(lambda: asyncio.run(validate_job(model, base_dir=base_dir)))
        else:
            findings = await validate_job(model, base_dir=base_dir, entity_of=entity_of)
        for f in findings:
            if f.level == "info":
                continue
            where, message = f.where, f.message
            head, sep, rest = message.partition(": ")
            if where == "job" and sep and job_where_line(doc, head):
                where, message = head, rest
            pos = job_where_line(doc, f.where, f.message)
            problems.append(Problem(f.level, message, where, *(pos or (None, None))))
    else:
        from d365tool.jobs.flow_validate import connection_kinds, validate_flow
        from d365tool.ui.flowdesigner import _load_job

        findings = await asyncio.to_thread(
            validate_flow,
            model,
            base_dir=base_dir,
            connections=connection_kinds(),
            load_job=_load_job,
        )
        for f in findings:
            pos = flow_where_line(doc, f.where)
            problems.append(Problem(f.level, f.message, f.where, *(pos or (None, None))))
    return problems, model


def _parse_model(kind: str, text: str) -> tuple[list[Problem] | None, Any, Any, list[Problem]]:
    """(problems that stop the checks or None, the parsed document, the model, problems)."""
    doc, problems = parse(text)
    if doc is None:
        return problems, None, None, problems
    other = "flow" if kind == "job" else "job"
    if kind not in doc:
        if other in doc:
            msg = f"This is a {other} file (it has `{other}:`)."
        else:
            msg = f"A {kind} file starts with `{kind}: <name>`."
        return [Problem("error", msg, kind, 0, 0)], doc, None, problems
    try:
        if kind == "job":
            from d365tool.jobs.models import Job

            model = Job.model_validate(yaml_load(text))
        else:
            from d365tool.jobs.flow_runner import load_flow

            model = load_flow(text)
    except ValidationError as e:
        return _pydantic_problems(e, doc, kind), doc, None, problems
    except (ValueError, TypeError) as e:
        return [Problem("error", str(e), kind, 0, 0)], doc, None, problems
    return None, doc, model, problems


# compiled view


@dataclass
class CompiledItem:
    name: str
    kind: str
    lang: str | None = None  # CodeMirror mode
    lang_label: str = ""
    code: str | None = None
    note: str | None = None
    link: str | None = None


def _script_code(
    code: str | None, file: str | None, base: Path, root: Path
) -> tuple[str | None, str | None]:
    if code:
        return code, None
    if not file:
        return None, "no code"
    p = user_path(file, base)
    try:
        if not p.resolve().is_relative_to(root):
            return None, f"{file} is outside the jobs folder"
        return p.read_text(encoding="utf-8", errors="replace"), None
    except OSError as e:
        return None, f"{file}: {e.strerror or e}"


def compiled_job(job: Any, base: Path, root: Path) -> list[CompiledItem]:
    from d365tool.jobs.validate import explain_steps

    out = []
    for step, s in zip(job.steps, explain_steps(job, base_dir=base), strict=False):
        item = CompiledItem(s.name, s.kind, note=s.note)
        if step.script is not None:
            lang = step.script.language
            item.lang, item.lang_label = SCRIPT_MODES.get(lang), SCRIPT_LABELS.get(lang, lang)
            item.code, err = _script_code(step.script.code, step.script.file, base, root)
            if err:
                item.note = f"{item.note}; {err}" if item.note else err
        elif s.sql:
            item.lang, item.lang_label, item.code = "text/x-sql", "SQL", s.sql
        out.append(item)
    return out


def compiled_flow(flow: Any, base: Path, root: Path, ws: Any) -> list[CompiledItem]:
    from d365tool.jobs.flow_models import walk

    out = []
    for path, t in walk(flow.tasks):
        typ = getattr(t, "type", "")
        if typ == "sql":
            out.append(CompiledItem(path, "sql", "text/x-sql", "SQL", t.query))
        elif typ == "script":
            code, err = _script_code(t.code, t.file, base, root)
            out.append(
                CompiledItem(
                    path, "script", SCRIPT_MODES.get(t.language), SCRIPT_LABELS.get(t.language, ""),
                    code, err,
                )
            )  # fmt: skip
        elif typ == "job":
            p = user_path(t.job, base)
            link = None
            try:
                if p.resolve().is_relative_to(root) and p.is_file():
                    link = "/jobs/code?job=" + _q(ws.ref(p))
            except (OSError, ValueError):
                link = None
            out.append(CompiledItem(path, "job", note=f"runs {t.job}", link=link))
    return out


def _q(s: str) -> str:
    from urllib.parse import quote

    return quote(s, safe="")


class CodeView:
    def __init__(self, designer: Designer):
        self.designer = designer
        self.ui = designer.ui
        self.ws = designer.ws
        self._qt: Any = None

    def routes(self) -> list[Route]:
        return [
            Route("/jobs/code", self.page),
            Route("/flows/code", self.page),
            Route("/jobs/code/check", self.check, methods=["POST"]),
            Route("/jobs/code/save", self.save, methods=["POST"]),
            Route("/jobs/code/complete", self.complete, methods=["POST"]),
            Route("/jobs/code/compiled", self.compiled, methods=["POST"]),
            Route("/jobs/code/text", self.current_text),
            Route("/jobs/history", self.history_view),
            Route("/jobs/history/diff", self.diff_view),
            Route("/jobs/history/version", self.version_file),
            Route("/jobs/history/restore", self.restore, methods=["POST"]),
            Route("/jobs/history/confirm-restore", self.confirm_restore),
            Route("/jobs/history/tag", self.tag, methods=["POST"]),
            Route("/jobs/history/keep", self.keep, methods=["POST"]),
            Route("/jobs/bundle/files", self.bundle_files),
            Route("/jobs/bundle/export", self.bundle_export, methods=["POST"]),
            Route("/jobs/bundle/import", self.bundle_import, methods=["POST"]),
        ]

    # plumbing

    def target(self, request: Request) -> tuple[str, str, Path]:
        """(kind, ref, path) from `?job=` or `?flow=`."""
        q = request.query_params
        kind = "flow" if q.get("flow") is not None else "job"
        ref = q.get(kind) or ""
        try:
            path = self.ws.resolve(ref)
        except PathError as e:
            raise HTTPException(400, str(e)) from e
        if not path.is_file():
            raise HTTPException(404, f"No {kind} {ref}")
        ensure_editable(path)
        return kind, ref, path

    def query(self, kind: str, ref: str, **extra: Any) -> str:
        return self.designer.url("", **{kind: ref, **extra}).lstrip("?")

    def base(self, kind: str, ref: str, path: Path) -> Path:
        return self.ws.base_dir(ref) if kind == "job" else path.parent

    def profile_name(self, request: Request, text: str | None = None) -> str | None:
        name = request.query_params.get("profile") or None
        if not name and text:
            m = re.search(r"^profile:\s*['\"]?([^'\"#\s]+)", text, re.M)
            name = m.group(1) if m else None
        try:
            return self.ui.resolve(name)[0]
        except (ConfigError, KeyError, ValueError):
            return None

    def querytools(self) -> Any:
        if self._qt is None:
            from d365tool.ui.querytools import QueryTools

            self._qt = QueryTools(self.ui, self.ws)
        return self._qt

    async def form_text(self, request: Request) -> tuple[Any, str]:
        await self.ui.check_csrf(request)
        form = await request.form()
        text = str(form.get("text") or "")
        if len(text) > MAX_TEXT:
            raise HTTPException(413, "The text is too large.")
        return form, text.replace("\r\n", "\n")

    # page

    async def page(self, request: Request) -> Response:
        want = "flow" if request.url.path.startswith("/flows/") else "job"
        kind, ref, path = self.target(request)
        if kind != want:
            return RedirectResponse(f"/{kind}s/code?{self.query(kind, ref)}", status_code=303)
        raw = path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        try:
            data = yaml_load(text)
        except yaml.YAMLError:
            data = None
        data = data if isinstance(data, dict) else {}
        pname = self.profile_name(request, text)
        fh = history.FileHistory(path)
        q = self.query(kind, ref, profile=request.query_params.get("profile"))
        return self.ui.render(
            request,
            "code.html",
            kind=kind,
            ref=ref,
            name=str(data.get(kind) or ref),
            text=text.replace("\r\n", "\n"),
            base_hash=text_hash(text.replace("\r\n", "\n")),
            profile=pname,
            q=q,
            design_url=f"/{kind}s/edit?{q}",
            nversions=len(fh.versions()),
            disabled=data.get("enabled") is False,
        )

    # checks and saves

    async def check(self, request: Request) -> Response:
        form, text = await self.form_text(request)
        kind, ref, path = self.target(request)
        entity_of = None
        notes: list[str] = []
        if kind == "job" and str(form.get("deep") or "") == "1":
            entity_of, note = await self._entity_of(request, text)
            if note:
                notes.append(note)
        try:
            problems, _ = await check_text(
                kind, text, self.base(kind, ref, path), entity_of=entity_of
            )
        except Exception as e:
            from d365tool.ui.app import describe_error

            problems = [Problem("warning", f"Not all checks ran: {describe_error(e)}", kind)]
        return JSONResponse(
            {
                "problems": [asdict(p) for p in problems],
                "errors": sum(1 for p in problems if p.level == "error"),
                "warnings": sum(1 for p in problems if p.level == "warning"),
                "syntax": any(p.syntax for p in problems),
                "notes": notes,
            }
        )

    async def _entity_of(self, request: Request, text: str) -> tuple[Any, str | None]:
        from d365tool.metadata.models import UnknownEntityError

        pname = self.profile_name(request, text)
        if pname is None:
            return None, "Metadata checks skipped: no environment."
        try:
            _, prof = self.ui.resolve(pname)
        except ConfigError as e:
            return None, f"Metadata checks skipped: {e}"
        qt = self.querytools()

        async def entity_of(n: str) -> Any:
            try:
                return await qt.entity_meta(pname, prof, n)
            except UnknownEntityError:
                return None

        return entity_of, f"Checked against '{pname}' metadata."

    async def save(self, request: Request) -> Response:
        form, text = await self.form_text(request)
        kind, ref, path = self.target(request)
        force = str(form.get("force") or "") == "1"
        if text and not text.endswith("\n"):
            text += "\n"
        doc, syntax = parse(text)
        if doc is None:
            return JSONResponse(
                {
                    "ok": False,
                    "blocked": True,
                    "message": "Not saved: fix the YAML syntax error first.",
                    "problems": [asdict(p) for p in syntax],
                }
            )
        current = path.read_bytes().decode("utf-8", errors="replace")
        crlf = "\r\n" in current
        base = str(form.get("base") or "")
        if base and base != text_hash(current.replace("\r\n", "\n")) and not force:
            return JSONResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "message": "The file changed since you opened it (in the designer or "
                    "another program). Save anyway to replace it; the other version is kept "
                    "in the history.",
                }
            )
        problems, _ = await check_text(kind, text, self.base(kind, ref, path))
        errors = sum(1 for p in problems if p.level == "error")
        warnings = len(problems) - errors
        if problems and not force:
            parts = [f"{errors} error{'s' if errors != 1 else ''}"] if errors else []
            if warnings:
                parts.append(f"{warnings} warning{'s' if warnings != 1 else ''}")
            return JSONResponse(
                {
                    "ok": False,
                    "confirm": True,
                    "message": f"Validation found {' and '.join(parts)}. Save anyway?",
                    "problems": [asdict(p) for p in problems],
                }
            )
        out = text.replace("\n", "\r\n") if crlf else text
        if out == current:
            return JSONResponse({"ok": True, "unchanged": True, "hash": text_hash(text)})
        with history.source("code"):
            write_text_atomic(path, out, backup=True)
        versions = history.FileHistory(path).versions()
        return JSONResponse(
            {
                "ok": True,
                "hash": text_hash(text),
                "version": versions[-1].label if versions else None,
                "versions": len(versions),
                "problems": [asdict(p) for p in problems],
            }
        )

    async def current_text(self, request: Request) -> Response:
        kind, ref, path = self.target(request)
        text = path.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")
        return JSONResponse({"text": text, "hash": text_hash(text)})

    # completion

    async def complete(self, request: Request) -> Response:
        form, text = await self.form_text(request)
        kind, ref, path = self.target(request)
        try:
            pos = int(str(form.get("pos") or len(text)))
        except ValueError:
            pos = len(text)
        ctx = yc.yaml_context(text, pos)
        out: dict[str, Any] = {"from": ctx.start, "to": ctx.end, "context": ctx.kind, "items": []}
        if ctx.kind == "none":
            return JSONResponse(out)
        nav = schema_nav(kind)
        items: list[dict[str, Any]] = []
        sp = yc.special(ctx, kind)
        if sp:
            items += await self._names(request, sp, ctx, kind, ref, path, text, out)
        if ctx.kind == "value" or (ctx.kind == "item" and not items):
            items += yc.value_items(nav, ctx)
        if ctx.kind in ("key", "item") and not (sp and sp[0] == "attribute"):
            keys = yc.key_items(nav, ctx)
            items += keys
        out["items"] = yc.rank(items, ctx.prefix)
        out["path"] = ctx.path_text()
        return JSONResponse(out)

    async def _names(
        self,
        request: Request,
        sp: tuple[str, str | None],
        ctx: yc.YamlContext,
        kind: str,
        ref: str,
        path: Path,
        text: str,
        out: dict[str, Any],
    ) -> list[dict[str, Any]]:
        what, entity = sp
        suffix = ": " if ctx.kind == "key" else ""
        if what == "table":
            return [
                {"text": n, "label": n, "detail": "table in this job", "kind": "table"}
                for n in yc.local_tables(ctx.root)
            ]
        if what == "profile":
            try:
                profiles = load_profiles()
            except ConfigError:
                profiles = {}
            return [
                {"text": n, "label": n, "detail": p.url or "", "kind": "profile"}
                for n, p in profiles.items()
            ]
        if what == "connection":
            try:
                conns = load_data_connections()
            except ConfigError:
                conns = {}
            return [
                {"text": n, "label": n, "detail": c.kind.value, "kind": "connection"}
                for n, c in conns.items()
            ]
        if what == "jobfile":
            base = path.parent
            res = []
            for e in await off_loop(self.ws.jobs, self.ws.project_of(ref)):
                if self.ws.is_draft(e.ref):
                    continue
                rel = Path(_relpath(self.ws.resolve(e.ref), base)).as_posix()
                res.append({"text": rel, "label": rel, "detail": e.name, "kind": "job"})
            return res
        pname = self.profile_name(request, text)
        if pname is None:
            out["note"] = "Connect an environment for table and column names."
            return []
        try:
            _, prof = self.ui.resolve(pname)
            qt = self.querytools()
            if what == "entity":
                rows = await qt.entity_rows(pname, prof)
                return [
                    {
                        "text": r[0],
                        "label": r[0],
                        "detail": r[2] or "",
                        "kind": "entity",
                        "type": "table",
                    }
                    for r in rows
                ]
            if what == "attribute" and entity:
                meta = await qt.entity_meta(pname, prof, entity)
                return [
                    {
                        "text": a.logical_name + suffix,
                        "label": a.logical_name,
                        "detail": a.display_name or "",
                        "kind": "attribute",
                        "type": a.attribute_type,
                    }
                    for a in meta.attributes.values()
                    if a.is_valid_for_create or a.is_valid_for_update or ctx.kind == "value"
                ]
        except Exception as e:
            from d365tool.ui.app import describe_error

            out["note"] = describe_error(e)
        return []

    # compiled

    async def compiled(self, request: Request) -> Response:
        _, text = await self.form_text(request)
        kind, ref, path = self.target(request)
        base = self.base(kind, ref, path)
        if not text:
            text = path.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")
        problems, model = await check_text(kind, text, base)
        items: list[CompiledItem] = []
        error = None
        if model is None:
            error = "; ".join(p.message for p in problems[:3]) or "The file does not parse."
        else:
            try:
                if kind == "job":
                    items = compiled_job(model, base, self.ws.root_for(ref))
                else:
                    items = compiled_flow(model, base, self.ws.root_for(ref), self.ws)
            except Exception as e:
                from d365tool.ui.app import describe_error

                error = describe_error(e)
        return self.ui.render(request, "_compiled.html", items=items, error=error, kind=kind)

    # history

    def history_ctx(
        self, request: Request, kind: str, ref: str, path: Path, **extra: Any
    ) -> dict[str, Any]:
        fh = history.FileHistory(path)
        versions = fh.versions()[::-1]
        cur = fh.current_hash()
        return {
            "kind": kind,
            "ref": ref,
            "versions": versions,
            "current_hash": cur,
            "outside": bool(versions) and cur is not None and versions[0].hash != cur,
            "q": self.query(kind, ref),
            "settings": history.load_settings(),
            **extra,
        }

    async def history_view(self, request: Request) -> Response:
        kind, ref, path = self.target(request)
        ctx = await off_loop(lambda: self.history_ctx(request, kind, ref, path))
        return self.ui.render(request, "_history.html", **ctx)

    async def diff_view(self, request: Request) -> Response:
        kind, ref, path = self.target(request)
        fh = history.FileHistory(path)
        a = request.query_params.get("a") or ""
        b = request.query_params.get("b") or "current"

        def load() -> tuple[Any, Any, list[Any]]:
            va = fh.get(a) if a else fh.previous()
            old = fh.text(va)
            vb = None if b == "current" else fh.get(b)
            new = fh.text(vb) if vb else fh.text("current")
            return va, vb, history.side_by_side(old, new)

        try:
            va, vb, rows = await off_loop(load)
        except history.HistoryError as e:
            return self.ui.render(request, "_error.html", message=str(e))
        return self.ui.render(
            request,
            "_diff.html",
            rows=rows,
            a=va,
            b=vb,
            kind=kind,
            ref=ref,
            q=self.query(kind, ref),
            adds=sum(1 for r in rows if r.kind in ("add", "change") and r.right_no),
            dels=sum(1 for r in rows if r.kind in ("del", "change") and r.left_no),
        )

    async def version_file(self, request: Request) -> Response:
        kind, ref, path = self.target(request)
        fh = history.FileHistory(path)
        try:
            v = fh.get(request.query_params.get("v") or "")
            data = await off_loop(fh.read, v)
        except history.HistoryError as e:
            raise HTTPException(404, str(e)) from e
        name = f"{path.stem}.{v.label}{path.suffix}"
        return Response(
            data,
            media_type="application/x-yaml; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    async def confirm_restore(self, request: Request) -> Response:
        kind, ref, path = self.target(request)
        v = request.query_params.get("v") or ""
        return self.ui.render(
            request,
            "_confirm.html",
            message=f"Restore {ref} to v{v.lstrip('v')}? The current content is kept as a version, "
            "so you can go back.",
            action=f"/jobs/history/restore?{self.query(kind, ref, v=v)}",
            label="Restore",
        )

    async def restore(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        kind, ref, path = self.target(request)
        try:
            history.restore(path, request.query_params.get("v") or "")
        except history.HistoryError as e:
            return self.ui.render(request, "_error.html", message=str(e))
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    async def tag(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        form = await request.form()
        kind, ref, path = self.target(request)
        error = None
        try:
            history.FileHistory(path).tag(
                request.query_params.get("v") or "",
                str(form.get("tag") or ""),
                str(form.get("note") or ""),
            )
        except history.HistoryError as e:
            error = str(e)
        return self.ui.render(
            request, "_history.html", **self.history_ctx(request, kind, ref, path, error=error)
        )

    async def keep(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        form = await request.form()
        kind, ref, path = self.target(request)
        s = history.load_settings()
        error = None
        try:
            s.keep = int(str(form.get("keep") or ""))
            if s.keep < 1:
                raise ValueError
            history.save_settings(s)
            history.FileHistory(path).prune(s.keep)
        except ValueError:
            error = "Keep at least 1 version."
        return self.ui.render(
            request,
            "_history.html",
            **self.history_ctx(request, kind, ref, path, error=error, kept=error is None),
        )

    # bundles

    async def bundle_files(self, request: Request) -> Response:
        """The export dialog's list of data files and docs it can add."""
        root = self.ws.project_root(self.designer.project_param(request))
        files = await off_loop(lambda: data_files(root), timeout=60)
        return self.ui.render(request, "_bundle_data.html", files=files)

    async def bundle_export(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        form = await request.form(max_fields=MAX_FILES + 50)
        version = str(form.get("version") or "").strip()
        name = str(form.get("name") or "").strip() or None
        # Ticked paths, taken literally (a path may hold glob characters).
        data = [glob.escape(str(v)) for v in form.getlist("data") if str(v).strip()]
        try:
            root = self.ws.project_root(self.designer.project_param(request))
            res = await off_loop(
                lambda: export_bundle(root, version, name=name, data=data), timeout=600
            )
        except BundleError as e:
            return await self.designer.workspace(request, error=f"Bundle: {e}")
        headers = {"Content-Disposition": f'attachment; filename="{bundle_name(res.manifest)}"'}
        if res.skipped:
            headers["X-Bundle-Skipped"] = str(len(res.skipped))
        return Response(res.data, media_type="application/zip", headers=headers)

    async def bundle_import(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        form = await request.form()
        f = form.get("file")
        if not isinstance(f, UploadFile) or not f.filename:
            return self.ui.render(
                request, "_error.html", message="Choose a bundle (.zip) to import."
            )
        data = await f.read(MAX_BUNDLE + 1)
        if len(data) > MAX_BUNDLE:
            return self.ui.render(
                request,
                "_error.html",
                message=f"The bundle is larger than {size_text(MAX_TOTAL_BYTES)}.",
            )
        dry = str(form.get("dry") or "") == "1"
        overwrite = str(form.get("overwrite_data") or "") == "1"
        try:
            root = self.ws.project_root(self.designer.project_param(request))
            res = await off_loop(
                lambda: import_bundle(data, root, dry_run=dry, overwrite_data=overwrite),
                timeout=600,
            )
        except BundleError as e:
            return self.ui.render(request, "_error.html", message=str(e))
        return self.ui.render(request, "_bundle_result.html", res=res)


def tag_routes(
    routes: list[Route], source: str, by_prefix: dict[str, str] | None = None
) -> list[Route]:
    """The routes with every save they make recorded as coming from `source` (or from the
    source of the first matching path prefix in `by_prefix`)."""
    out = []
    for r in routes:
        src = next((s for p, s in (by_prefix or {}).items() if r.path.startswith(p)), source)
        out.append(Route(r.path, _tagged(r.endpoint, src), methods=r.methods, name=r.name))
    return out


def _tagged(endpoint: Any, src: str) -> Any:
    async def wrapper(request: Request) -> Response:
        with history.source(src):
            return await endpoint(request)

    wrapper.__name__ = getattr(endpoint, "__name__", "endpoint")
    wrapper.__doc__ = getattr(endpoint, "__doc__", None)
    return wrapper


def _relpath(p: Path, base: Path) -> str:
    import os

    return os.path.relpath(p.resolve(), base.resolve())
