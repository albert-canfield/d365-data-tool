"""The control-flow designer: canvas, palette, task inspector, precedence and event-handler
editing, params x environments, and runs (with debugging) started from the page.

Flow files are edited with the same ruamel round trip as jobs (comments and key order
kept); every save validates the whole flow first. Task paths in URLs are the flow paths
without loop indexes (`load_all/each_file/import`, `on_error/alert`, `a/on_error/b`).
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from markupsafe import Markup
from pydantic import ValidationError
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from d365tool.config import (
    DATABASE_KINDS,
    STORAGE_KINDS,
    ConfigError,
    load_data_connections,
    load_profiles,
)
from d365tool.jobs.flow_expr import FlowExpressionError, compile_check
from d365tool.jobs.flow_models import (
    HANDLERS,
    SYSTEM_VARS,
    TASK_LABELS,
    TASK_MODELS,
    VAR_NAME_RE,
    VAR_TYPES,
    Flow,
)
from d365tool.jobs.flow_validate import (
    connection_kinds,
    read_only_connection_names,
    validate_flow,
)
from d365tool.jobs.io import (
    JobDocument,
    _yaml,
    append_item,
    merge_into,
    to_plain,
    to_yaml_value,
    write_text_atomic,
    yaml_load,
)
from d365tool.jobs.reviewed import file_hash
from d365tool.jobs.runstats import RunStats
from d365tool.jobs.validate import Finding
from d365tool.oscompat import is_dataless, request_download
from d365tool.ui import flowdag, safesteps
from d365tool.ui.cloud import ensure_editable, off_loop
from d365tool.ui.forms import FormErrors, describe, parse
from d365tool.ui.runview import flow_files, review_context
from d365tool.ui.tasks import LOG_LINES, control_state, stats_view, tee_events
from d365tool.ui.workspace import JOB_SUFFIXES, PathError

if TYPE_CHECKING:
    from d365tool.ui.app import UI
    from d365tool.ui.designer import Designer

SKIP = {"name", "type", "after", "after_mode", "tasks", "then", "else", *HANDLERS, "todo"}
log = logging.getLogger("d365tool.ui")
PALETTE: list[tuple[str, list[str]]] = [
    ("Tasks", ["job", "process", "script", "sql", "http"]),
    ("Containers", ["sequence", "foreach", "for", "if", "parallel"]),
    ("Files and mail", ["file", "mail", "wait"]),
    ("Variables", ["set", "fail", "succeed"]),
]
TYPE_HINT = {
    "job": "Run a job file with vars",
    "sequence": "Group tasks",
    "foreach": "Loop over files, rows, a list or a range",
    "for": "Loop while a condition holds",
    "if": "Branch on a condition",
    "parallel": "Run tasks at the same time",
    "file": "Copy, move, delete, zip, unzip",
    "mail": "Send an email (SMTP)",
    "process": "Run a program",
    "sql": "Run SQL on a database",
    "http": "Call a web API",
    "set": "Set a variable",
    "wait": "Wait, or wait for a file",
    "script": "Python code (local)",
    "fail": "Stop with an error",
    "succeed": "End the flow here",
}
EXPR_FIELDS = ("condition", "expression")
CONN_KINDS: dict[str, frozenset[str]] = {
    "file": STORAGE_KINDS,
    "wait": STORAGE_KINDS,
    "mail": frozenset({"smtp"}),
    "sql": frozenset({"sqlserver", *DATABASE_KINDS}),
    "http": frozenset({"http", "oauth"}),
    "foreach": frozenset({*STORAGE_KINDS, "sqlserver", *DATABASE_KINDS}),
}
FLOW_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,99}$")
ENV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class FlowDocument(JobDocument):
    """A flow file opened for editing (ruamel round trip), validated as a flow."""

    def flow(self) -> Flow:
        from d365tool.jobs.flow_runner import load_flow

        return load_flow(self.text())

    def save(self, path: Path | None = None, *, backup: bool = True) -> Flow:  # type: ignore[override]
        target = path or self.path
        if target is None:
            raise ValueError("no path to save to")
        text = self.text()
        flow = FlowDocument(text).flow()
        write_text_atomic(target, text, backup=backup)
        self.path = target
        self.original = text
        return flow


@dataclass
class OpenFlow:
    ref: str
    path: Path
    doc: FlowDocument
    data: dict[str, Any]
    flow: Flow | None
    errors: list[str] = field(default_factory=list)


def validation_messages(e: Exception) -> list[str]:
    if isinstance(e, ValidationError):
        return [
            f"{'.'.join(str(x) for x in err['loc'] if not str(x).endswith('Task'))}: {err['msg']}"
            for err in e.errors()
        ]
    return [str(e)]


# Locating tasks in the tree


def _lists_of(node: Any) -> list[Any]:
    if not isinstance(node, dict):
        return []
    if node.get("type") == "if":
        return [node.get("then"), node.get("else")]
    return [node.get("tasks")]


def locate(root: Any, path: str) -> tuple[Any, int, Any] | None:
    """(list, index, task mapping) of the task at `path` (works on ruamel and plain data)."""
    segs = [s for s in path.split("/") if s]
    lists: list[Any] = [root.get("tasks")]
    found: tuple[Any, int, Any] | None = None
    i = 0
    if segs and segs[0] in HANDLERS:
        lists = [root.get(segs[0])]
        i = 1
    while i < len(segs):
        seg = segs[i]
        if seg in HANDLERS and found is not None:
            lists = [found[2].get(seg)]
            i += 1
            continue
        found = None
        for lst in lists:
            if not isinstance(lst, list):
                continue
            for j, t in enumerate(lst):
                if isinstance(t, dict) and str(t.get("name")) == seg:
                    found = (lst, j, t)
                    break
            if found:
                break
        if found is None:
            return None
        lists = _lists_of(found[2])
        i += 1
    return found


def parent_path(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def scope_names(data: dict[str, Any], path: str) -> set[str]:
    """Variable names visible to the task at `path` (params, vars, built-ins, loop vars)."""
    names = set(SYSTEM_VARS)
    for k in ("params", "vars"):
        if isinstance(data.get(k), dict):
            names |= set(data[k])
    segs = [s for s in path.split("/") if s]
    for n in range(1, len(segs)):
        hit = locate(data, "/".join(segs[:n]))
        if hit and hit[2].get("type") == "foreach":
            names.add(str(hit[2].get("as") or "item"))
    return names


# Background runs


@dataclass
class FlowTask:
    id: str
    ref: str
    flow_name: str
    profile: str | None
    dry_run: bool
    env: str | None
    status: str = "running"  # running / done / error
    run_id: int | str | None = None
    report: Any = None
    error: str | None = None
    events: list[str] = field(default_factory=list)
    started: float = field(default_factory=time.time)
    thread: threading.Thread | None = None
    stats: RunStats = field(default_factory=RunStats)
    # Why a run asked for is a dry run ("read_only": an environment it writes to is).
    reason: str | None = None

    @property
    def done(self) -> bool:
        return self.status != "running"

    def event(self, msg: str) -> None:
        self.events.append(msg)
        del self.events[:-400]

    def wait(self, timeout: float = 30) -> None:
        if self.thread is not None:
            self.thread.join(timeout)


class FlowTasks:
    def __init__(self) -> None:
        self._tasks: dict[str, FlowTask] = {}
        self._lock = threading.Lock()

    def get(self, task_id: str) -> FlowTask | None:
        return self._tasks.get(task_id)

    def latest_for(self, ref: str) -> FlowTask | None:
        ts = [t for t in self._tasks.values() if t.ref == ref]
        return max(ts, key=lambda t: t.started) if ts else None

    def running(self) -> list[FlowTask]:
        return [t for t in self._tasks.values() if not t.done]

    def latest_review(self, ref: str, profile: str | None) -> FlowTask | None:
        """The latest finished dry run of the flow on `profile` that made a review workbook."""
        ts = [
            t
            for t in self._tasks.values()
            if t.ref == ref
            and t.done
            and t.dry_run
            and t.profile == profile
            and isinstance(t.run_id, int)
            and getattr(t.report, "review_file", None)
        ]
        return max(ts, key=lambda t: t.started) if ts else None

    def start(
        self, ref: str, flow: Flow, work: Callable[[FlowTask], Any], *, profile: str | None,
        dry_run: bool, env: str | None, reason: str | None = None,
    ) -> FlowTask:  # fmt: skip
        with self._lock:
            busy = next((t for t in self._tasks.values() if t.ref == ref and not t.done), None)
            if busy is not None:
                return busy
            task = FlowTask(secrets.token_hex(8), ref, flow.flow, profile, dry_run, env)
            task.reason = reason
            self._tasks[task.id] = task
            done = sorted((t for t in self._tasks.values() if t.done), key=lambda t: t.started)
            for old in done[: max(0, len(self._tasks) - 50)]:
                self._tasks.pop(old.id, None)

        def target() -> None:
            try:
                task.report = asyncio.run(work(task))
                task.status = "done"
            except BaseException as e:  # noqa: BLE001 - shown on the page
                log.warning("flow run of %s failed", ref, exc_info=e)
                task.error = f"{type(e).__name__}: {e}" if not str(e) else str(e)
                task.status = "error"

        task.thread = threading.Thread(target=target, name=f"flow-{task.id}", daemon=True)
        task.thread.start()
        return task


# The designer


class FlowDesigner:
    def __init__(self, ui: UI, designer: Designer):
        self.ui = ui
        self.designer = designer
        self.ws = designer.ws
        self.tasks = FlowTasks()

    def routes(self) -> list[Route]:
        from d365tool.ui.codeview import tag_routes

        return tag_routes(self._routes(), "designer")

    def _routes(self) -> list[Route]:
        return [
            Route("/flows/new", self.new_flow, methods=["POST"]),
            Route("/flows/edit", self.edit),
            Route("/flows/node", self.save_node, methods=["POST"]),
            Route("/flows/add", self.add, methods=["POST"]),
            Route("/flows/confirm-remove", self.confirm_remove),
            Route("/flows/remove", self.remove, methods=["POST"]),
            Route("/flows/move", self.move, methods=["POST"]),
            Route("/flows/settings", self.save_settings, methods=["POST"]),
            Route("/flows/params", self.save_params, methods=["POST"]),
            Route("/flows/validate", self.validate, methods=["POST"]),
            Route("/flows/steps", self.steps),
            Route("/flows/expr/check", self.expr_check, methods=["POST"]),
            Route("/flows/script/compile", self.script_compile, methods=["POST"]),
            Route("/flows/run", self.run, methods=["POST"]),
            Route("/flows/task/{task_id}", self.task),
            Route("/flows/task/{task_id}/stats", self.task_stats),
            Route("/flows/task/{task_id}/log", self.task_log),
            Route("/flows/yaml", self.yaml_view),
        ]

    async def script_compile(self, request: Request) -> Response:
        from d365tool.ui import scriptpanel

        return await scriptpanel.compile_task(self, request)

    # plumbing

    def ref(self, request: Request) -> str:
        ref = request.query_params.get("flow", "")
        try:
            self.ws.resolve(ref)
        except PathError as e:
            raise HTTPException(400, str(e)) from e
        return ref

    def open(self, ref: str) -> OpenFlow:
        path = self.ws.resolve(ref)
        if not path.is_file():
            raise HTTPException(404, f"No flow {ref}")
        ensure_editable(path)
        try:
            doc = FlowDocument.open(path)
        except Exception as e:
            raise HTTPException(400, f"{ref}: not valid YAML: {e}") from e
        op = OpenFlow(ref, path, doc, doc.plain(), None)
        try:
            op.flow = doc.flow()
        except (ValidationError, ValueError) as e:
            op.errors = validation_messages(e)
        return op

    async def form(self, request: Request) -> FormData:
        await self.ui.check_csrf(request)
        return await request.form()

    def url(self, path: str, **params: Any) -> str:
        return self.designer.url(path, **params)

    def profile(self, request: Request, op: OpenFlow | None = None) -> str | None:
        try:
            profiles = load_profiles()
        except ConfigError:
            return None
        name = request.query_params.get("profile") or None
        fp = (op.data.get("profile") if op else None) or None
        if not name and isinstance(fp, str) and fp in profiles:
            name = fp
        try:
            return self.ui.resolve(name)[0]
        except ConfigError:
            return None

    def findings(self, op: OpenFlow, deep: bool = False) -> list[Finding]:
        if op.flow is None:
            return [Finding(level="error", where="flow", message=m) for m in op.errors]
        return validate_flow(
            op.flow,
            base_dir=op.path.parent,
            connections=connection_kinds() if deep else None,
            load_job=_load_job if deep else None,
            read_only=read_only_connection_names(),
        )

    def notes(self, findings: list[Finding]) -> tuple[dict[str, tuple[list[str], list[str]]],
                                                      list[Finding]]:  # fmt: skip
        out: dict[str, tuple[list[str], list[str]]] = {}
        loose: list[Finding] = []
        for f in findings:
            where = f.where
            if where in ("flow",) or where.startswith("vars.") or f.level == "info":
                loose.append(f)
                continue
            errs, warns = out.setdefault(where, ([], []))
            (errs if f.level == "error" else warns).append(f.message)
        return out, loose

    def diagram(self, op: OpenFlow, selected: str | None, findings: list[Finding] | None = None
                ) -> Markup:  # fmt: skip
        notes, _ = self.notes(findings if findings is not None else self.findings(op))
        g = flowdag.build(op.data, notes, local=local_job_tasks(op.flow, op.path.parent))
        href = self.url("/flows/edit", flow=op.ref) + "&node="
        return flowdag.render(g, href, selected)

    def handler_diagrams(self, op: OpenFlow, selected: str | None) -> list[dict[str, Any]]:
        """Flow-level handler lists drawn as small diagrams, plus task-level handler lists."""
        href = self.url("/flows/edit", flow=op.ref) + "&node="
        out = []
        for h in HANDLERS:
            items = op.data.get(h) if isinstance(op.data.get(h), list) else []
            svg = None
            if items:
                g = flowdag.build(op.data, key=h, prefix=f"{h}/")
                svg = flowdag.render(g, href, selected)
            out.append({"key": h, "count": len(items), "svg": svg, "owner": ""})
        if op.flow is not None:
            from d365tool.jobs.flow_models import walk

            for path, t in walk(op.flow.tasks):
                for h in HANDLERS:
                    kids = getattr(t, h)
                    if kids:
                        out.append(
                            {
                                "key": h,
                                "owner": path,
                                "count": len(kids),
                                "tasks": [f"{path}/{h}/{k.name}" for k in kids],
                                "svg": None,
                            }
                        )
        return out

    # pages

    async def new_flow(self, request: Request) -> Response:
        form = await self.form(request)
        name = str(form.get("name") or "").strip()
        if not FLOW_NAME_RE.match(name):
            return await self.designer.workspace(
                request, error="Flow name: 1-100 letters, digits, spaces, '.', '_' or '-'."
            )
        stem = re.sub(r"\s+", "-", name)
        try:
            ref, _ = self.designer.new_file_ref(request, f"{stem}.flow.yaml")
            path = self.ws.resolve(ref)
        except PathError as e:
            return await self.designer.workspace(request, error=str(e))
        if path.exists():
            return await self.designer.workspace(request, error=f"{ref} already exists")
        data: dict[str, Any] = {"flow": name}
        prof = self.profile(request)
        if prof:
            data["profile"] = prof
        data |= {"vars": {}, "tasks": []}
        doc = FlowDocument("", None)
        merge_into(doc.doc, data)
        doc.save(path, backup=False)
        return self.designer.redirect(request, self.url("/flows/edit", flow=self.ws.ref(path)))

    async def edit(self, request: Request) -> Response:
        ref = self.ref(request)
        try:
            op = self.open(ref)
        except HTTPException as e:
            # A file that is not valid YAML can still be fixed in the Code view.
            if e.status_code == 400 and not request.headers.get("hx-request"):
                return RedirectResponse(self.url("/flows/code", flow=ref), status_code=303)
            raise
        node = request.query_params.get("node") or None
        if request.query_params.get("panel") and request.headers.get("hx-request"):
            return self.panel(request, op, node or "flow")
        findings = self.findings(op)
        notes, loose = self.notes(findings)
        del notes
        conn_ro = read_only_tasks(op.flow)
        prof = self.profile(request, op)
        envs = self.ws.environments(ref)
        try:
            guide = await off_loop(self.flow_guide, op, prof)
        except Exception:  # noqa: BLE001 - the page works without the step guide
            guide = None
        return self.ui.render(
            request,
            "flow_designer.html",
            guide=guide,
            mode="page",
            op=op,
            ref=ref,
            svg=self.diagram(op, node, findings),
            handlers=self.handler_diagrams(op, node),
            loose=loose,
            problems=[f for f in findings if f.level == "error"],
            panel=await off_loop(self.panel_ctx, request, op, node or "flow"),
            profile=prof,
            envs=envs,
            env=request.query_params.get("env") or (envs[0] if len(envs) == 1 else ""),
            palette=[
                (g, [(t, TASK_LABELS[t], TYPE_HINT[t], flowdag.TYPE_ICON[t]) for t in ts])
                for g, ts in PALETTE
            ],  # fmt: skip
            task=self.tasks.latest_for(ref),
            todos=[t for t in op.data.get("todo") or [] if isinstance(t, dict)],
            conn_ro=conn_ro,
        )

    # inspector

    def conns(self, typ: str) -> list[tuple[str, str]]:
        allowed = CONN_KINDS.get(typ)
        if not allowed:
            return []
        try:
            all_ = load_data_connections()
        except ConfigError:
            return []
        return [(n, c.kind.value) for n, c in all_.items() if c.kind.value in allowed]

    def panel_ctx(
        self,
        request: Request,
        op: OpenFlow,
        node: str | None,
        *,
        raw: dict[str, Any] | None = None,
        errors: list[str] | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        node = node or "flow"
        base: dict[str, Any] = {
            "ref": op.ref,
            "node": node,
            "errors": errors or [],
            "message": message,
            "flow_name": op.data.get("flow") or op.ref,
        }
        if node == "flow":
            data = raw if raw is not None else op.data
            skip = {"flow", "tasks", "params", "vars", "origin", "todo", *HANDLERS}
            base.update(
                kind="flow",
                title="Flow settings",
                fields=describe(Flow, data, prefix="f.", skip=skip),
                params=self.params_view(op),
                var_types=VAR_TYPES,
            )
            return base
        hit = locate(op.data, node)
        if hit is None:
            base.update(kind="missing", title=node, fields=[])
            base["errors"] = [*base["errors"], f"No task at {node} (it was renamed or removed)."]
            return base
        lst, idx, task = hit
        data = raw if raw is not None else task
        typ = str(data.get("type") or "?")
        model = TASK_MODELS.get(typ)
        siblings = [str(t.get("name")) for t in lst if isinstance(t, dict)]
        after = data.get("after")
        mode = "previous" if after is None else ("start" if after == [] else "custom")
        rows = []
        for c in after if isinstance(after, list) else ([after] if after else []):
            if isinstance(c, str):
                n, _, on = c.partition(":")
                rows.append({"task": n, "on": on or "success", "when": ""})
            elif isinstance(c, dict):
                rows.append(
                    {
                        "task": c.get("task", ""),
                        "on": c.get("on", "success"),
                        "when": c.get("when") or "",
                    }  # fmt: skip
                )
        in_handler = any(f"/{h}/" in f"/{node}" for h in HANDLERS)
        base.update(
            kind="task",
            type=typ,
            type_label=TASK_LABELS.get(typ, typ),
            title=str(data.get("name") or node),
            name=str(data.get("name") or ""),
            fields=describe(model, data, prefix="f.", skip=SKIP) if model else [],
            script_lang=str(data.get("language") or "python"),
            script_templates=_task_templates() if typ == "script" else None,
            siblings=[s for s in siblings if s != str(task.get("name"))],
            previous=siblings[idx - 1] if idx > 0 else None,
            index=idx,
            count=len(siblings),
            after_mode=mode,
            after_rows=rows or [{"task": "", "on": "success", "when": ""}],
            after_logic=data.get("after_mode") or "all",
            container=typ in ("sequence", "foreach", "for", "if", "parallel"),
            handlers={
                h: [str(k.get("name")) for k in data.get(h) or [] if isinstance(k, dict)]
                for h in HANDLERS
            },  # fmt: skip
            in_handler=in_handler,
            todos=[t for t in data.get("todo") or [] if isinstance(t, dict)],
            conns=self.conns(typ),
            loc_keys=("path", "to", "until_file", "files")
            if typ in ("file", "wait", "foreach")
            else ("attach",)
            if typ == "mail"
            else (),
            scope=sorted(scope_names(op.data, node)),
            jobs=self.job_refs(op) if typ == "job" else [],
            expr_fields=[f for f in EXPR_FIELDS if model and f in model.model_fields],
        )
        return base

    def job_refs(self, op: OpenFlow) -> list[str]:
        base = op.path.parent
        out = []
        for e in self.ws.jobs(self.ws.project_of(op.ref)):
            try:
                p = self.ws.resolve(e.ref)
                out.append(Path(_relpath(p, base)).as_posix())
            except (PathError, ValueError):
                continue
        return out

    def params_view(self, op: OpenFlow) -> dict[str, Any]:
        envs = self.ws.environments(op.ref)
        flow_name = str(op.data.get("flow") or "")
        values: dict[str, dict[str, Any]] = {}
        for env in envs:
            data = self.env_data(env, op.ref)
            vals = dict(data.get("params") or {})
            vals.update(((data.get("flows") or {}).get(flow_name)) or {})
            values[env] = vals

        def rows(key: str) -> list[dict[str, Any]]:
            out = []
            for k, v in (op.data.get(key) or {}).items():
                spec = v if isinstance(v, dict) and set(v) <= {
                    "type", "default", "description", "required"} else {"default": v}  # fmt: skip
                out.append(
                    {
                        "name": k,
                        "type": spec.get("type") or "any",
                        "default": "" if spec.get("default") is None else _yamlish(spec["default"]),
                        "description": spec.get("description") or "",
                        "required": bool(spec.get("required")),
                        "envs": {
                            e: _yamlish(values[e][k]) if k in values[e] else "" for e in envs
                        },  # fmt: skip
                    }
                )
            return out

        return {"envs": envs, "params": rows("params"), "vars": rows("vars")}

    def env_path(self, env: str, ref: str | None = None) -> Path:
        if not ENV_RE.match(env):
            raise PathError("environment names use letters, digits, '.', '_' and '-'")
        return self.ws.resolve(self.ws.env_ref(env, ref))

    def env_data(self, env: str, ref: str | None = None) -> dict[str, Any]:
        try:
            p = self.env_path(env, ref)
            if is_dataless(p):
                request_download(p)
                return {}
            data = yaml_load(p.read_text(encoding="utf-8")) if p.is_file() else {}
        except (PathError, OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def panel(
        self, request: Request, op: OpenFlow, node: str, *, oob: bool = False, **kw: Any
    ) -> Response:
        ctx = self.panel_ctx(request, op, node, **kw)
        return self.ui.render(
            request,
            "_flow_panel.html",
            p=ctx,
            profile=self.profile(request, op),
            oob_svg=self.diagram(op, node) if oob else None,
            oob_handlers=self.handler_diagrams(op, node) if oob else None,
        )

    # saving

    async def save_node(self, request: Request) -> Response:
        form = await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        node = request.query_params.get("node", "flow")
        doc = op.doc
        if node == "flow":
            return await self._save_flow(request, op, form)
        hit = locate(doc.doc, node)
        if hit is None:
            raise HTTPException(404, f"No task {node}")
        lst, idx, target = hit
        plain = to_plain(target)
        typ = str(plain.get("type") or "")
        model = TASK_MODELS.get(typ)
        if model is None:
            raise HTTPException(400, f"Unknown task type {typ!r}")
        new_node = node
        try:
            vals, managed = parse(model, form, plain, prefix="f.", skip=SKIP)
            aliases = {i.alias or a for a, i in model.model_fields.items()}
            remove = [
                k for k in target if k not in vals and k in managed or k not in aliases
                and k not in SKIP and k != "type"
            ]  # fmt: skip
            merge_into(target, vals, remove=remove)
            self._precedence(form, target, lst)
            new_name = str(form.get("name") or plain.get("name") or "").strip()
            if new_name and new_name != plain.get("name"):
                rename_task(lst, str(plain.get("name")), new_name)
                new_node = f"{parent_path(node)}/{new_name}".lstrip("/")
            doc.save()
        except FormErrors as e:
            return self.panel(request, op, node, errors=e.errors)
        except (ValidationError, ValueError) as e:
            return self.panel(
                request, op, node, raw=to_plain(target), errors=validation_messages(e)
            )
        return self.panel(request, self.open(ref), new_node, oob=True, message="Saved.")

    def _precedence(self, form: FormData, target: CommentedMap, lst: Any) -> None:
        if "after_kind" not in form:
            return
        kind = str(form.get("after_kind"))
        names = {str(t.get("name")) for t in lst if isinstance(t, dict)}
        if kind == "previous":
            target.pop("after", None)
            target.pop("after_mode", None)
            return
        if kind == "start":
            merge_into(target, {"after": []})
            target.pop("after_mode", None)
            return
        rows = []
        tasks = form.getlist("after_task")
        ons = form.getlist("after_on")
        whens = form.getlist("after_when")
        for i, t in enumerate(tasks):
            t = str(t).strip()
            if not t:
                continue
            if t not in names or t == str(target.get("name")):
                raise FormErrors([f"after: '{t}' is not another task in this list"])
            on = str(ons[i] if i < len(ons) else "success")
            if on not in ("success", "failure", "completion"):
                raise FormErrors([f"after: unknown outcome {on!r}"])
            when = str(whens[i] if i < len(whens) else "").strip()
            row: dict[str, Any] = {"task": t}
            if on != "success":
                row["on"] = on
            if when:
                row["when"] = when
            rows.append(row)
        if not rows:
            raise FormErrors(["after: pick at least one task, or choose another option"])
        target["after"] = to_yaml_value(rows)
        logic = str(form.get("after_mode") or "all")
        if logic == "any":
            merge_into(target, {"after_mode": "any"})
        else:
            target.pop("after_mode", None)

    async def _save_flow(self, request: Request, op: OpenFlow, form: FormData) -> Response:
        skip = {"flow", "tasks", "params", "vars", "origin", "todo", *HANDLERS}
        try:
            vals, managed = parse(Flow, form, op.data, prefix="f.", skip=skip)
            name = str(form.get("name") or op.data.get("flow") or "").strip()
            if not FLOW_NAME_RE.match(name):
                raise FormErrors(["Flow name: letters, digits, spaces, '.', '_' or '-'"])
            vals = {"flow": name, **vals}
            remove = [k for k in managed if k not in vals]
            merge_into(op.doc.doc, vals, remove=remove)
            op.doc.save()
        except FormErrors as e:
            return self.panel(request, op, "flow", errors=e.errors)
        except (ValidationError, ValueError) as e:
            return self.panel(request, op, "flow", errors=validation_messages(e))
        return self.panel(request, self.open(op.ref), "flow", oob=True, message="Saved.")

    async def save_settings(self, request: Request) -> Response:
        form = await self.form(request)
        return await self._save_flow(request, self.open(self.ref(request)), form)

    async def save_params(self, request: Request) -> Response:
        """The params / vars tables and each environment's param values."""
        form = await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        flow_name = str(op.data.get("flow") or "")
        envs = list(self.ws.environments(ref))
        new_env = str(form.get("new_env") or "").strip()
        errors: list[str] = []
        if new_env:
            if not ENV_RE.match(new_env):
                errors.append("Environment names use letters, digits, '.', '_' and '-'.")
            elif new_env not in envs:
                envs.append(new_env)
        env_values: dict[str, dict[str, Any]] = {e: {} for e in envs}
        try:
            for key in ("params", "vars"):
                out: dict[str, Any] = {}
                names = form.getlist(f"{key}.name")
                types = form.getlist(f"{key}.type")
                defaults = form.getlist(f"{key}.default")
                descs = form.getlist(f"{key}.description")
                req = set(form.getlist(f"{key}.required"))
                for i, n in enumerate(names):
                    n = str(n).strip()
                    if not n:
                        continue
                    if not VAR_NAME_RE.match(n) or n in SYSTEM_VARS:
                        raise FormErrors([f"{key}: '{n}' is not a usable variable name"])
                    if n in out:
                        raise FormErrors([f"{key}: '{n}' is listed twice"])
                    typ = str(types[i] if i < len(types) else "any")
                    spec: dict[str, Any] = {}
                    if typ != "any":
                        spec["type"] = typ
                    d = str(defaults[i] if i < len(defaults) else "").strip()
                    if d:
                        spec["default"] = _parse_scalar(d)
                    desc = str(descs[i] if i < len(descs) else "").strip()
                    if desc:
                        spec["description"] = desc
                    if key == "params" and str(i) in req:
                        spec["required"] = True
                    out[n] = spec
                    if key == "params":
                        for e in envs:
                            v = str(form.get(f"env.{e}.{i}") or "").strip()
                            if v:
                                env_values[e][n] = _parse_scalar(v)
                if out or key in op.doc.doc:
                    op.doc.doc[key] = to_yaml_value(out)
            if errors:
                raise FormErrors(errors)
            op.doc.save()
            for e in envs:
                managed = set(_names(form, "params"))
                self._write_env(e, flow_name, env_values[e], managed, ref)
        except FormErrors as e:
            return self.panel(request, op, "flow", errors=e.errors)
        except (ValidationError, ValueError, PathError, OSError) as e:
            return self.panel(request, op, "flow", errors=validation_messages(e))
        return self.panel(request, self.open(ref), "flow", oob=True, message="Saved.")

    def _write_env(
        self,
        env: str,
        flow: str,
        values: dict[str, Any],
        managed: set[str],
        ref: str | None = None,
    ) -> None:
        """Param values into `environments/<env>.yaml` (round trip; a flow-specific override
        under `flows:` is updated in place when there is one)."""
        path = self.env_path(env, ref)
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        y = _yaml(text)
        doc = y.load(text) if text.strip() else CommentedMap()
        if not isinstance(doc, CommentedMap):
            doc = CommentedMap()
        params = doc.get("params")
        if not isinstance(params, CommentedMap):
            params = CommentedMap()
        flows = doc.get("flows") if isinstance(doc.get("flows"), CommentedMap) else None
        own = flows.get(flow) if flows is not None and isinstance(flows.get(flow), dict) else None
        changed = False
        for k in managed:
            target = own if own is not None and k in own else params
            if k in values:
                if target.get(k) != values[k]:
                    target[k] = to_yaml_value(values[k])
                    changed = True
            elif k in target:
                del target[k]
                changed = True
        if not changed and path.is_file():
            return
        if params or "params" in doc:
            doc["params"] = params
        import io

        buf = io.StringIO()
        y.dump(doc, buf)
        write_text_atomic(path, buf.getvalue(), backup=path.is_file())

    # adding, moving and removing tasks

    async def add(self, request: Request) -> Response:
        await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        qp = request.query_params
        typ = qp.get("type", "")
        if typ not in TASK_MODELS:
            raise HTTPException(400, f"Unknown task type {typ!r}")
        at = qp.get("node") or ""
        into = qp.get("into") or ""  # tasks / then / else / on_error / on_success / on_finish
        doc = op.doc.doc
        lst: Any
        after_name: str | None = None
        prefix = ""
        if into in HANDLERS and not at:
            lst, prefix = _seq(doc, into), f"{into}/"
        elif at and at != "flow":
            hit = locate(doc, at)
            if hit is None:
                raise HTTPException(404, f"No task {at}")
            hl, hi, ht = hit
            if into in ("tasks", "then", "else", *HANDLERS):
                key = into if into != "tasks" or ht.get("type") != "if" else "then"
                lst, prefix = _seq(ht, key), f"{at}/" + (f"{key}/" if key in HANDLERS else "")
            elif ht.get("type") in ("sequence", "foreach", "for", "parallel") and not into:
                lst, prefix = _seq(ht, "tasks"), f"{at}/"
            else:
                lst, prefix, after_name = hl, f"{parent_path(at)}/".lstrip("/"), str(ht["name"])
                if prefix == "/":
                    prefix = ""
        else:
            lst, prefix = _seq(doc, "tasks"), ""
        taken = _all_names(doc)
        name = _unique(typ, taken)
        item = {"name": name, "type": typ, **self.defaults(typ, op)}
        if after_name is not None:
            pos = next(i for i, t in enumerate(lst) if str(t.get("name")) == after_name) + 1
            lst.insert(pos, to_yaml_value(item))
        else:
            append_item(lst, item)
        try:
            op.doc.save()
        except (ValidationError, ValueError) as e:
            return self.ui.render(request, "_error.html", message="; ".join(validation_messages(e)))
        new = f"{prefix}{name}".replace("//", "/")
        return self.designer.redirect(request, self.url("/flows/edit", flow=ref, node=new))

    def defaults(self, typ: str, op: OpenFlow) -> dict[str, Any]:
        jobs = self.job_refs(op)
        vars_ = list((op.data.get("vars") or {}).keys())
        return {
            "job": {"job": jobs[0] if jobs else "contacts.yaml"},
            "sequence": {"tasks": []},
            "parallel": {"tasks": []},
            "foreach": {"over": {"files": "in/*.csv"}, "as": "file", "tasks": []},
            "for": {"condition": "1 = 0", "tasks": []},
            "if": {"condition": "1 = 1", "then": [], "else": []},
            "file": {"action": "copy", "path": "in/*.csv", "to": "archive/"},
            "mail": {"connection": "", "to": "ops@contoso.com", "subject": "Flow {flow_name}"},
            "process": {"command": "echo", "args": ["hello"]},
            "sql": {"connection": "", "query": "SELECT 1"},
            "http": {"url": "https://contoso.example/api/health"},
            "set": {"var": vars_[0] if vars_ else "x", "value": ""},
            "wait": {"seconds": 5},
            "script": {"code": "def process(rows, ctx):\n    return {}\n"},
            "fail": {"message": "stopped by the flow"},
            "succeed": {},
        }[typ]

    async def confirm_remove(self, request: Request) -> Response:
        ref = self.ref(request)
        node = request.query_params.get("node", "")
        return self.ui.render(
            request,
            "_confirm.html",
            message=f"Remove task {node} (and everything inside it)?",
            action=self.url("/flows/remove", flow=ref, node=node),
            label="Remove",
        )

    async def remove(self, request: Request) -> Response:
        await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        node = request.query_params.get("node", "")
        hit = locate(op.doc.doc, node)
        if hit is None:
            raise HTTPException(404, f"No task {node}")
        lst, idx, task = hit
        name = str(task.get("name"))
        del lst[idx]
        for t in lst:
            _drop_after(t, name)
        try:
            op.doc.save()
        except (ValidationError, ValueError) as e:
            return self.ui.render(request, "_error.html", message="; ".join(validation_messages(e)))
        return self.designer.redirect(request, self.url("/flows/edit", flow=ref))

    async def move(self, request: Request) -> Response:
        """Move a task up or down in its list (changes the default order)."""
        await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        node = request.query_params.get("node", "")
        step = -1 if request.query_params.get("dir") == "up" else 1
        hit = locate(op.doc.doc, node)
        if hit is None:
            raise HTTPException(404, f"No task {node}")
        lst, idx, _ = hit
        j = idx + step
        if 0 <= j < len(lst):
            lst[idx], lst[j] = lst[j], lst[idx]
            try:
                op.doc.save()
            except (ValidationError, ValueError) as e:
                return self.panel(request, op, node, errors=validation_messages(e))
        return self.panel(request, self.open(ref), node, oob=True)

    # checks

    async def validate(self, request: Request) -> Response:
        await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        findings = await off_loop(self.findings, op, True)
        errors = sum(1 for f in findings if f.level == "error")
        warnings = sum(1 for f in findings if f.level == "warning")
        prof = self.profile(request, op)
        await off_loop(
            lambda: safesteps.remember_validation(
                self.designer.validations, "flow", ref, prof, errors=errors,
                warnings=warnings, file_hash=file_hash(op.path), offline=False,
            )
        )  # fmt: skip
        resp = self.ui.render(
            request,
            "_flow_findings.html",
            findings=findings,
            errors=errors,
            ref=ref,
            oob_svg=self.diagram(op, None, findings),
        )
        resp.headers["HX-Trigger"] = safesteps.CHANGED
        return resp

    # the four steps (ui.safesteps)

    def flow_guide(self, op: OpenFlow, prof: str | None, here: str | None = None) -> Any:
        """The step guide of a flow page: its last validation, the latest flow runs on the
        profile and whether that profile allows writes."""
        name = op.flow.flow if op.flow is not None else str(op.data.get("flow") or op.ref)
        f = safesteps.Facts(kind="flow", ref=op.ref, name=name, profile=prof)
        f.file_hash = file_hash(op.path)
        try:
            f.changed_at = op.path.stat().st_mtime
        except OSError:
            f.changed_at = None
        try:
            config = load_profiles().get(prof) if prof else None
        except ConfigError:
            config = None
        f.writes = bool(config and config.allow_writes)
        t = self.tasks.latest_for(op.ref)
        if t is not None and not t.done:
            f.running = "dryrun" if t.dry_run else "run"
        folder = op.path.parent
        f.envcheck = self.designer.env_checks.get(str(folder.resolve()))
        f.folder = self.designer.folder_ref(folder)
        safesteps.fill_from_store(f, self.designer.validations)
        return safesteps.plan(f, here=here)

    def flow_guide_for(self, ref: str, profile: str, here: str | None = None) -> Any:
        return self.flow_guide(self.open(ref), profile, here=here)

    async def steps(self, request: Request) -> Response:
        """The step guide of a flow: the `_steps.html` fragment, or JSON (`?format=json`)."""
        ref = self.ref(request)
        op = self.open(ref)
        guide = await off_loop(self.flow_guide, op, self.profile(request, op))
        if request.query_params.get("format") == "json":
            return JSONResponse(guide.as_json())
        return self.ui.render(request, "_steps.html", guide=guide, mode="page", here_run=None)

    async def expr_check(self, request: Request) -> Response:
        """Check the expressions of an inspector form against the variables in scope."""
        form = await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        node = request.query_params.get("node", "")
        names = scope_names(op.data, node)
        results: list[tuple[str, str, str | None]] = []
        for key in ("f.condition", "f.expression"):
            v = str(form.get(key) or "").strip()
            if v:
                results.append((key[2:], v, _check(v, names)))
        for kind in ("init", "increment"):
            text = str(form.get(f"f.{kind}") or "").strip()
            if text:
                try:
                    vals = yaml_load(text) or {}
                except Exception as e:  # YAML errors
                    results.append((kind, text, f"not YAML: {e}"))
                    continue
                for k, v in vals.items() if isinstance(vals, dict) else []:
                    if isinstance(v, str):
                        results.append((f"{kind}.{k}", v, _check(v, names)))
        for i, w in enumerate(form.getlist("after_when")):
            w = str(w).strip()
            if w:
                results.append((f"after #{i + 1} when", w, _check(w, names)))
        return self.ui.render(request, "_flow_exprcheck.html", results=results, names=sorted(names))

    # runs

    async def run(self, request: Request) -> Response:
        from d365tool.jobs.flow_runner import (
            FlowError,
            FlowOptions,
            FlowRun,
            default_launcher,
            execute_flow,
            load_environment,
        )

        form = await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        if op.flow is None:
            return self.ui.render(
                request, "_error.html", message="Fix the flow first: " + "; ".join(op.errors)
            )
        dry = str(form.get("dry") or "") in ("1", "true", "on")
        env = str(form.get("env") or "").strip() or None
        confirmed = str(form.get("confirm") or "") == "1"
        # "Run this reviewed plan for real": the flow dry run each job task applies its job's
        # dry run from.
        apply = str(form.get("apply") or "").strip()
        apply_id = int(apply) if apply.isdigit() else None
        if apply_id is not None:
            dry = False
        bps = [b for b in re.split(r"[\n,]", str(form.get("breakpoints") or "")) if b.strip()]
        errors = [f for f in await off_loop(self.findings, op, True) if f.level == "error"]
        if errors:
            return self.ui.render(
                request,
                "_error.html",
                message=f"{len(errors)} problem(s) to fix first: "
                + "; ".join(f"{f.where}: {f.message}" for f in errors[:3]),
            )
        prof = self.profile(request, op)
        base = op.path.parent
        try:
            environment = load_environment(base, env) if env else None
        except FlowError as e:
            return self.ui.render(request, "_error.html", message=str(e))
        if environment and environment.profile and not request.query_params.get("profile"):
            prof = environment.profile
        reason = "read_only" if dry and str(form.get("reason") or "") == "read_only" else None
        if not dry:
            # A real run goes through the confirmation (the confirm POST). On read-only
            # environments it starts straight away when nothing else can be written: tasks
            # writing to those environments run dry by themselves, the others write their
            # local files (a cohort list, an export).
            from d365tool.jobs.writesummary import flow_summary

            shown = op.flow
            writes = await off_loop(lambda: flow_summary(shown, base, prof or shown.profile))
            refused = None
            if apply_id is not None:
                refused = await off_loop(self._apply_refusal, op, prof, apply_id, env)
                if refused is None and writes.read_only:
                    refused = (
                        f"{', '.join(writes.read_only)} doesn't allow writes; a reviewed plan "
                        "is applied only where writes are allowed"
                    )
            if apply_id is None and writes.nothing_to_confirm and writes.read_only:
                reason = "read_only"
            elif (
                apply_id is None
                and writes.read_only
                and not writes.blocking
                and not writes.writable
            ):
                dry, reason = True, "read_only"
            elif not confirmed or writes.problems or refused:
                last = self.tasks.latest_review(ref, prof)
                if apply_id is not None:
                    last_url = f"/runs/{apply_id}/review?profile={quote(str(prof))}"
                elif last is not None and prof:
                    last_url = f"/runs/{last.run_id}/review?profile={quote(str(prof))}"
                else:
                    last_url = None
                return self.ui.render(
                    request,
                    "_flow_confirm.html",
                    ref=ref,
                    env=env,
                    profile=prof,
                    flow_name=op.flow.flow,
                    breakpoints=",".join(bps),
                    jobs=sum(1 for _ in _job_tasks(op.flow)),
                    writes=writes,
                    review_url=last_url,
                    review_run=apply_id if apply_id is not None else last.run_id if last else None,
                    apply=apply_id,
                    refused=refused,
                )
        flow = op.flow
        opts = FlowOptions(
            dry_run=dry,
            dry_reason=reason if dry else None,
            env=env,
            base_dir=base,
            log_root=self.designer.logs,
            profile=prof,
            environment=environment,
            apply_dry_run=apply_id,
        )
        factory = self.ui.client_factory

        async def work(task: FlowTask) -> Any:
            def got(control: Any) -> None:
                tee_events(control, task.stats)
                task.run_id = control.run_id

            return await execute_flow(
                flow,
                FlowRun(
                    path=op.path,
                    options=opts,
                    profile_name=prof,
                    breakpoints=bps,
                    launcher=default_launcher(client_factory=factory),
                    on_event=task.event,
                    on_control=got,
                ),
            )

        t = self.tasks.start(ref, flow, work, profile=prof, dry_run=dry, env=env, reason=reason)
        for _ in range(40):
            if t.run_id is not None or t.done:
                break
            await asyncio.sleep(0.05)
        return self.task_view(request, t)

    @staticmethod
    def _apply_refusal(op: Any, prof: str | None, run_id: int, env: str | None) -> str | None:
        """Why a flow dry run can't be applied (None: it can)."""
        from d365tool.jobs import reviewed
        from d365tool.store import open_store

        if not prof:
            return "applying a flow dry run needs a profile (its store keeps the runs)"
        try:
            with open_store(prof) as store:
                reviewed.flow_tasks(
                    store,
                    run_id,
                    op.flow.flow,
                    op.path,
                    env=env,
                    max_age_hours=reviewed.DEFAULT_MAX_AGE_HOURS,
                )
        except reviewed.ApplyRefused as e:
            return str(e)
        return None

    def task_view(self, request: Request, t: FlowTask) -> Response:
        rep = t.report
        review = review_url = None
        if rep is not None and getattr(rep, "review_file", None):
            review = review_context(rep.log_dir)
            if isinstance(t.run_id, int) and t.profile:
                review_url = f"/runs/{t.run_id}/review?profile={quote(t.profile)}"
            else:
                review = None
        resp = self.ui.render(
            request, "_flow_task.html", t=t, rep=rep, events=t.events[-LOG_LINES:],
            stats=stats_view(t.stats, None, t.done), review=review, review_url=review_url,
            files=self._files(t),
        )  # fmt: skip
        resp.headers["HX-Trigger"] = safesteps.CHANGED
        return resp

    @staticmethod
    def _files(t: FlowTask) -> list[dict[str, Any]]:
        """The files a finished flow run left (`runview.flow_files`); none for a run
        without a profile (its job runs aren't in a store)."""
        if t.report is None or not t.done or not t.profile:
            return []
        from d365tool.store import open_store

        try:
            with open_store(t.profile) as store:
                return flow_files(store, t.report)
        except Exception:  # noqa: BLE001 - the list is extra; the card still renders
            log.exception("files of flow run %s", t.run_id)
            return []

    def _task_of(self, request: Request) -> FlowTask:
        t = self.tasks.get(request.path_params["task_id"])
        if t is None:
            raise HTTPException(404, "No such run")
        return t

    async def task(self, request: Request) -> Response:
        return self.task_view(request, self._task_of(request))

    async def task_stats(self, request: Request) -> Response:
        """The Running stats panel of a flow run (polled every second), or JSON with
        `?format=json`; once the run is done the whole card replaces itself."""
        t = self._task_of(request)
        done = t.done
        state = None if done else await off_loop(control_state, t.profile, t.run_id)
        stats = stats_view(t.stats, state, done)
        if request.query_params.get("format") == "json":
            return JSONResponse({"task": t.id, "done": done, "status": t.status, **stats})
        if done:
            resp = self.task_view(request, t)
            resp.headers["HX-Retarget"] = f"#ftask-{t.id}"
            resp.headers["HX-Reswap"] = "outerHTML"
            return resp
        return self.ui.render(
            request, "_run_stats.html", stats=stats, sid=f"ftask-{t.id}",
            poll=f"/flows/task/{t.id}/stats", stats_every="1s",
        )  # fmt: skip

    async def task_log(self, request: Request) -> Response:
        t = self._task_of(request)
        return self.ui.render(request, "_run_log.html", events=t.events[-LOG_LINES:])

    async def yaml_view(self, request: Request) -> Response:
        """The old read-only YAML page: the Code view replaces it."""
        ref = self.ref(request)
        url = self.url("/flows/code", flow=ref, profile=request.query_params.get("profile"))
        return RedirectResponse(url, status_code=303)


