"""Jobs workspace, visual job designer, mapping editor and load wizard."""

from __future__ import annotations

import asyncio
import csv
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from markupsafe import Markup, escape
from pydantic import ValidationError
from ruamel.yaml.comments import CommentedMap
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from d365tool import writeguard
from d365tool.config import (
    ConfigError,
    Profile,
    load_data_connections,
    load_profiles,
    resolve_profile_name,
)
from d365tool.jobs.compile import CompileError, NeedColumns
from d365tool.jobs.expressions import (
    FUNCTION_DOCS,
    OPERATOR_DOCS,
    Untranslatable,
    compile_expression,
)
from d365tool.jobs.io import (
    JobDocument,
    append_item,
    merge_into,
    merge_value,
    rename_key,
    to_plain,
    to_yaml_value,
)
from d365tool.jobs.models import (
    NAME_RE,
    CsvSource,
    DataverseDestination,
    DataverseSource,
    DbDestination,
    DbSource,
    EmailDestination,
    FileAction,
    FileDestination,
    HttpDestination,
    HttpSource,
    Job,
    JsonSource,
    ParquetSource,
    SqlServerDestination,
    SqlServerSource,
    Step,
    XlsxSource,
    XmlDestination,
    XmlSource,
)
from d365tool.jobs.reviewed import file_hash
from d365tool.jobs.runner import (
    JobRefused,
    RunOptions,
    destination_label,
    preflight,
    read_only_notice,
)
from d365tool.jobs.steps import compile_step, row_count_vars
from d365tool.jobs.transforms import (
    CONVERT_TYPES,
    TRANSFORM_LABELS,
    ScriptStep,
    table_ref,
)
from d365tool.jobs.validate import (
    PLACEHOLDER_PROFILE,
    Finding,
    Structure,
    check_structure,
    explain_step,
    validate_job,
)
from d365tool.jobs.writesummary import job_summary, plan_summary
from d365tool.metadata.cache import MetadataCache
from d365tool.metadata.models import EntityMeta, UnknownEntityError
from d365tool.query_runner import explain_query
from d365tool.store import open_store
from d365tool.ui import checkforms, dag, guardforms, safesteps, stepforms
from d365tool.ui.app import UI, describe_error, split_explain
from d365tool.ui.cloud import PROVIDER, cloud_inputs, ensure_editable, ensure_local, off_loop
from d365tool.ui.forms import FormErrors, describe, parse
from d365tool.ui.limits import remote
from d365tool.ui.mapping import (
    MODE_LABELS,
    MODES,
    ON_MISSING,
    ON_UNKNOWN,
    auto_map,
    build_rows,
    check_rows,
    rows_from_form,
    to_columns,
)
from d365tool.ui.preview import (
    PreviewError,
    TablePreview,
    fetch_dataverse_rows,
    preview_source,
    preview_table,
)
from d365tool.ui.runview import review_context
from d365tool.ui.tasks import (
    LOG_LINES,
    Task,
    Tasks,
    control_state,
    dryrun_markdown,
    stats_view,
    summary,
    text_hash,
)
from d365tool.ui.workspace import DATA_SUFFIXES, PathError, Workspace

SOURCE_MODELS: dict[str, type] = {
    "csv": CsvSource,
    "xlsx": XlsxSource,
    "parquet": ParquetSource,
    "json": JsonSource,
    "xml": XmlSource,
    "dataverse": DataverseSource,
    "sqlserver": SqlServerSource,
    "postgres": DbSource,
    "mysql": DbSource,
    "oracle": DbSource,
    "http": HttpSource,
}
DEST_MODELS: dict[str, type] = {
    "dataverse": DataverseDestination,
    "csv": FileDestination,
    "xlsx": FileDestination,
    "parquet": FileDestination,
    "xml": XmlDestination,
    "sqlserver": SqlServerDestination,
    "postgres": DbDestination,
    "mysql": DbDestination,
    "oracle": DbDestination,
    "http": HttpDestination,
    "email": EmailDestination,
}
DEST_TYPES = tuple(DEST_MODELS)
FILE_KINDS = ("csv", "xlsx", "parquet", "json", "xml")
POST_ACTIONS = ("copy", "move", "delete")
MAPPING_SAMPLE = 50
SSIS_SUFFIXES = (".slnx", ".sln", ".dtproj", ".dtsx")
MAX_ZIP_BYTES = 200 * 1024 * 1024
MAX_ZIP_FILES = 5000
SSIS_PICKER_SECONDS = 15
WIZARD_STEPS = ("File", "Target", "Mapping", "Match", "Dry run", "Save")


@dataclass
class Opened:
    ref: str
    path: Path
    doc: JobDocument
    data: dict[str, Any]
    job: Job | None
    errors: list[str] = field(default_factory=list)


async def started(t: Task, wait: float = 2.0) -> None:
    """Give a new run a moment to get its run id, so the page can follow it at once."""
    end = asyncio.get_running_loop().time() + wait
    while t.run_id is None and not t.done and asyncio.get_running_loop().time() < end:
        await asyncio.sleep(0.02)


SECTION_SHAPES: dict[str, type] = {
    "sources": dict,
    "steps": list,
    "destinations": list,
    "post": list,
    "todo": list,
    "checks": list,
    "vars": dict,
}


def shape_problem(data: Any) -> str | None:
    """Why the designer can't show a job file (a section of the wrong kind), or None."""
    if not isinstance(data, dict):
        return "a job file must be a YAML mapping"
    for key, kind in SECTION_SHAPES.items():
        v = data.get(key)
        if v is not None and not isinstance(v, kind):
            return f"'{key}' must be a {'mapping' if kind is dict else 'list'}"
    return None


def breakpoints_of(form: Any) -> list[str]:
    """Breakpoint node ids a run request carries (comma or newline separated)."""
    raw = str((form or {}).get("breakpoints") or "")
    return [b.strip() for b in re.split(r"[\n,]", raw) if b.strip()][:200]


def validation_messages(e: Exception) -> list[str]:
    if isinstance(e, ValidationError):
        out = []
        for x in e.errors():
            loc = ".".join(str(p) for p in x["loc"] if p not in ("dataverse", "file"))
            out.append(f"{loc}: {x['msg']}" if loc else x["msg"])
        return out
    return [str(e)]


def sniff_csv(path: Path) -> dict[str, Any]:
    """Delimiter and encoding for a new CSV source."""
    raw = path.read_bytes()[:65536]
    opts: dict[str, Any] = {}
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
        opts["encoding"] = "cp1252"
    try:
        delim = csv.Sniffer().sniff(text.split("\n", 20)[0] + "\n", delimiters=",;\t|").delimiter
    except csv.Error:
        delim = ","
    if delim != ",":
        opts["delimiter"] = delim
    return opts


async def offline_validate(job: Job, base: Path) -> list[Finding]:
    """`validate_job` without metadata, in a worker thread (it reads the job's files)."""
    return await off_loop(lambda: asyncio.run(validate_job(job, base_dir=base)))