def _job_tasks(flow: Flow) -> list[Any]:
    from d365tool.jobs.flow_models import JobTask, walk

    return [t for _, t in walk(flow.tasks) if isinstance(t, JobTask)]


def local_job_tasks(flow: Any, base: Path) -> set[str]:
    """Paths of the flow's job tasks whose job file says `local_only: true`."""
    if flow is None:
        return set()
    from d365tool.jobs.flow_models import JobTask, walk

    out = set()
    for path, t in walk(flow.tasks):
        if isinstance(t, JobTask) and "{" not in t.job and _job_is_local(base / t.job):
            out.add(path)
    return out


def _job_is_local(p: Path) -> bool:
    try:
        if not p.is_file() or is_dataless(p):
            return False
        return _local_flag(str(p), p.stat().st_mtime_ns)
    except OSError:
        return False


@functools.lru_cache(maxsize=256)
def _local_flag(path: str, mtime_ns: int) -> bool:
    from d365tool.jobs.io import yaml_load

    try:
        data = yaml_load(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - an unreadable job just gets no badge
        return False
    return isinstance(data, dict) and data.get("local_only") is True


def _load_job(p: Path) -> Any:
    from d365tool.jobs import load_job
    from d365tool.ui.cloud import PROVIDER

    if is_dataless(p):
        request_download(p)
        raise ValueError(f"still downloading from {PROVIDER}; check again in a moment")
    return load_job(p)


def _check(expr: str, names: set[str]) -> str | None:
    try:
        compile_check(expr, names)
    except FlowExpressionError as e:
        return str(e)
    return None


def _relpath(p: Path, base: Path) -> str:
    import os

    return os.path.relpath(p.resolve(), base.resolve())


def _yamlish(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list | dict):
        import json

        return json.dumps(v, ensure_ascii=False)
    return str(v)


def _parse_scalar(text: str) -> Any:
    try:
        v = yaml_load(text)
    except Exception:  # plain text
        return text
    return v if isinstance(v, str | int | float | bool | list | dict) else text


def _names(form: FormData, key: str) -> list[str]:
    return [str(n).strip() for n in form.getlist(f"{key}.name") if str(n).strip()]


def _seq(node: Any, key: str) -> Any:
    cur = node.get(key)
    if not isinstance(cur, CommentedSeq):
        cur = CommentedSeq()
        node[key] = cur
    return cur


def _all_names(doc: Any) -> set[str]:
    out: set[str] = set()

    def walk(v: Any) -> None:
        if isinstance(v, list):
            for t in v:
                if isinstance(t, dict):
                    out.add(str(t.get("name")))
                    for k in ("tasks", "then", "else", *HANDLERS):
                        walk(t.get(k))

    for k in ("tasks", *HANDLERS):
        walk(doc.get(k))
    return out


def _unique(prefix: str, taken: set[str]) -> str:
    n = 1
    while f"{prefix}_{n}" in taken:
        n += 1
    return f"{prefix}_{n}"


def _drop_after(task: Any, name: str) -> None:
    after = task.get("after") if isinstance(task, dict) else None
    if not isinstance(after, list):
        return
    keep = [
        c for c in after
        if not ((isinstance(c, dict) and str(c.get("task")) == name)
                or (isinstance(c, str) and c.partition(":")[0].strip() == name))
    ]  # fmt: skip
    if len(keep) != len(after):
        if keep:
            task["after"] = keep
        else:
            del task["after"]
            task.pop("after_mode", None)


def rename_task(lst: Any, old: str, new: str) -> None:
    """Rename a task and the `after:` references its siblings make to it."""
    from d365tool.jobs.flow_models import TASK_NAME_RE

    if not TASK_NAME_RE.match(new) or new in HANDLERS:
        raise FormErrors([f"'{new}' is not a valid task name (letters, digits, _ . -)"])
    if any(isinstance(t, dict) and str(t.get("name")) == new for t in lst):
        raise FormErrors([f"there already is a task named '{new}' in this list"])
    for t in lst:
        if not isinstance(t, dict):
            continue
        if str(t.get("name")) == old:
            t["name"] = new
        after = t.get("after")
        if isinstance(after, list):
            for i, c in enumerate(after):
                if isinstance(c, dict) and str(c.get("task")) == old:
                    c["task"] = new
                elif isinstance(c, str) and c.partition(":")[0].strip() == old:
                    _, sep, on = c.partition(":")
                    after[i] = new + (sep + on if sep else "")


def is_flow_file(path: Path) -> bool:
    if path.suffix.lower() not in JOB_SUFFIXES or not path.is_file() or is_dataless(path):
        return False
    try:
        data = yaml_load(path.read_text(encoding="utf-8"))
    except Exception:  # unreadable files are not flows
        return False
    return isinstance(data, dict) and "flow" in data and "job" not in data


def _task_templates() -> dict[str, str]:
    from d365tool.ui.stepforms import TASK_TEMPLATES

    return TASK_TEMPLATES


def read_only_tasks(flow: Flow | None) -> list[str]:
    """A note per task that a real run refuses: it writes through a read-only data
    connection."""
    from d365tool import writeguard
    from d365tool.jobs.flow_models import walk

    ro = read_only_connection_names() if flow is not None else None
    if not ro or flow is None:
        return []
    return [
        f"task {path}: {writeguard.connection_note(n)}"
        for path, t in walk([*flow.tasks, *(x for h in HANDLERS for x in getattr(flow, h))])
        if t.enabled
        for n in writeguard.write_connections(t)
        if n in ro
    ]