class Designer:
    def __init__(self, ui: UI, jobs_dir: Path, logs_dir: Path | None = None):
        self.ui = ui
        self.ws = Workspace(jobs_dir)
        self.logs = (logs_dir or self.ws.root.parent / "logs").resolve()
        self.tasks = Tasks()
        self.flows: Any = None  # the FlowDesigner, set by create_app
        self._structures: dict[tuple[str, str], Structure] = {}
        self._preview_cols: dict[tuple[str, str, str], list[str]] = {}
        # The last environment check of each folder (resolved path): its status and counts.
        self.env_checks: dict[str, dict[str, Any]] = {}
        # The last validation of each job and flow (`ui.safesteps`), by (kind, ref).
        self.validations: dict[tuple[str, str], dict[str, Any]] = {}
        ui.templates.env.globals["folder_crumbs"] = self.folder_crumbs

    def folder_crumbs(self, ref: str, profile: str | None = None) -> list[tuple[str, str]]:
        from d365tool.ui import jobfolders as jf

        try:
            return jf.crumbs(self.ws, ref, profile)
        except (PathError, ValueError):
            return [("Jobs", jf.href("", profile=profile))]

    # plumbing

    async def form(self, request: Request) -> FormData:
        await self.ui.check_csrf(request)
        return await request.form()

    def ref(self, request: Request) -> str:
        ref = request.query_params.get("job", "")
        try:
            self.ws.resolve(ref)
        except PathError as e:
            raise HTTPException(400, str(e)) from e
        return ref

    def open(self, ref: str) -> Opened:
        path = self.ws.resolve(ref)
        if not path.is_file():
            raise HTTPException(404, f"No job {ref}")
        ensure_editable(path)
        try:
            doc = JobDocument.open(path)
        except Exception as e:
            raise HTTPException(400, f"{ref}: not valid YAML: {e}") from e
        op = Opened(ref, path, doc, doc.plain(), None)
        problem = shape_problem(op.data)
        if problem:
            raise HTTPException(400, f"{ref}: {problem}; fix it in the Code view.")
        try:
            op.job = doc.job()
        except (ValidationError, ValueError) as e:
            op.errors = validation_messages(e)
        return op

    def profile_for(
        self, request: Request, data: dict[str, Any] | None
    ) -> tuple[str | None, Profile | None, str | None]:
        profiles = load_profiles()
        name = request.query_params.get("profile") or None
        jp = (data or {}).get("profile")
        if not name and isinstance(jp, str) and jp in profiles and jp != PLACEHOLDER_PROFILE:
            name = jp
        try:
            resolved = resolve_profile_name(name or self.ui.default_name(), profiles)
        except ConfigError as e:
            return None, None, str(e)
        return resolved, profiles[resolved], None

    async def entity_meta(self, pname: str, prof: Profile, entity: str) -> EntityMeta:
        async def get() -> EntityMeta:
            with open_store(pname) as store:
                async with self.ui.client_factory(prof) as client:
                    return await MetadataCache(client, store).get(entity)

        return await remote(get())

    def fetcher(self, job: Job, pname: str | None, prof: Profile | None) -> Any:
        if pname is None or prof is None:
            return None

        async def fetch(name: str, src: DataverseSource, n: int) -> Any:
            async def go() -> Any:
                with open_store(pname) as store:
                    async with self.ui.client_factory(prof) as client:
                        cache = MetadataCache(client, store)
                        return await fetch_dataverse_rows(job, src, client, cache, n)

            return await remote(go())

        return fetch

    def url(self, path: str, **params: Any) -> str:
        q = {k: v for k, v in params.items() if v is not None and v != ""}
        return path + ("?" + urlencode(q) if q else "")

    def redirect(self, request: Request, url: str) -> Response:
        if request.headers.get("hx-request"):
            return Response(status_code=204, headers={"HX-Redirect": url})
        return RedirectResponse(url, status_code=303)

    def render(self, request: Request, template: str, **ctx: Any) -> Response:
        ctx.setdefault("wizard_steps", WIZARD_STEPS)
        return self.ui.render(request, template, **ctx)

    # workspace

    def last_runs(self, names: set[str]) -> dict[tuple[str, str], dict[str, Any]]:
        out: dict[tuple[str, str], dict[str, Any]] = {}
        profiles = load_profiles()
        for p in sorted(names):
            if p not in profiles:
                continue
            with open_store(p) as store:
                for kind in ("job", "flow"):
                    for r in reversed(store.list_runs_of_kind(kind, 500)):
                        out[(p, str(r["target"]))] = r
        return out

    def project_param(self, request: Request) -> str | None:
        """The `?project=` a page works in (None: the jobs folder); unknown ids are refused."""
        pid = request.query_params.get("project") or None
        try:
            self.ws.project(pid)
        except PathError as e:
            raise HTTPException(404, str(e)) from e
        return pid

    def project_list(self) -> list[dict[str, Any]]:
        from d365tool import projects

        items = [projects.describe(e) for e in self.ws.projects()]
        items.sort(key=lambda d: (-(d["last_opened"] or d["added"] or 0), d["name"].lower()))
        return items

    async def workspace(self, request: Request, error: str | None = None) -> Response:
        from d365tool import projects
        from d365tool.ui import jobfolders as jf

        q = request.query_params
        try:
            project = self.project_param(request)
        except HTTPException as e:
            project, error = None, error or str(e.detail)
        pname0, _, _ = self.profile_for(request, None)
        deep = q.get("deep") == "1"

        def gather() -> dict[str, Any]:
            plist = self.project_list()
            tree = jf.build(self.ws, plist)
            ref = q.get("folder")
            ferr = None
            if ref is None:
                ref = jf.ref_for(self.ws, project)
            try:
                folder = jf.resolve(self.ws, tree, ref)
            except jf.FolderError as e:
                folder, ferr = tree.groups[0], f"{e}. Showing the jobs folder."
            pnode = tree.project_for(folder)
            pid = pnode.project["id"] if pnode and pnode.project else None
            settings, serr = None, None
            if pid and pnode and not pnode.missing:
                self.ws.registry.touch(pid)
                try:
                    settings = projects.load_settings(pnode.path)
                except projects.ProjectError as e:
                    serr = str(e)
            rows = tree.below(folder) if deep else tree.direct(folder)
            names = {r.entry.profile for r in rows if r.entry.profile}
            runs = self.last_runs(names | ({pname0} if pname0 else set()))
            cut = len(folder.rel) + 1 if folder.rel else 0
            return {
                "tree": tree,
                "folder": folder,
                "trail": tree.trail(folder),
                "pnode": pnode,
                "pid": pid,
                "rows": [
                    (r, runs.get((r.entry.profile or pname0 or "", r.entry.name)), r.rel[cut:])
                    for r in rows
                ],
                "subfolders": [] if deep else folder.subfolders,
                "settings": settings,
                "error": ferr or serr,
                "plist": plist,
                "exists": folder.path.is_dir(),
            }

        g = await off_loop(gather)
        picker = self.ui.templates.env.globals.get("ssis_picker")
        ssis_sp = None
        if callable(picker):
            try:
                ssis_sp = await off_loop(picker, timeout=SSIS_PICKER_SECONDS)
            except HTTPException:
                # A slow first scan keeps going in the background; searching finds it.
                ssis_sp = {"results": [], "total": 0, "truncated": True, "roots": []}
        error = error or g["error"]
        pname = pname0
        folder = g["folder"]

        def folder_url(ref: str) -> str:
            return jf.href(ref, profile=q.get("profile"))

        return self.render(
            request,
            "jobs.html",
            tree=g["tree"],
            folder=folder,
            trail=g["trail"],
            pnode=g["pnode"],
            rows=g["rows"],
            subfolders=g["subfolders"],
            deep=deep,
            filter_q=q.get("q") or "",
            folder_url=folder_url,
            counts_text=jf.counts_text,
            root=str(folder.path),
            jobs_root=str(self.ws.root),
            exists=g["exists"],
            cloud=folder.cloud,
            ssis_sp=ssis_sp,
            error=error or q.get("error"),
            profile=pname,
            project=g["pid"],
            project_info=g["pnode"].project if g["pnode"] else None,
            project_settings=g["settings"],
            projects=g["plist"],
            saved=q.get("saved"),
            env_check=self.env_checks.get(str(folder.path.resolve())),
            import_open=q.get("import") == "ssis",
            status=400 if error else 200,
        )

    def new_file_ref(self, request: Request, filename: str) -> tuple[str, str | None]:
        """The ref for a new job or flow file in the `?folder=` folder (else the
        `?project=` one), and the id of the project it lands in."""
        from d365tool.ui import jobfolders as jf

        if "folder" in request.query_params:
            try:
                path = jf.locate(self.ws, request.query_params.get("folder"))
            except jf.FolderError as e:
                raise PathError(str(e)) from e
            e = self.ws.registry.containing(path)
            return self.ws.ref(path / filename), e.id if e else None
        project = self.project_param(request)
        return self.ws.prefix(project) + filename, project

    async def new_folder(self, request: Request) -> Response:
        from d365tool.ui import jobfolders as jf
        from d365tool.ui.projects import BrowseError, make_dir

        form = await self.form(request)
        ref = jf.norm_ref(request.query_params.get("folder"))
        name = str(form.get("name") or "").strip()
        try:
            parent = jf.locate(self.ws, ref)
            await asyncio.to_thread(make_dir, parent, name)
        except (jf.FolderError, BrowseError, OSError) as e:
            return await self.workspace(request, error=f"New folder: {e}")
        return self.redirect(request, jf.href(f"{ref}/{name}" if ref else name))

    async def folder_menu(self, request: Request) -> Response:
        """The cog menu of a folder in the panel, or one of its forms (`?panel=`)."""
        from d365tool.ui import jobfolders as jf

        q = request.query_params
        try:
            t = await off_loop(jf.target, self.ws, q.get("folder"))
        except jf.FolderError as e:
            return self.render(request, "_job_folder_menu.html", t=None, error=str(e))
        why = await off_loop(jf.kept_because, self.ws, t.ref) if t.kind == "folder" else None
        fixed = await off_loop(jf.fixed_because, self.ws, t.ref) if t.kind == "folder" else None
        panels = {"root": ("new",), "project": ("new", "settings"), "folder": ("new", "rename")}
        panel = q.get("panel")
        if t.missing or panel not in panels[t.kind] or (panel == "rename" and fixed):
            panel = None
        return self.render(
            request,
            "_job_folder_menu.html",
            t=t,
            why=why,
            fixed=fixed,
            panel=panel,
            error=None,
            menu_url=self.url("/jobs/folders/menu", folder=t.ref),
        )

    def folder_ref(self, path: Path) -> str | None:
        """The `?folder=` ref of a folder in the jobs folder or a listed project."""
        from d365tool.ui.workspace import PROJECT_PREFIX

        try:
            ref = self.ws.ref(path)
        except ValueError:
            return None
        if ref in (".", ""):
            return ""
        if ref.endswith("/."):
            ref = ref[:-2]
        return ref if ref.startswith(PROJECT_PREFIX) or not ref.startswith("..") else None

    def compare_choices(self, path: Path) -> list[tuple[str, str]]:
        """Folders to compare a folder with: its sibling folders and the other projects."""
        here = path.resolve()
        out: dict[str, str] = {}
        try:
            siblings = sorted(d for d in here.parent.iterdir() if d.is_dir())
        except OSError:
            siblings = []
        for d in siblings[:60]:
            if d.name.startswith(".") or d.resolve() == here:
                continue
            ref = self.folder_ref(d)
            if ref:
                out[ref] = d.name
        for e in self.ws.projects():
            p = Path(e.path)
            if p.resolve() != here and p.is_dir():
                ref = self.folder_ref(p)
                if ref:
                    out.setdefault(ref, e.name)
        return list(out.items())[:40]

    async def check_folder(self, request: Request) -> Response:
        """Check environments of a folder (`jobs.envcheck`): the result panel, remembered for
        the folder's header badge."""
        from d365tool.jobs.envcheck import check_folder
        from d365tool.ui import jobfolders as jf

        q = request.query_params
        try:
            t = await off_loop(jf.target, self.ws, q.get("folder"))
            other = jf.locate(self.ws, q["compare"]) if q.get("compare") else None
        except jf.FolderError as e:
            return self.ui.error(request, f"Check environments: {e}")
        if t.missing:
            return self.ui.error(request, f"Check environments: {t.name} is not found.")
        expect = (q.get("expect") or "").strip() or None
        rep = await off_loop(lambda: check_folder(t.path, expect=expect, compare=other))
        self.env_checks[str(t.path.resolve())] = {
            "status": rep.status(),
            "errors": len(rep.errors),
            "warnings": len(rep.warnings),
            "summary": rep.summary(),
            "ref": t.ref,
        }

        def link(f: Any) -> str | None:
            if not f.file:
                return None
            ref = self.folder_ref(t.path)
            if ref is None:
                return None
            fref = f"{ref}/{f.file}" if ref else f.file
            if f.kind == "flow":
                return (
                    self.url("/flows/edit", flow=fref, node=f.node)
                    if f.node
                    else self.url("/flows/edit", flow=fref)
                )
            return (
                self.url("/jobs/edit", job=fref, node=f.node)
                if f.node
                else self.url("/jobs/edit", job=fref)
            )

        groups = [(file, [(f, link(f)) for f in items]) for file, items in rep.by_file()]
        return self.render(
            request,
            "_envcheck.html",
            t=t,
            rep=rep,
            groups=groups,
            choices=await off_loop(self.compare_choices, t.path),
            compare=q.get("compare") or "",
            expect=expect or "",
            profiles=list(load_profiles()),
        )

    async def rename_folder(self, request: Request) -> Response:
        from d365tool.ui import jobfolders as jf

        form = await self.form(request)
        ref = jf.norm_ref(request.query_params.get("folder"))
        try:
            new = await asyncio.to_thread(jf.rename, self.ws, ref, str(form.get("name") or ""))
        except (jf.FolderError, OSError) as e:
            return await self.workspace(request, error=f"Rename folder: {e}")
        return self.redirect(request, jf.href(new))

    async def confirm_delete_folder(self, request: Request) -> Response:
        from d365tool.ui import jobfolders as jf

        ref = jf.norm_ref(request.query_params.get("folder"))
        try:
            t = await off_loop(jf.target, self.ws, ref)
            why = await off_loop(jf.kept_because, self.ws, ref) if t.kind == "folder" else None
        except jf.FolderError as e:
            return self.ui.error(request, f"Delete folder: {e}")
        if t.kind != "folder":
            return self.ui.error(
                request, f"{t.name} is a top folder; only folders inside one can be deleted."
            )
        if why:
            return self.ui.error(request, f"{t.name} can't be deleted. {why}.")
        return self.render(
            request,
            "_confirm.html",
            message=f"Delete the empty folder {t.name}? It holds no jobs, flows or other files.",
            action=self.url("/jobs/folders/delete", folder=ref),
            label="Delete folder",
        )

    async def delete_folder(self, request: Request) -> Response:
        from d365tool.ui import jobfolders as jf

        await self.form(request)
        ref = jf.norm_ref(request.query_params.get("folder"))
        try:
            up = await asyncio.to_thread(jf.delete_empty, self.ws, ref)
        except (jf.FolderError, OSError) as e:
            return self.redirect(request, jf.href(ref, error=f"Delete folder: {e}"))
        return self.redirect(request, jf.href(up))

    def project_profile(self, project: str | None) -> str | None:
        from d365tool import projects

        if not project:
            return None
        try:
            return projects.load_settings(self.ws.project_root(project)).profile
        except projects.ProjectError:
            return None

    async def new_job(self, request: Request) -> Response:
        form = await self.form(request)
        name = str(form.get("name") or "").strip()
        try:
            ref, project = self.new_file_ref(request, self.ws.job_ref_for(name))
        except PathError as e:
            return await self.workspace(request, error=str(e))
        pname, _, _ = self.profile_for(request, None)
        if not request.query_params.get("profile"):
            pname = self.project_profile(project) or pname
        data: dict[str, Any] = {"job": name}
        if pname:
            data["profile"] = pname
        data |= {"sources": {}, "steps": [], "destinations": []}
        try:
            ref = self.ws.create(name, data, ref=ref)
        except (PathError, ValidationError, ValueError) as e:
            return await self.workspace(request, error="; ".join(validation_messages(e)))
        return self.redirect(request, self.url("/jobs/edit", job=ref))

    async def duplicate(self, request: Request) -> Response:
        form = await self.form(request)
        ref = self.ref(request)
        try:
            new = self.ws.duplicate(ref, str(form.get("name") or "").strip())
        except (PathError, ValidationError, ValueError) as e:
            return await self.workspace(request, error="; ".join(validation_messages(e)))
        if new.endswith((".flow.yaml", ".flow.yml")):
            return self.redirect(request, self.url("/flows/edit", flow=new))
        return self.redirect(request, self.url("/jobs/edit", job=new))

    async def confirm_delete(self, request: Request) -> Response:
        ref = self.ref(request)
        return self.render(
            request,
            "_confirm.html",
            message=f"Delete {ref}? A copy is not kept.",
            action=self.url("/jobs/delete", job=ref),
            label="Delete",
        )

    async def delete(self, request: Request) -> Response:
        await self.form(request)
        from d365tool.ui import jobfolders as jf

        ref = self.ref(request)
        try:
            self.ws.delete(ref)
        except PathError as e:
            raise HTTPException(404, str(e)) from e
        return self.redirect(request, jf.href(jf.parent_of(ref)))

    # designer

    def graph(
        self, op: Opened, findings: list[Finding] | None = None
    ) -> tuple[dag.Graph, list[str]]:
        order: list[str] = []
        if op.job is not None:
            try:
                order = op.job.execution_order()
            except ValueError:
                order = []
        g = dag.build_graph(op.data, order)
        if op.job is not None:
            self.env_badges(op, g)
            for nid, _, name in read_only_writes(op.job):
                if nid in g.nodes:
                    g.nodes[nid].conn_note = writeguard.connection_note(name)
        loose: list[str] = []
        items: list[Finding] = list(findings or [])
        if findings is None and op.job is not None:
            items = [Finding(level="error", where="job", message=p) for p in op.job.problems()]
        for f in items:
            nid = self.finding_node(op, f.where, f.message)
            if nid and nid in g.nodes:
                (g.nodes[nid].errors if f.level == "error" else g.nodes[nid].warnings).append(
                    f.message
                )
            else:
                loose.append(str(f))
        return g, loose

    def run_env_note(
        self, op: Opened, pname: str | None, prof: Profile | None
    ) -> dict[str, Any] | None:
        """Why a real run from this page would be refused: the environment picked in the app
        isn't the job's, a source or destination names another one, or the folder expects
        another one."""
        from d365tool.jobs import envguard

        if op.job is None or not pname:
            return None
        try:
            found = envguard.run_mismatches(
                op.job, pname, base_dir=self.ws.base_dir(op.ref), run_config=prof
            )
        except Exception:  # noqa: BLE001 - a note only; the run checks again
            return None
        block = envguard.blocking(op.job, found)
        own = envguard.job_environment(op.job)
        return (
            {
                "blocked": [m.message for m in block],
                "allowed": [m.message for m in envguard.allowed(op.job, found)],
                "own": own if own and own != pname else None,
            }
            if found
            else None
        )

    def env_badges(self, op: Opened, g: dag.Graph) -> None:
        """A badge on each source / destination that names its own environment."""
        from d365tool.jobs import envguard

        assert op.job is not None
        level = {"other": "err" if not op.job.cross_environment else "warn", "unknown": "warn"}
        for pin in envguard.pins(op.job, envguard.job_environment(op.job)):
            n = g.nodes.get(pin.node)
            if n is None or pin.status == "system":
                continue
            n.env = pin.env.profile
            n.env_level = level.get(pin.status, "off")
            n.env_note = pin.message()

    def env_ctx(self, op: Opened, data: dict[str, Any], pname: str | None) -> dict[str, Any]:
        """The environment note of a source / destination panel: the job's environment and
        how the node's `profile:` compares with it."""
        from d365tool.jobs import envguard

        pin = str(data.get("profile") or "").strip()
        own = envguard.job_environment(op.job) if op.job is not None else None
        if op.job is None:
            jp = str(op.data.get("profile") or "").strip()
            own = jp if jp and jp != PLACEHOLDER_PROFILE else None
        profiles = envguard.known_profiles()
        base = own or pname
        out: dict[str, Any] = {
            "pin": pin,
            "job": envguard.base_env(base, profiles).label if base else None,
            "job_profile": base,
            "own": bool(own),
            "cross": bool(op.data.get("cross_environment") is True),
            "status": None,
        }
        if pin:
            env = envguard.env_of(pin, profiles, envguard.system_of(data.get("type")))
            benv = envguard.base_env(base, profiles) if base else None
            out["label"] = env.label
            out["status"] = envguard.status_of(env, benv)
        return out

    def finding_node(self, op: Opened, where: str, message: str) -> str | None:
        data = op.data
        sources = data.get("sources") or {}
        steps = [s.get("name") for s in data.get("steps") or [] if isinstance(s, dict)]
        labels: dict[str, int] = {}
        if op.job is not None:
            labels = {destination_label(op.job, i): i for i in range(len(op.job.destinations))}

        def lookup(w: str) -> str | None:
            if w.startswith("source ") and w[7:] in sources:
                return dag.source_id(w[7:])
            if w.startswith("step ") and w[5:] in steps:
                return dag.step_id(steps.index(w[5:]))
            m = re.match(r"destinations\[(\d+)\]$", w)
            if m:
                return dag.dest_id(int(m.group(1)))
            if w in labels:
                return dag.dest_id(labels[w])
            if w in sources:
                return dag.source_id(w)
            if w in steps:
                return dag.step_id(steps.index(w))
            return None

        if where == "job":
            head = message.split(":", 1)[0]
            return lookup(head)
        return lookup(where)

    def diagram(self, op: Opened, selected: str | None, g: dag.Graph | None = None) -> Markup:
        g = g or self.graph(op)[0]
        return dag.render_svg(g, self.url("/jobs/edit", job=op.ref) + "&node=", selected)

    async def edit(self, request: Request) -> Response:
        ref = self.ref(request)
        try:
            op = self.open(ref)
        except HTTPException as e:
            # A file that is not valid YAML can still be fixed in the Code view.
            if e.status_code == 400 and not request.headers.get("hx-request"):
                return RedirectResponse(self.url("/jobs/code", job=ref), status_code=303)
            raise
        node = request.query_params.get("node") or None
        if request.query_params.get("panel") and request.headers.get("hx-request"):
            return await self.panel(request, op, node or "job")
        if node and node != "job":
            try:
                self.node_parts(op, node)
            except HTTPException:
                # A stale link (the node was renamed or removed): open the job without it.
                node = None
        g, loose = self.graph(op)
        pname, prof, perr = self.profile_for(request, op.data)
        env_note = self.run_env_note(op, pname, prof)
        conn_notes = [
            f"{where}: {writeguard.connection_note(name)}"
            for _, where, name in read_only_writes(op.job)
        ]
        guide = None
        if not self.ws.is_draft(ref):
            try:
                guide = await off_loop(self.job_guide, op, pname, prof)
            except Exception:  # noqa: BLE001 - the page works without the step guide
                guide = None
        ctx = await self.panel_ctx(request, op, node or "job") if node else None
        todos = [t for t in op.data.get("todo") or [] if isinstance(t, dict)]
        return self.render(
            request,
            "designer.html",
            op=op,
            ref=ref,
            svg=self.diagram(op, node, g),
            loose=loose,
            todos=todos,
            panel=ctx,
            profile=pname,
            writes=bool(prof and prof.allow_writes),
            profile_error=perr,
            draft=self.ws.is_draft(ref),
            env_note=env_note,
            conn_notes=conn_notes,
            palette=stepforms.palette(),
            saved=request.query_params.get("saved"),
            task=self.tasks.latest_for(ref),
            guide=guide,
            mode="page",
        )

    async def rename(self, request: Request) -> Response:
        form = await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        old = str(op.data.get("job") or ref)
        name = " ".join(str(form.get("name") or "").split())
        if not name or len(name) > 200:
            return self.render(
                request, "_jobname.html", ref=ref, name=old, error="Give the job a name."
            )
        if name != old:
            op.doc.doc["job"] = name
            try:
                op.doc.save()
            except (ValidationError, ValueError) as e:
                return self.render(
                    request,
                    "_jobname.html",
                    ref=ref,
                    name=old,
                    error="; ".join(validation_messages(e)),
                )
        return self.render(request, "_jobname.html", ref=ref, name=name, saved=name != old)

    def connection_ctx(self, kind: str, typ: str) -> dict[str, Any]:
        """Named data connections a node's `connection` fields can pick from, and which of
        its fields are locations (local path or remote URL)."""
        from d365tool.ui import dataconn

        if kind == "post":
            ctype, loc = "post", ("from", "to")
        elif kind in ("source", "dest"):
            ctype, loc = typ, (("path", "files") if typ in FILE_KINDS else ())
        else:
            return {"conns": [], "loc_keys": (), "conn_select": False}
        try:
            conns = load_data_connections()
        except ConfigError:
            conns = {}
        allowed = dataconn.kinds_for("connection", ctype)
        return {
            "conns": [(n, c.kind.value) for n, c in conns.items() if c.kind.value in allowed],
            "loc_keys": loc,
            "conn_select": ctype == "post" or typ in FILE_KINDS,
        }

    # node panels

    def node_parts(self, op: Opened, node: str) -> tuple[str, Any, Any]:
        """(kind, key, plain data) for a node id."""
        kind, _, key = node.partition(":")
        data = op.data
        try:
            if kind == "job":
                return "job", None, data
            if kind == "source":
                return "source", key, (data.get("sources") or {})[key]
            if kind == "step":
                return "step", int(key), (data.get("steps") or [])[int(key)]
            if kind == "dest":
                return "dest", int(key), (data.get("destinations") or [])[int(key)]
            if kind == "post":
                return "post", int(key), (data.get("post") or [])[int(key)]
        except (KeyError, IndexError, ValueError):
            pass
        raise HTTPException(404, f"No node {node}")

    def model_for(self, kind: str, raw: dict[str, Any], typ: str | None) -> tuple[type, str, set]:
        if kind == "job":
            return Job, "", {"sources", "steps", "destinations", "post"}
        if kind == "post":
            return FileAction, "", {"overwrite"}
        if kind == "step":
            if isinstance(raw.get("transform"), dict) or isinstance(raw.get("script"), dict):
                return Step, "", {"sql", "transform", "script"}
            return Step, "", {"transform", "script"}
        if kind == "source":
            t = typ or str(raw.get("type") or "csv")
            if t not in SOURCE_MODELS:
                t = "csv"
            return SOURCE_MODELS[t], t, {"type"}
        t = typ or str(raw.get("type") or "dataverse")
        if t not in DEST_TYPES:
            t = "dataverse"
        if t == "dataverse":
            return DataverseDestination, t, {"type", "columns"}
        return DEST_MODELS[t], t, {"type"}

    def tables(self, op: Opened) -> list[str]:
        if op.job is not None:
            return sorted(op.job.tables())
        data = op.data
        names = list(data.get("sources") or {})
        names += [s.get("name") for s in data.get("steps") or [] if isinstance(s, dict)]
        return [str(n) for n in names if n]

    async def panel_ctx(
        self,
        request: Request,
        op: Opened,
        node: str,
        *,
        typ: str | None = None,
        raw: dict[str, Any] | None = None,
        errors: list[str] | None = None,
        message: str | None = None,
        script_draft: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        kind, key, data = self.node_parts(op, node)
        data = raw if raw is not None else data
        model, t, skip = self.model_for(kind, data, typ)
        skip = guardforms.hook(model, checkforms.hook(model, skip))
        if typ and typ != data.get("type"):
            data = {k: v for k, v in data.items() if k in model.model_fields or k == "from"}
        fields = describe(model, data, prefix="f.", skip=skip)
        ctx: dict[str, Any] = {
            "node": node,
            "kind": kind,
            "key": key,
            "type": t,
            "fields": fields,
            "errors": errors or [],
            "message": message,
            "ref": op.ref,
            "tables": self.tables(op),
            "files": await off_loop(self.ws.data_files, self.ws.base_dir(op.ref), op.ref),
            "profiles": list(load_profiles()),
            "meta": None,
            "meta_error": None,
            "checks": checkforms.view(data.get("checks")) if checkforms.has_checks(model) else None,
            "check_types": checkforms.TYPES,
            "check_help": checkforms.RULE_HELP,
        }
        ctx.update(guardforms.context(model, {**data, "type": t}))
        ctx.update(self.connection_ctx(kind, t))
        if kind in ("source", "dest") and t in FILE_KINDS and not data.get("connection"):
            from d365tool.ui import scriptpanel

            ctx["file_info"] = scriptpanel.file_info(self, op, str(data.get("path") or ""), kind)
        if kind == "job":
            ctx["title"] = "Job settings"
        elif kind == "post":
            ctx["title"] = f"After the job: {data.get('action') or 'file action'}"
            ctx["index"] = key
        elif kind == "source":
            ctx["title"] = f"Source {key}"
            ctx["types"] = list(SOURCE_MODELS)
            ctx["env"] = self.env_ctx(op, data, self.profile_for(request, op.data)[0])
        elif kind == "step":
            ctx["title"] = f"Step {data.get('name') or int(key) + 1}"
            if script_draft is not None:
                ctx["script_draft"] = script_draft
            await self.step_ctx(request, op, data, ctx)
            ctx.pop("script_draft", None)
        else:
            ctx["types"] = list(DEST_TYPES)
            ctx["title"] = str(
                data.get("name") or data.get("description") or f"Destination {key + 1}"
            )
            ctx["index"] = key
            ctx["mapped"] = len(data.get("columns") or {})
            ctx["env"] = self.env_ctx(op, data, self.profile_for(request, op.data)[0])
            entity = str(data.get("entity") or "")
            pname, prof, _ = self.profile_for(request, op.data)
            if t == "dataverse" and entity and prof is not None and pname:
                try:
                    ctx["meta"] = await self.entity_meta(pname, prof, entity)
                except Exception as e:
                    ctx["meta_error"] = describe_error(e)
        if extra:
            ctx.update(extra)
        return ctx

    # transform and script steps

    def structure(self, op: Opened) -> Structure | None:
        """Offline column knowledge for the job (cached per file version)."""
        if op.job is None:
            return None
        key = (op.ref, op.doc.original)
        hit = self._structures.get(key)
        if hit is None:
            base = self.ws.base_dir(op.ref)
            if cloud_inputs(op.job, base):
                return Structure()  # column names come once the files have downloaded
            try:
                _, hit = check_structure(op.job, base_dir=base)
            except Exception:
                hit = Structure()
            self._structures = {key: hit}
        return hit

    async def table_columns(
        self, request: Request, op: Opened, tables: list[str]
    ) -> dict[str, list[str]]:
        """Columns of `tables` for column pickers: the offline check, else a preview."""
        st = await off_loop(self.structure, op)
        out: dict[str, list[str]] = {}
        for t in tables:
            cols = st.columns.get(t.lower()) if st else None
            if cols is None and op.job is not None and t:
                ck = (op.ref, op.doc.original, t.lower())
                cols = self._preview_cols.get(ck)
                if cols is None:
                    pname, prof, _ = self.profile_for(request, op.data)
                    try:
                        pv = await preview_table(
                            op.job,
                            t,
                            self.ws.base_dir(op.ref),
                            allowed_root=self.ws.root_for(op.ref),
                            fetch_dataverse=self.fetcher(op.job, pname, prof),
                            limit=1,
                        )
                        cols = [c for c in pv.columns if c != "_"]
                    except Exception:
                        cols = None
                    if cols is not None:
                        self._preview_cols[ck] = cols
            out[t] = list(cols or [])
        return out

    async def step_ctx(
        self, request: Request, op: Opened, data: dict[str, Any], ctx: dict[str, Any]
    ) -> None:
        t = data.get("transform")
        sc = data.get("script")
        name = str(data.get("name") or "")
        ctx["step_name"] = name
        ctx["outputs"] = [name]
        if isinstance(sc, dict):
            ctx["step_kind"] = "script"
            from d365tool.ui import scriptfiles, scriptpanel

            draft = ctx.pop("script_draft", None)
            fc = await off_loop(scriptfiles.file_ctx, self, op, sc, draft)
            ctx["script_file"] = fc
            shown = dict(sc)
            if fc is not None and fc["code"] is not None and fc["editable"]:
                shown["code"] = fc["code"]
            elif fc is None and draft and draft.get("code") is not None:
                shown["code"] = draft["code"]
            ctx["script_has_code"] = bool(str(sc.get("code") or "").strip())
            ctx["script_fields"] = describe(
                ScriptStep, shown, prefix="f.script.", skip={"path_map"}
            )
            ctx["paths"] = scriptpanel.paths_ctx(self, op, sc)
            ctx["script_lang"] = str(sc.get("language") or "python")
            orig = sc.get("original")
            ctx["script_original"] = orig if isinstance(orig, dict) else None
            ctx["script_templates"] = stepforms.SCRIPT_TEMPLATES
            return
        if not isinstance(t, dict):
            ctx["step_kind"] = "sql"
            return
        typ = str(t.get("type") or "")
        job_vars = {**(row_count_vars(op.job) if op.job else {}), **(op.data.get("vars") or {})}
        ctx.update(
            step_kind="transform",
            ttype=typ,
            tlabel=TRANSFORM_LABELS.get("data_conversion" if typ == "cast" else typ, "Transform"),
            t=stepforms.view(t),
            functions=FUNCTION_DOCS,
            operators=OPERATOR_DOCS,
            convert_types=CONVERT_TYPES,
            job_vars=sorted(job_vars),
        )
        refs = [str(t[k]) for k in ("input", "reference", "dimension", "left", "right") if t.get(k)]
        refs += [str(x) for x in t.get("inputs") or [] if x]
        if typ == "adjust" and t.get("rules"):
            refs.append(str(t["rules"]))
        cols = await self.table_columns(request, op, [table_ref(r) for r in refs])
        ctx["cols"] = {r: cols.get(table_ref(r), []) for r in refs}
        try:
            step = Step.model_validate({"name": name or "step", "transform": t})
        except ValidationError as e:
            ctx["gen_note"] = "; ".join(validation_messages(e))
            return
        ctx["outputs"] = step.outputs()
        st = Structure(columns={k.lower(): v for k, v in cols.items() if v})
        ex = explain_step(step, st, job_vars)
        ctx["gen_sql"], ctx["gen_note"] = ex.sql, ex.note

    async def panel(
        self, request: Request, op: Opened, node: str, oob: bool = True, **kw: Any
    ) -> Response:
        ctx = await self.panel_ctx(request, op, node, **kw)
        pname, _, _ = self.profile_for(request, op.data)
        return self.render(
            request,
            "_panel.html",
            p=ctx,
            profile=pname,
            oob_svg=self.diagram(op, node) if oob else None,
        )

    async def panel_form(self, request: Request) -> Response:
        op = self.open(self.ref(request))
        node = request.query_params.get("node", "job")
        qp = request.query_params
        if qp.get("reload") and qp.get("ttype"):
            kind, _, data = self.node_parts(op, node)
            if kind == "step" and isinstance(data.get("transform"), dict):
                try:
                    raw = {**data, "transform": stepforms.parse_transform(qp["ttype"], qp)}
                except FormErrors as e:
                    return await self.panel(request, op, node, errors=e.errors)
                return await self.panel(request, op, node, raw=raw)
        return await self.panel(request, op, node, typ=qp.get("type"))

    async def save_node(self, request: Request) -> Response:
        form = await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        node = request.query_params.get("node", "job")
        kind, key, raw_plain = self.node_parts(op, node)
        typ = str(form.get("type") or "") or None
        model, t, skip = self.model_for(kind, raw_plain, typ)
        skip = guardforms.hook(model, checkforms.hook(model, skip))
        doc = op.doc
        if kind == "job":
            target = doc.doc
        elif kind == "source":
            target = doc.section("sources", CommentedMap)[key]
        elif kind == "post":
            target = doc.doc["post"][key]
        else:
            target = doc.doc["steps" if kind == "step" else "destinations"][key]
        new_node = node
        from d365tool.ui import scriptfiles

        pending: scriptfiles.PendingWrite | None = None
        vals: dict[str, Any] = {}
        try:
            vals, managed = parse(model, form, raw_plain, prefix="f.", skip=skip)
            checkforms.apply(form, vals, managed)
            guardforms.apply(form, vals, managed)
            if kind == "step" and isinstance(raw_plain.get("transform"), dict):
                typ = str(form.get("ttype") or raw_plain["transform"].get("type") or "")
                vals["transform"] = stepforms.parse_transform(typ, form)
            elif kind == "step" and isinstance(raw_plain.get("script"), dict):
                vals["script"] = self.parse_script(form, op, raw_plain["script"])
                pending = scriptfiles.prepare_save(
                    self, op, form, raw_plain["script"], vals["script"]
                )
            if kind in ("source", "dest") and "env.orig" in form:
                # Only a change the user made writes `profile:` (never a value the form
                # carried along).
                now = str(form.get("f.profile") or "").strip()
                if now == str(form.get("env.orig") or "").strip():
                    vals.pop("profile", None)
                    if "profile" in raw_plain:
                        vals["profile"] = raw_plain["profile"]
            aliases = {i.alias or a for a, i in model.model_fields.items()}
            if kind == "source":
                vals = {"type": t, **vals}
            elif kind == "dest" and (t != "dataverse" or "type" in target):
                vals = {"type": t, **vals}
            remove = [k for k in target if k not in vals and (k in managed or k not in aliases)]
            merge_into(target, vals, remove=remove)
            if kind == "source":
                new_name = str(form.get("name") or key).strip()
                if new_name != key:
                    if not NAME_RE.match(new_name):
                        raise FormErrors([f"'{new_name}' is not a valid name"])
                    rename_key(doc.doc["sources"], key, new_name)
                    new_node = dag.source_id(new_name)
            doc.save()
        except scriptfiles.Blocked as b:
            return await self.panel(
                request,
                op,
                node,
                raw={**raw_plain, **vals},
                errors=[b.message],
                oob=False,
                script_draft={"code": b.draft, "base": b.base},
                extra={
                    "script_check": scriptfiles.check_ctx(b.check) if b.check else None,
                    "script_force": b.check is not None,
                },
            )
        except FormErrors as e:
            return await self.panel(request, op, node, typ=t, errors=e.errors, oob=False)
        except (ValidationError, ValueError) as e:
            plain = to_plain(target)
            op2 = Opened(op.ref, op.path, op.doc, op.data, op.job, op.errors)
            return await self.panel(
                request, op2, node, typ=t, raw=plain, errors=validation_messages(e), oob=False
            )
        message, extra, errs = "Saved.", {}, []
        sc_vals = vals.get("script") if isinstance(vals.get("script"), dict) else None
        if sc_vals is not None:
            code = str(sc_vals.get("code") or "")
            if pending is not None:
                code = pending.code
                try:
                    message = scriptfiles.saved_message(pending, await off_loop(pending.run))
                except (OSError, ValueError) as e:
                    message, errs = None, [f"The job is saved, but {pending.rel} was not: {e}"]
            check = scriptfiles.after_save_check(code, sc_vals)
            if check is not None:
                extra["script_check"] = scriptfiles.check_ctx(check)
        resp = await self.panel(
            request, self.open(ref), new_node, message=message, errors=errs, extra=extra
        )
        if new_node != node:
            params = {"job": ref, "node": new_node}
            if request.query_params.get("profile"):
                params["profile"] = request.query_params["profile"]
            resp.headers["HX-Replace-Url"] = self.url("/jobs/edit", **params)
        return resp

    async def use_job_env(self, request: Request) -> Response:
        """Remove a source's or destination's `profile:` so it uses the job's environment."""
        await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        node = request.query_params.get("node", "")
        kind, key, _ = self.node_parts(op, node)
        if kind not in ("source", "dest"):
            raise HTTPException(400, "Only sources and destinations name an environment.")
        target = op.doc.doc["sources"][key] if kind == "source" else op.doc.doc["destinations"][key]
        message = "This already uses the job's environment."
        if "profile" in target:
            del target["profile"]
            try:
                op.doc.save()
            except (ValidationError, ValueError) as e:
                return await self.panel(request, op, node, errors=validation_messages(e))
            message = "Removed the environment override: this now uses the job's environment."
        return await self.panel(request, self.open(ref), node, message=message)

    def parse_script(self, form: FormData, op: Opened, old: dict[str, Any]) -> dict[str, Any]:
        """A script step's settings from the panel; the path map comes from the Files &
        folders rows (kept as it was when the form has none)."""
        from d365tool.ui import scriptpanel

        vals, _ = parse(ScriptStep, form, old, prefix="f.script.", skip={"path_map"})
        pm, outside = scriptpanel.posted_path_map(form)
        if pm is None:
            pm = old.get("path_map") or {}
        elif not outside:
            scriptpanel.check_inside(self, op.ref, op.path.parent, pm)
        if pm:
            vals["path_map"] = pm
        return vals

    def anchor(self, op: Opened, node: str) -> tuple[str | None, int | None]:
        """The table a new node should read when added after `node`, and where a step goes."""
        kind, _, key = node.partition(":")
        if kind == "source" and key in (op.data.get("sources") or {}):
            return key, None
        steps = op.data.get("steps") or []
        if kind == "step" and key.isdigit() and int(key) < len(steps):
            name = steps[int(key)].get("name") if isinstance(steps[int(key)], dict) else None
            return (str(name), int(key) + 1) if name else (None, None)
        return None, None

    def put_step(self, steps: Any, item: dict[str, Any], at: int | None) -> int:
        if at is None or at >= len(steps):
            append_item(steps, item)
            return len(steps) - 1
        steps.insert(at, to_yaml_value(item))
        return at

    async def add_node(self, request: Request) -> Response:
        form = await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        what = request.query_params.get("kind", "")
        doc = op.doc
        tables = list(op.data.get("sources") or {}) + [
            s.get("name") for s in op.data.get("steps") or [] if isinstance(s, dict)
        ]
        after = str(form.get("after") or request.query_params.get("after") or "")
        anchor, at = self.anchor(op, after)
        if anchor:
            tables = [t for t in tables if str(t) != anchor] + [anchor]
        last = str(tables[-1]) if tables else ""

        def unique(prefix: str, taken: list[Any]) -> str:
            low = {str(x).lower() for x in taken}
            n = 1
            while f"{prefix}{n}" in low:
                n += 1
            return f"{prefix}{n}"

        if what == "source":
            name = unique("source", tables)
            merge_into(
                doc.section("sources", CommentedMap),
                {name: {"type": "csv", "path": f"./{name}.csv"}},
            )
            node = dag.source_id(name)
        elif what == "step":
            name = unique("step", tables)
            sql = f'SELECT * FROM "{last}"' if last else "SELECT 1 AS x"
            steps = doc.section("steps", list)
            node = dag.step_id(self.put_step(steps, {"name": name, "sql": sql}, at))
        elif what in ("transform", "script"):
            typ = request.query_params.get("type", "")
            if not tables:
                return self.render(
                    request, "_error.html", message="Add a source first: a step reads a table."
                )
            st = await off_loop(self.structure, op)
            cols = st.columns.get(last.lower()) if st else None
            if what == "script":
                name = unique("script", tables)
                lang = request.query_params.get("language") or "python"
                if lang not in stepforms.SCRIPT_TEMPLATES:
                    lang = "python"
                body: dict[str, Any] = {
                    "inputs": [last],
                    "code": stepforms.SCRIPT_TEMPLATES[lang],
                }
                if lang != "python":
                    body = {"language": lang, **body}
            else:
                try:
                    taken = {str(v).lower() for v in (op.data.get("vars") or {})}
                    taken |= {v.lower() for v in (row_count_vars(op.job) if op.job else {})}
                    body = stepforms.default_transform(typ, [str(t) for t in tables], cols, taken)
                except ValueError as e:
                    return self.render(request, "_error.html", message=str(e))
                name = unique(stepforms.PREFIXES[typ], tables)
            steps = doc.section("steps", list)
            node = dag.step_id(self.put_step(steps, {"name": name, what: body}, at))
        elif what in ("dest", "file"):
            dests = doc.section("destinations", list)
            n = len(dests) + 1
            if what == "dest":
                d = {
                    "description": f"Destination {n}",
                    "entity": "",
                    "from": last,
                    "action": "create",
                }
            else:
                d = {
                    "type": "csv",
                    "description": f"File output {n}",
                    "from": last,
                    "path": f"./out/output{n}.csv",
                }
            append_item(dests, d)
            node = dag.dest_id(len(dests) - 1)
        elif what == "post":
            action = request.query_params.get("action", "move")
            if action not in POST_ACTIONS:
                raise HTTPException(400, "Unknown file action")
            item: dict[str, Any] = {"action": action, "from": "out/*.csv"}
            if action != "delete":
                item["to"] = "archive/"
            posts = doc.section("post", list)
            append_item(posts, item)
            node = f"post:{len(posts) - 1}"
        else:
            raise HTTPException(400, "Unknown node kind")
        try:
            doc.save()
        except (ValidationError, ValueError) as e:
            return self.render(request, "_error.html", message="; ".join(validation_messages(e)))
        return self.redirect(request, self.url("/jobs/edit", job=ref, node=node))

    async def confirm_remove(self, request: Request) -> Response:
        ref = self.ref(request)
        node = request.query_params.get("node", "")
        return self.render(
            request,
            "_confirm.html",
            message="Remove this node from the job? Steps that read it will need changing.",
            action=self.url("/jobs/remove", job=ref, node=node),
            label="Remove",
        )

    async def remove_node(self, request: Request) -> Response:
        await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        kind, key, _ = self.node_parts(op, request.query_params.get("node", ""))
        if kind == "job":
            raise HTTPException(400, "Can't remove the job itself")
        if kind == "source":
            del op.doc.doc["sources"][key]
        elif kind == "post":
            del op.doc.doc["post"][key]
        else:
            del op.doc.doc["steps" if kind == "step" else "destinations"][key]
        try:
            op.doc.save()
        except (ValidationError, ValueError) as e:
            return self.render(request, "_error.html", message="; ".join(validation_messages(e)))
        return self.redirect(request, self.url("/jobs/edit", job=ref))

    # previews

    async def preview(self, request: Request) -> Response:
        await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        if op.job is None:
            return self.render(
                request, "_error.html", message="Fix the job first: " + "; ".join(op.errors)
            )
        kind, key, data = self.node_parts(op, request.query_params.get("node", ""))
        pname, prof, _ = self.profile_for(request, op.data)
        base = self.ws.base_dir(ref)
        kw: dict[str, Any] = {
            "allowed_root": self.ws.root_for(ref),
            "fetch_dataverse": self.fetcher(op.job, pname, prof),
        }
        try:
            if kind == "source":
                pv = await preview_source(op.job, key, base, **kw)
            elif kind == "step":
                step = op.job.steps[key]
                form = await request.form()
                table = str(form.get("table") or step.name)
                if table.lower() not in {o.lower() for o in step.outputs()}:
                    table = step.name
                pv = await preview_table(op.job, table, base, **kw)
            elif kind == "dest":
                d = op.job.destinations[key]
                pv = await preview_table(op.job, d.from_, base, when=d.when, **kw)
            else:
                raise PreviewError("nothing to preview")
        except Exception as e:
            return self.render(request, "_error.html", message=describe_error(e))
        return self.render(request, "_preview.html", pv=pv)

    async def explain(self, request: Request) -> Response:
        form = await self.form(request)
        op = self.open(self.ref(request))
        sql = str(form.get("f.sql") or "").strip()
        if not sql:
            return self.render(request, "_error.html", message="Explain works for SQL sources.")
        pname, prof, perr = self.profile_for(request, op.data)
        if prof is None or pname is None:
            return self.render(request, "_error.html", message=perr or "No profile")
        try:
            text = await remote(
                explain_query(pname, prof, sql, client_factory=self.ui.client_factory)
            )
        except Exception as e:
            return self.render(request, "_error.html", message=describe_error(e))
        return self.render(request, "_explain.html", text=text, parts=split_explain(text))

    async def expr_check(self, request: Request) -> Response:
        """Live check of one expression against the step's input columns."""
        form = await self.form(request)
        op = self.open(self.ref(request))
        text = ""
        for name in ("t.col.expr", "t.out.cond", "expr"):
            vals = [str(v) for v in form.getlist(name)]
            if vals:
                text = vals[0]
                break
        if not text.strip():
            return Response("")
        table = table_ref(str(form.get("t.input") or ""))
        if not table:
            _, _, data = self.node_parts(op, request.query_params.get("node", ""))
            t = data.get("transform") if isinstance(data, dict) else None
            table = table_ref(str((t or {}).get("input") or ""))
        cols = (await self.table_columns(request, op, [table])).get(table) or None
        job_vars = {**(row_count_vars(op.job) if op.job else {}), **(op.data.get("vars") or {})}
        try:
            sql, _ = compile_expression(text, cols, set(job_vars))
        except Untranslatable as e:
            return Response(f'<span class="bad">{escape(str(e))}</span>', media_type="text/html")
        note = "" if cols else " (columns not checked: unknown)"
        return Response(
            f'<span class="good">OK{note}</span> <code>{escape(sql)}</code>',
            media_type="text/html",
        )

    async def confirm_to_sql(self, request: Request) -> Response:
        ref = self.ref(request)
        node = request.query_params.get("node", "")
        return self.render(
            request,
            "_confirm.html",
            message="Replace this transform with its generated SQL? You can then edit the SQL "
            "freely, but the form is gone (this can't be undone here; the previous file is "
            "kept as .bak).",
            action=self.url("/jobs/step/to-sql", job=ref, node=node),
            label="Convert to SQL",
        )

    async def to_sql(self, request: Request) -> Response:
        """Turn a transform step into SQL step(s); extra outputs become steps of their own."""
        await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        node = request.query_params.get("node", "")
        kind, key, _ = self.node_parts(op, node)
        if op.job is None or kind != "step" or op.job.steps[key].transform is None:
            return self.render(request, "_error.html", message="Not a transform step.")
        step = op.job.steps[key]
        names = {**row_count_vars(op.job), **op.job.vars}
        try:
            cols = await self.table_columns(request, op, sorted(step.reads()))
            compiled = compile_step(step, lambda t: cols.get(t.lower()) or None, names)
        except (CompileError, NeedColumns) as e:
            return self.render(request, "_error.html", message=f"Can't convert: {e}")
        if not compiled.plain:
            return self.render(
                request,
                "_error.html",
                message="Can't convert: this step sets a var, checks matches, uses helper "
                "tables or runs Python (fuzzy matching, masking keys), which plain SQL steps "
                "can't do.",
            )
        steps = op.doc.doc["steps"]
        target = steps[key]
        (table, select), *extra = compiled.tables
        target["sql"] = to_yaml_value(select)
        del target["transform"]
        for i, (t_name, t_sql) in enumerate(extra, start=1):
            steps.insert(key + i, to_yaml_value({"name": t_name, "sql": t_sql}))
        try:
            op.doc.save()
        except (ValidationError, ValueError) as e:
            return self.render(request, "_error.html", message="; ".join(validation_messages(e)))
        return self.redirect(request, self.url("/jobs/edit", job=ref, node=node))

    # actions

    async def validate(self, request: Request) -> Response:
        form = await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        notes: list[str] = []
        if op.job is None:
            findings = [Finding(level="error", where="job", message=m) for m in op.errors]
        else:
            pname, prof, perr = self.profile_for(request, op.data)
            offline = bool(form.get("offline")) or prof is None
            base = self.ws.base_dir(ref)
            pending = cloud_inputs(op.job, base)
            if pending:
                findings = [
                    Finding(
                        level="warning",
                        where="job",
                        message=f"{p.name} is still downloading from {PROVIDER}; validate "
                        "again once it has arrived.",
                    )
                    for p in pending
                ]
            elif offline:
                if perr and not form.get("offline"):
                    notes.append(f"Metadata checks skipped: {perr}")
                findings = await offline_validate(op.job, base)
            else:
                assert pname is not None and prof is not None
                job = op.job

                async def deep() -> list[Finding]:
                    with open_store(pname) as store:
                        async with self.ui.client_factory(prof) as client:
                            cache = MetadataCache(client, store)

                            async def entity_of(n: str) -> EntityMeta | None:
                                try:
                                    return await cache.get(n)
                                except UnknownEntityError:
                                    return None

                            return await validate_job(job, base_dir=base, entity_of=entity_of)

                try:
                    findings = await remote(deep())
                    notes.append(f"Checked against profile '{pname}' metadata.")
                except Exception as e:
                    notes.append(f"Metadata checks skipped: {describe_error(e)}")
                    findings = await offline_validate(op.job, base)
        infos = [f.message for f in findings if f.level == "info"]
        findings = [f for f in findings if f.level != "info"]
        g, loose = self.graph(op, findings)
        by_node: list[tuple[dag.Node, list[str], list[str]]] = [
            (n, n.errors, n.warnings) for n in g.real_nodes() if n.errors or n.warnings
        ]
        errors = sum(1 for f in findings if f.level == "error")
        vprofile = self.profile_for(request, op.data)[0]
        await off_loop(
            lambda: safesteps.remember_validation(
                self.validations,
                "job",
                ref,
                vprofile,
                errors=errors,
                warnings=len(findings) - errors,
                file_hash=file_hash(op.path),
                offline=any(n.startswith("Metadata checks skipped") for n in notes)
                or bool(form.get("offline")),
            )
        )
        resp = self.render(
            request,
            "_findings.html",
            findings=findings,
            infos=infos,
            by_node=by_node,
            loose=loose,
            notes=notes,
            errors=errors,
            oob_svg=self.diagram(op, None, g),
            ref=ref,
        )
        resp.headers["HX-Trigger"] = safesteps.CHANGED
        return resp

    # the four steps (ui.safesteps)

    def guide_facts(self, op: Opened, pname: str | None, prof: Profile | None) -> Any:
        """What the step guide of a job page shows: its last validation, the latest runs on
        the profile, whether a real run can write and what the folder check found."""
        name = op.job.job if op.job is not None else str(op.data.get("job") or op.ref)
        f = safesteps.Facts(kind="job", ref=op.ref, name=name, profile=pname)
        f.file_hash = file_hash(op.path)
        try:
            f.changed_at = op.path.stat().st_mtime
        except OSError:
            f.changed_at = None
        f.local_only = op.data.get("local_only") is True
        if prof is not None and pname:
            try:
                f.writes = self.run_mode(op.job, pname, prof) != "dryrun"
            except Exception:  # noqa: BLE001 - a hint only; Run checks again
                f.writes = bool(prof.allow_writes)
        note = self.run_env_note(op, pname, prof)
        f.blocked = list(note["blocked"]) if note else []
        t = self.tasks.latest_for(op.ref)
        if t is not None and not t.done:
            f.running = "dryrun" if t.kind in ("dryrun", "plan") else "run"
        folder = op.path.parent
        f.envcheck = self.env_checks.get(str(folder.resolve()))
        f.folder = self.folder_ref(folder)
        safesteps.fill_from_store(
            f,
            self.validations,
            max_age_hours=op.job.apply_max_age if op.job is not None else None,
        )
        return f

    def job_guide(
        self, op: Opened, pname: str | None, prof: Profile | None, here: str | None = None
    ) -> Any:
        return safesteps.plan(self.guide_facts(op, pname, prof), here=here)

    async def steps(self, request: Request) -> Response:
        """The step guide of a job (`?job=`), or of the job or flow a run belongs to
        (`?run=`, for the run page): the `_steps.html` fragment, or JSON with
        `?format=json`."""
        q = request.query_params
        run_id = _int_or_none(q.get("run"))
        if run_id is not None:
            guide = await off_loop(self.run_guide, q.get("profile") or "", run_id)
            mode = "run"
        else:
            ref = self.ref(request)
            op = self.open(ref)
            pname, prof, _ = self.profile_for(request, op.data)
            guide = await off_loop(self.job_guide, op, pname, prof)
            mode = "page"
        if q.get("format") == "json":
            return JSONResponse(guide.as_json() if guide is not None else None)
        if guide is None:
            return Response("", media_type="text/html")
        return self.render(request, "_steps.html", guide=guide, mode=mode, here_run=run_id)

    def run_guide(self, profile: str, run_id: int) -> Any:
        """The step guide of the job or flow run `run_id` belongs to, the run's step marked
        (None: not a job or flow run, or its file isn't in the jobs folder)."""
        if profile not in load_profiles():
            return None
        with open_store(profile) as store:
            run = store.get_run(run_id)
        if run is None or run["kind"] not in ("job", "flow"):
            return None
        here = "dryrun" if safesteps.detail_of(run).get("dry_run") else "run"
        name = str(run["target"] or "")
        if run["kind"] == "flow":
            ref = next((e.ref for e in self.ws.all_flows() if e.name == name), "")
            if not ref or self.flows is None:
                return None
            try:
                return self.flows.flow_guide_for(ref, profile, here=here)
            except HTTPException:
                return None
        ref = next((e.ref for e in self.ws.all_jobs() if e.name == name), "")
        if not ref:
            return None
        try:
            op = self.open(ref)
        except HTTPException:
            return None
        prof = load_profiles().get(profile)
        return self.job_guide(op, profile, prof, here=here)

    def _start(
        self,
        request: Request,
        op: Opened,
        kind: str,
        dry: bool,
        form: Any = None,
        reason: str | None = None,
        apply: int | None = None,
        retry: int | None = None,
    ) -> Task | str:
        if op.job is None:
            return "Fix the job first: " + "; ".join(op.errors)
        pname, prof, perr = self.profile_for(request, op.data)
        if prof is None or pname is None:
            return perr or "No profile"
        opts = RunOptions(
            dry_run=dry,
            base_dir=self.ws.base_dir(op.ref),
            log_root=self.logs,
            dry_reason=reason if dry else None,
            apply_dry_run=apply,
            retry_failed=retry,
        )
        try:
            preflight(op.job, pname, prof, opts)
        except JobRefused as e:
            return f"Refused: {e}"
        return self.tasks.start(
            kind=kind,
            ref=op.ref,
            job=op.job,
            text=op.doc.original,
            profile_name=pname,
            profile=prof,
            client_factory=self.ui.client_factory,
            options=opts,
            breakpoints=breakpoints_of(form),
        )

    async def dryrun(self, request: Request) -> Response:
        form = await self.form(request)
        op = self.open(self.ref(request))
        t = self._start(request, op, "dryrun", True, form)
        if isinstance(t, str):
            return self.render(request, "_error.html", message=t)
        await started(t)
        return self.task_view(request, t)

    @staticmethod
    def run_mode(job: Job | None, pname: str, prof: Profile) -> str:
        """How Run starts the job: "run" straight away when it can't change an environment
        or send data out (local files only), "dryrun" when what it would write goes to
        read-only environments, else "plan" (a dry run, then the confirmation)."""
        if job is None:
            return "plan"
        if job.local_only:
            return "run"
        s = job_summary(job, pname, prof)
        if s.read_only and not s.writable:
            return "dryrun"
        if s.nothing_to_confirm:
            return "run"
        return "plan" if prof.allow_writes or s.writable else "dryrun"

    async def run(self, request: Request) -> Response:
        """Run: a dry run first, whose result asks before anything is written (the confirm
        POST, `run_confirm`). On a read-only environment only the dry run."""
        form = await self.form(request)
        op = self.open(self.ref(request))
        pname, prof, perr = self.profile_for(request, op.data)
        if prof is None or pname is None:
            return self.render(request, "_error.html", message=perr or "No profile")
        mode = self.run_mode(op.job, pname, prof)
        if mode == "run":
            # Nothing reaches an environment, so there is nothing to confirm first.
            t = self._start(request, op, "run", False, form)
        elif mode == "dryrun":
            t = self._start(request, op, "dryrun", True, form, reason="read_only")
        else:
            t = self._start(request, op, "plan", True, form)
        if isinstance(t, str):
            return self.render(request, "_error.html", message=t)
        await started(t)
        return self.task_view(request, t)

    async def run_confirm(self, request: Request) -> Response:
        form = await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        plan = self.tasks.get(request.query_params.get("task", ""))
        if (
            plan is None
            or plan.ref != ref
            or plan.kind != "plan"
            or plan.report is None
            or not plan.report.ok
        ):
            return self.render(request, "_error.html", message="Do a successful dry run first.")
        if plan.text_hash != text_hash(op.doc.original):
            return self.render(
                request, "_error.html", message="The job changed since the dry run; run it again."
            )
        pname, prof, perr = self.profile_for(request, op.data)
        if prof is None or pname is None or pname != plan.profile:
            return self.render(request, "_error.html", message=perr or "The profile changed.")
        if self.run_mode(op.job, pname, prof) == "dryrun":
            t = self._start(request, op, "dryrun", True, form, reason="read_only")
        else:
            t = self._start(request, op, "run", False, form)
        if isinstance(t, str):
            return self.render(request, "_error.html", message=t)
        await started(t)
        return self.task_view(request, t)

    def _apply_ctx(self, request: Request) -> dict[str, Any]:
        """What "Run this reviewed plan for real" (or a retry of a run that did) would write:
        the dry run's write summary and review workbook, or why it can't."""
        from d365tool.jobs import reviewed
        from d365tool.jobs.runner import JobReport

        q = request.query_params
        run_id = _int_or_none(q.get("run"))
        retry = _int_or_none(q.get("retry"))
        target = q.get("target") if q.get("target") in ("#out", "#apply-out") else "#out"
        ctx: dict[str, Any] = {"run": run_id, "retry": retry, "target": target, "why": None}
        ref = q.get("job") or ""
        pname_q = q.get("profile")
        if not ref:
            # From the run page: the job is found by its name, as a resume does.
            if not pname_q or (run_id or retry) is None:
                return {**ctx, "why": "Open the job to run its reviewed plan."}
            with open_store(pname_q) as store:
                run = store.get_run(int(run_id or retry or 0))
            name = run["target"] if run else None
            ref = next((j.ref for j in self.ws.all_jobs() if j.name == name), "")
            if not ref:
                return {**ctx, "why": f"No job named '{name}' in the jobs folder."}
        ctx["ref"] = ref
        op = self.open(ref)
        if op.job is None:
            return {**ctx, "why": "Fix the job first: " + "; ".join(op.errors)}
        ctx["job_name"] = op.job.job
        pname, prof, perr = self.profile_for(request, op.data)
        if prof is None or pname is None:
            return {**ctx, "why": perr or "No profile"}
        ctx["profile"] = pname
        try:
            with open_store(pname) as store:
                chk = reviewed.precheck(
                    store, op.job, pname, prof, dry_run_id=run_id, retry_of=retry
                )
        except reviewed.ApplyRefused as e:
            return {**ctx, "why": str(e)}
        rv = chk.reviewed
        ctx["run"] = rv.run_id
        ctx["finished"] = rv.info.get("finished_at")
        dry = reviewed.dry_report(rv)
        if dry is not None:
            ctx["writes"] = plan_summary(op.job, JobReport.model_validate(dry), pname, prof)
        if (rv.folder / "review.xlsx").is_file():
            ctx["review_url"] = f"/runs/{rv.run_id}/review?profile={quote(pname)}"
        return ctx

    async def apply_confirm(self, request: Request) -> Response:
        """The confirmation of "Run this reviewed plan for real": what it writes and where,
        the review workbook, and Yes / Cancel (or why it isn't available)."""
        await self.form(request)
        ctx = await off_loop(self._apply_ctx, request)
        return self.render(request, "_apply_confirm.html", **ctx)

    async def apply(self, request: Request) -> Response:
        """Start the run the confirmation asked for (`confirmed=1`)."""
        form = await self.form(request)
        if str(form.get("confirmed") or "") != "1":
            return self.render(
                request,
                "_error.html",
                message="Confirm first: Run this reviewed plan for real asks before writing.",
            )
        ctx = await off_loop(self._apply_ctx, request)
        if ctx.get("why"):
            return self.render(request, "_error.html", message=f"Refused: {ctx['why']}")
        op = self.open(ctx["ref"])
        t = self._start(request, op, "apply", False, form, apply=ctx["run"], retry=ctx.get("retry"))
        if isinstance(t, str):
            return self.render(request, "_error.html", message=t)
        await started(t)
        return self.task_view(request, t)

    @staticmethod
    def _apply_offer(t: Task, rep: Any, writes: Any) -> dict[str, Any] | None:
        """ "Run this reviewed plan for real" under a finished dry run: offered when it planned
        writes and the environments allow them (else why not)."""
        if not rep.dry_run or rep.local_only or t.kind not in ("dryrun", "plan"):
            return None
        if not rep.ok:
            return None
        if not any(rep.totals().values()):
            return {"why": "the dry run planned no writes"}
        if rep.dry_reason == "read_only" or (writes is not None and writes.read_only):
            names = ", ".join(rep.read_only or (writes.read_only if writes else []) or [t.profile])
            return {"why": f"{names} doesn't allow writes (read-only)"}
        if writes is not None and writes.problems:
            return {"why": writes.problems[0]}
        return {"run": rep.run_id}

    def task_view(self, request: Request, t: Task) -> Response:
        rep = t.report
        writes = None
        done_dry = t.kind in ("plan", "dryrun") and t.status == "done"
        if done_dry and rep is not None and t.job is not None:
            writes = plan_summary(t.job, rep, t.profile, t.profile_config)
        offer = self._apply_offer(t, rep, writes) if done_dry and rep is not None else None
        writes_shown = writes if t.kind == "plan" else None
        review = review_context(rep.log_dir) if rep is not None and rep.review_file else None
        resp = self.render(
            request,
            "_task.html",
            t=t,
            rep=rep,
            sums=summary(rep) if rep else None,
            md=dryrun_markdown(rep) if rep and rep.dry_run else None,
            events=t.events[-LOG_LINES:],
            stats=stats_view(t.stats, None, t.done),
            profile=t.profile,
            ref=t.ref,
            writes=writes_shown,
            offer=offer,
            review=review,
            review_url=f"/runs/{rep.run_id}/review?profile={quote(t.profile)}" if review else None,
            ro_notice=read_only_notice(rep, review=False)
            if rep is not None and rep.dry_reason == "read_only"
            else None,
        )
        # The step guide follows the run: running now, then its result.
        resp.headers["HX-Trigger"] = safesteps.CHANGED
        return resp

    def _task_of(self, request: Request) -> Task:
        t = self.tasks.get(request.path_params["task_id"])
        if t is None:
            raise HTTPException(404, "No such task")
        return t

    async def task(self, request: Request) -> Response:
        return self.task_view(request, self._task_of(request))

    async def task_stats(self, request: Request) -> Response:
        """The Running stats panel of a task (polled every second), or its numbers as JSON
        with `?format=json`. Once the task is done the whole card replaces itself."""
        t = self._task_of(request)
        done = t.done
        state = None if done else await off_loop(control_state, t.profile, t.run_id)
        stats = stats_view(t.stats, state, done)
        if request.query_params.get("format") == "json":
            return JSONResponse({"task": t.id, "done": done, "status": t.status, **stats})
        if done:
            resp = self.task_view(request, t)
            resp.headers["HX-Retarget"] = f"#task-{t.id}"
            resp.headers["HX-Reswap"] = "outerHTML"
            return resp
        return self.render(
            request, "_run_stats.html", stats=stats, sid=f"task-{t.id}",
            poll=f"/jobs/task/{t.id}/stats", stats_every="1s",
        )  # fmt: skip

    async def task_log(self, request: Request) -> Response:
        t = self._task_of(request)
        return self.render(request, "_run_log.html", events=t.events[-LOG_LINES:])

    async def yaml_view(self, request: Request) -> Response:
        """The old read-only YAML page: the Code view replaces it."""
        ref = self.ref(request)
        profile = request.query_params.get("profile")
        return RedirectResponse(self.url("/jobs/code", job=ref, profile=profile), status_code=303)

    async def download(self, request: Request) -> Response:
        ref = self.ref(request)
        path = self.ws.resolve(ref)
        if not path.is_file():
            raise HTTPException(404, f"No job {ref}")
        ensure_local(path)
        return Response(
            await off_loop(path.read_bytes),
            media_type="application/x-yaml; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{path.name}"'},
        )

    # helpers for pickers

    async def entity_options(self, request: Request) -> Response:
        pname, prof, _ = self.profile_for(request, None)
        rows: list[tuple[str, str, str | None]] = []
        if prof is not None and pname is not None:
            try:

                async def listing() -> list[tuple[str, str, str | None]]:
                    with open_store(pname) as store:
                        async with self.ui.client_factory(prof) as client:
                            return await MetadataCache(client, store).list_entities()

                rows = await remote(listing())
            except Exception:
                rows = []
        return self.render(request, "_options.html", options=[(r[0], r[2] or "") for r in rows])

    async def attribute_options(self, request: Request) -> Response:
        pname, prof, _ = self.profile_for(request, None)
        entity = request.query_params.get("entity", "")
        for k, v in request.query_params.items():
            if k.endswith(".lookup_entity") and v:
                entity = v
        opts: list[tuple[str, str]] = []
        if prof is not None and pname is not None and entity:
            try:
                meta = await self.entity_meta(pname, prof, entity)
                opts = [(a.logical_name, a.display_name or "") for a in meta.attributes.values()]
            except Exception:
                opts = []
        return self.render(request, "_options.html", options=sorted(opts))

    async def upload(self, request: Request) -> Response:
        form = await self.form(request)
        f = form.get("file")
        if not isinstance(f, UploadFile) or not f.filename:
            return self.render(request, "_error.html", message="Choose a file to upload.")
        job = request.query_params.get("job")
        ref = self.ref(request) if job else None
        try:
            rel = await off_loop(self.ws.save_upload, f.filename, await f.read(), ref)
        except PathError as e:
            return self.render(request, "_error.html", message=str(e))
        shown = rel
        if ref:
            target = self.ws.resolve(rel, DATA_SUFFIXES)
            shown = Path(os.path.relpath(target, self.ws.base_dir(ref))).as_posix()
        return Response(
            f'<div class="msg ok">Uploaded. Path: <code>{escape(shown)}</code></div>',
            media_type="text/html",
        )

    # mapping editor

    async def mapping_ctx(
        self,
        request: Request,
        op: Opened,
        i: int,
        *,
        auto: bool = False,
        form: FormData | None = None,
    ) -> dict[str, Any]:
        dests = op.data.get("destinations") or []
        if not 0 <= i < len(dests) or not isinstance(dests[i], dict):
            raise HTTPException(404, "No such destination")
        d = dests[i]
        if str(d.get("type", "dataverse")) != "dataverse":
            raise HTTPException(400, "Only Dataverse destinations have a mapping")
        pname, prof, perr = self.profile_for(request, op.data)
        entity = str(d.get("entity") or "")
        action = str(d.get("action") or "create")
        meta: EntityMeta | None = None
        notes: list[str] = []
        meta_error = None
        if not entity:
            meta_error = "Pick the destination's entity first."
        elif prof is None or pname is None:
            meta_error = perr or "Pick a profile to load the entity's fields."
        else:
            try:
                meta = await self.entity_meta(pname, prof, entity)
            except Exception as e:
                meta_error = describe_error(e)
        pv: TablePreview | None = None
        if op.job is not None and d.get("from"):
            try:
                pv = await preview_table(
                    op.job,
                    str(d["from"]),
                    self.ws.base_dir(op.ref),
                    allowed_root=self.ws.root_for(op.ref),
                    fetch_dataverse=self.fetcher(op.job, pname, prof),
                    limit=MAPPING_SAMPLE,
                    when=d.get("when"),
                )
                notes += pv.notes
            except Exception as e:
                notes.append(f"No sample of the input: {describe_error(e)}")
        elif op.job is None:
            notes += op.errors
        cols = pv.columns if pv else []
        samples = pv.dicts() if pv else []
        rows = build_rows(meta, d.get("columns") or {})
        if form is not None:
            rows = rows_from_form(form, rows)
        automapped = auto_map(rows, cols, samples) if auto else 0
        check_rows(rows, cols, samples, action, meta)
        used = {c.lower() for r in rows for c in r.source_columns()}
        col_info = [(c, [s.get(c) for s in samples[:3]], c.lower() in used) for c in cols]
        return {
            "op": op,
            "ref": op.ref,
            "i": i,
            "d": d,
            "entity": entity,
            "action": action,
            "meta": meta,
            "meta_error": meta_error,
            "rows": rows,
            "columns": cols,
            "col_info": col_info,
            "notes": notes,
            "sample_count": len(samples),
            "automapped": automapped,
            "modes": MODES,
            "mode_labels": MODE_LABELS,
            "on_unknown": ON_UNKNOWN,
            "on_missing": ON_MISSING,
            "profile": pname,
            "label": d.get("name") or d.get("description") or f"Destination {i + 1}",
            "n_errors": sum(len(r.errors) for r in rows),
        }

    async def mapping(self, request: Request, wizard: bool = False) -> Response:
        op = self.open(self.ref(request))
        i = int(request.query_params.get("dest", "0") or 0)
        ctx = await self.mapping_ctx(request, op, i, auto=bool(request.query_params.get("auto")))
        return self.render(request, "mapping.html", wizard=wizard, step=2, message=None, **ctx)

    async def save_mapping(self, request: Request, wizard: bool = False) -> Response:
        form = await self.form(request)
        ref = self.ref(request)
        op = self.open(ref)
        i = int(request.query_params.get("dest", "0") or 0)
        ctx = await self.mapping_ctx(request, op, i, form=form)
        message = None
        if form.get("do") != "check":
            columns = to_columns(ctx["rows"])
            node = op.doc.doc["destinations"][i]
            if "columns" in node:
                node["columns"] = merge_value(node["columns"], columns)
            else:
                merge_into(node, {"columns": columns})
            try:
                op.doc.save()
                message = f"Saved {len(columns)} mapped field(s)."
            except (ValidationError, ValueError) as e:
                ctx["notes"] = validation_messages(e) + ctx["notes"]
            else:
                if wizard and form.get("do") == "next":
                    return self.redirect(request, self.url("/wizard/match", job=ref))
        return self.render(request, "mapping.html", wizard=wizard, step=2, message=message, **ctx)

    async def wizard_mapping(self, request: Request) -> Response:
        if request.method == "POST":
            return await self.save_mapping(request, wizard=True)
        return await self.mapping(request, wizard=True)

    # load wizard

    async def wizard(self, request: Request, error: str | None = None) -> Response:
        pname, _, _ = self.profile_for(request, None)
        return self.render(
            request,
            "wizard.html",
            step=0,
            files=await off_loop(self.ws.data_files),
            error=error,
            profile=pname,
            status=400 if error else 200,
        )

    async def wizard_start(self, request: Request) -> Response:
        form = await self.form(request)
        f = form.get("file")
        try:
            if isinstance(f, UploadFile) and f.filename:
                rel = await off_loop(self.ws.save_upload, f.filename, await f.read())
            else:
                rel = str(form.get("path") or "")
                if not rel:
                    raise PathError("Pick a file or upload one.")
            path = self.ws.resolve(rel, DATA_SUFFIXES)
            if not path.is_file():
                raise PathError(f"{rel}: no such file")
        except PathError as e:
            return await self.wizard(request, error=str(e))
        src: dict[str, Any]
        if path.suffix.lower() == ".csv":
            ensure_local(path)
            src = {"type": "csv", "path": rel, **(await off_loop(sniff_csv, path))}
        else:
            src = {"type": "xlsx", "path": rel}
        pname, _, _ = self.profile_for(request, None)
        stem = re.sub(r"[^A-Za-z0-9_-]+", "-", path.stem).strip("-") or "load"
        data: dict[str, Any] = {"job": f"load-{stem}"}
        if pname:
            data["profile"] = pname
        data |= {"sources": {"input": src}, "steps": [], "destinations": []}
        ref = self.ws.new_draft(data)
        return self.redirect(request, self.url("/wizard/target", job=ref, profile=pname))

    def draft(self, request: Request) -> Opened:
        ref = self.ref(request)
        if not self.ws.is_draft(ref):
            raise HTTPException(400, "Not a wizard draft")
        return self.open(ref)

    async def wizard_target(self, request: Request) -> Response:
        op = self.draft(request)
        error = None
        if request.method == "POST":
            form = await self.form(request)
            entity = str(form.get("entity") or "").strip().lower()
            action = str(form.get("action") or "create")
            profile = str(form.get("profile") or "")
            name = str(form.get("name") or "").strip()
            try:
                if not entity:
                    raise ValueError("Pick the entity to load into.")
                if action not in ("create", "update", "upsert", "delete"):
                    raise ValueError("Pick an action.")
                profiles = load_profiles()
                if profile not in profiles:
                    raise ValueError("Pick a profile.")
                meta = await self.entity_meta(profile, profiles[profile], entity)
                job = op.job
                assert job is not None
                pv = await preview_source(
                    job,
                    "input",
                    self.ws.base_dir(op.ref),
                    allowed_root=self.ws.root_for(op.ref),
                    limit=200,
                )
                dests = op.data.get("destinations") or []
                old = dests[0] if dests else {}
                columns: dict[str, Any] = old.get("columns") or {}
                if old.get("entity") != meta.logical_name or not columns:
                    rows = build_rows(meta, {})
                    auto_map(rows, pv.columns, pv.dicts())
                    columns = to_columns(rows)
                dest = {
                    "description": f"Load {meta.display_name or meta.logical_name}",
                    "entity": meta.logical_name,
                    "from": "input",
                    "action": action,
                    "columns": columns,
                }
                doc = op.doc
                if name:
                    doc.doc["job"] = name
                doc.doc["profile"] = profile
                seq = doc.section("destinations", list)
                if seq:
                    seq[0] = merge_value(seq[0], {**to_plain(seq[0]), **dest})
                else:
                    append_item(seq, dest)
                doc.save()
                return self.redirect(
                    request, self.url("/wizard/mapping", job=op.ref, profile=profile)
                )
            except Exception as e:
                error = (
                    "; ".join(validation_messages(e))
                    if isinstance(e, ValidationError)
                    else describe_error(e)
                )
        pname, _, _ = self.profile_for(request, op.data)
        pv = None
        if op.job is not None:
            try:
                pv = await preview_source(
                    op.job,
                    "input",
                    self.ws.base_dir(op.ref),
                    allowed_root=self.ws.root_for(op.ref),
                    limit=10,
                )
            except Exception as e:
                error = error or describe_error(e)
        dests = op.data.get("destinations") or [{}]
        return self.render(
            request,
            "wizard.html",
            step=1,
            op=op,
            ref=op.ref,
            pv=pv,
            d=dests[0] if dests else {},
            error=error,
            profile=pname,
            status=400 if error and request.method == "POST" else 200,
        )

    async def wizard_match(self, request: Request) -> Response:
        op = self.draft(request)
        dests = op.data.get("destinations") or []
        if not dests:
            return self.redirect(request, self.url("/wizard/target", job=op.ref))
        d = dests[0]
        pname, prof, perr = self.profile_for(request, op.data)
        meta = None
        error = perr
        if prof is not None and pname is not None:
            try:
                meta = await self.entity_meta(pname, prof, str(d.get("entity")))
            except Exception as e:
                error = describe_error(e)
        if request.method == "POST":
            form = await self.form(request)
            kind = str(form.get("match") or "none")
            match: dict[str, Any] = {}
            if kind == "primary_key":
                match["primary_key"] = str(form.get("primary_key") or "").strip()
            elif kind == "alternate_key":
                key = str(form.get("key_name") or "")
                k = next((k for k in (meta.keys if meta else []) if k.logical_name == key), None)
                if k is not None:
                    ak = k.key_attributes
                    match = {"alternate_key": ak[0] if len(ak) == 1 else ak, "key_name": key}
            elif kind == "fields":
                fs = [x.strip() for x in str(form.get("fields") or "").split(",") if x.strip()]
                if fs:
                    match["fields"] = fs[0] if len(fs) == 1 else fs
            node = op.doc.doc["destinations"][0]
            vals: dict[str, Any] = {"action": str(form.get("action") or d.get("action"))}
            if match:
                vals["match"] = match
            errors_mode = str(form.get("errors") or "fail")
            vals["errors"] = {"mode": errors_mode} if errors_mode != "fail" else {}
            remove = ["match"] if not match else []
            if errors_mode == "fail":
                remove.append("errors")
                vals.pop("errors")
            merge_into(node, vals, remove=remove)
            try:
                op.doc.save()
                return self.redirect(request, self.url("/wizard/dryrun", job=op.ref))
            except (ValidationError, ValueError) as e:
                error = "; ".join(validation_messages(e))
        return self.render(
            request,
            "wizard.html",
            step=3,
            op=op,
            ref=op.ref,
            d=d,
            meta=meta,
            error=error,
            profile=pname,
        )

    async def wizard_dryrun(self, request: Request) -> Response:
        op = self.draft(request)
        pname, prof, _ = self.profile_for(request, op.data)
        d = (op.data.get("destinations") or [{}])[0]
        return self.render(
            request,
            "wizard.html",
            step=4,
            op=op,
            ref=op.ref,
            d=d,
            profile=pname,
            task=self.tasks.latest_for(op.ref),
            error=None,
        )

    async def wizard_save(self, request: Request) -> Response:
        form = await self.form(request)
        op = self.draft(request)
        name = str(form.get("name") or op.data.get("job") or "").strip()
        try:
            new_ref = self.ws.job_ref_for(name)
            target = self.ws.resolve(new_ref)
            if target.exists():
                raise PathError(f"{new_ref} already exists; pick another name")
            op.doc.doc["job"] = name
            op.doc.save(target, backup=False)
            op.path.unlink(missing_ok=True)
        except (PathError, ValidationError, ValueError) as e:
            pname, _, _ = self.profile_for(request, op.data)
            return self.render(
                request,
                "wizard.html",
                step=4,
                op=op,
                ref=op.ref,
                d=(op.data.get("destinations") or [{}])[0],
                profile=pname,
                task=None,
                error="; ".join(validation_messages(e)),
                status=400,
            )
        return self.redirect(request, self.url("/jobs/edit", job=new_ref, saved="1"))

    async def script_action(self, request: Request) -> Response:
        from d365tool.ui import scriptfiles, scriptpanel

        action = request.url.path.rsplit("/", 1)[-1]
        handler = {
            "compile": scriptpanel.compile_step,
            "convert": scriptpanel.convert,
            "revert": scriptpanel.revert,
            "compare": scriptpanel.compare,
            "test": scriptfiles.test_step,
            "confirm-move": scriptfiles.confirm_move,
            "move": scriptfiles.move_step,
        }[action]
        return await handler(self, request)

    def routes(self) -> list[Route]:
        from d365tool.ui.codeview import CodeView, tag_routes

        sources = {"/jobs/mapping": "mapping", "/wizard": "wizard"}
        return tag_routes(self._routes(), "designer", sources) + CodeView(self).routes()

    def _routes(self) -> list[Route]:
        return [
            Route("/jobs", self.workspace),
            Route("/jobs/new", self.new_job, methods=["POST"]),
            Route("/jobs/folders/new", self.new_folder, methods=["POST"]),
            Route("/jobs/folders/menu", self.folder_menu),
            Route("/jobs/folders/check", self.check_folder),
            Route("/jobs/folders/rename", self.rename_folder, methods=["POST"]),
            Route("/jobs/folders/confirm-delete", self.confirm_delete_folder),
            Route("/jobs/folders/delete", self.delete_folder, methods=["POST"]),
            Route("/jobs/duplicate", self.duplicate, methods=["POST"]),
            Route("/jobs/confirm-delete", self.confirm_delete),
            Route("/jobs/delete", self.delete, methods=["POST"]),
            Route("/jobs/edit", self.edit),
            Route("/jobs/rename", self.rename, methods=["POST"]),
            Route("/jobs/node", self.save_node, methods=["POST"]),
            Route("/jobs/node/form", self.panel_form),
            Route("/jobs/node/use-job-env", self.use_job_env, methods=["POST"]),
            Route("/jobs/add", self.add_node, methods=["POST"]),
            Route("/jobs/confirm-remove", self.confirm_remove),
            Route("/jobs/remove", self.remove_node, methods=["POST"]),
            Route("/jobs/preview", self.preview, methods=["POST"]),
            Route("/jobs/explain", self.explain, methods=["POST"]),
            Route("/jobs/expr/check", self.expr_check, methods=["POST"]),
            Route("/jobs/step/confirm-sql", self.confirm_to_sql),
            Route("/jobs/step/to-sql", self.to_sql, methods=["POST"]),
            Route("/jobs/script/compile", self.script_action, methods=["POST"]),
            Route("/jobs/script/convert", self.script_action, methods=["POST"]),
            Route("/jobs/script/revert", self.script_action, methods=["POST"]),
            Route("/jobs/script/compare", self.script_action, methods=["POST"]),
            Route("/jobs/script/test", self.script_action, methods=["POST"]),
            Route("/jobs/script/confirm-move", self.script_action),
            Route("/jobs/script/move", self.script_action, methods=["POST"]),
            Route("/jobs/validate", self.validate, methods=["POST"]),
            Route("/jobs/steps", self.steps),
            Route("/jobs/dryrun", self.dryrun, methods=["POST"]),
            Route("/jobs/run", self.run, methods=["POST"]),
            Route("/jobs/run/confirm", self.run_confirm, methods=["POST"]),
            Route("/jobs/apply/confirm", self.apply_confirm, methods=["POST"]),
            Route("/jobs/apply", self.apply, methods=["POST"]),
            Route("/jobs/task/{task_id}", self.task),
            Route("/jobs/task/{task_id}/stats", self.task_stats),
            Route("/jobs/task/{task_id}/log", self.task_log),
            Route("/jobs/yaml", self.yaml_view),
            Route("/jobs/download", self.download),
            Route("/jobs/mapping", self.mapping, methods=["GET"]),
            Route("/jobs/mapping/save", self.save_mapping, methods=["POST"]),
            Route("/jobs/meta/entities", self.entity_options),
            Route("/jobs/meta/attributes", self.attribute_options),
            Route("/jobs/upload", self.upload, methods=["POST"]),
            Route("/wizard", self.wizard),
            Route("/wizard/start", self.wizard_start, methods=["POST"]),
            Route("/wizard/target", self.wizard_target, methods=["GET", "POST"]),
            Route("/wizard/mapping", self.wizard_mapping, methods=["GET", "POST"]),
            Route("/wizard/match", self.wizard_match, methods=["GET", "POST"]),
            Route("/wizard/dryrun", self.wizard_dryrun),
            Route("/wizard/save", self.wizard_save, methods=["POST"]),
        ]


def _int_or_none(v: str | None) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except ValueError:
        return None


def read_only_writes(job: Job | None) -> list[tuple[str, str, str]]:
    """(diagram node id, label, data connection) for each read-only data connection a real
    run of the job would send through; the run refuses those."""
    from d365tool.jobs.models import DataverseFilesSource

    if job is None or job.local_only:
        return []
    items: list[tuple[str, str, Any]] = [
        (dag.dest_id(i), destination_label(job, i), d)
        for i, d in enumerate(job.destinations)
        if d.enabled
    ]
    items += [
        (f"source:{n}", f"source {n}", s)
        for n, s in job.sources.items()
        if isinstance(s, DataverseFilesSource)
    ]
    items += [(f"post:{i}", f"file action {i + 1}", a) for i, a in enumerate(job.post)]
    try:
        conns = load_data_connections()
    except ConfigError:
        return []
    return [
        (nid, where, n)
        for nid, where, item in items
        for n in writeguard.read_only_connections(writeguard.write_connections(item), conns)
    ]
