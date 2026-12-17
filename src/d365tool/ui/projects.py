"""Project folders in the UI: the project list (add, remove, settings, re-import) and the
server-side folder browser used wherever a folder is chosen in a plain browser.

The browser can only list folders under the user's home folder, or inside a project when a
choice is limited to it; paths outside are refused, and symbolic links are not followed.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from d365tool import projects
from d365tool.ui.workspace import PathError

MAX_DIRS = 500


class BrowseError(ValueError):
    """A folder outside what the browser may show, or one that can't be listed."""


def home() -> Path:
    return Path.home().resolve()


def inside_dir(root: Path, raw: str | None) -> Path:
    """The folder `raw` names (absolute, or relative to `root`), refused when it is not an
    existing folder inside `root`."""
    root = root.resolve()
    if not raw:
        return root
    if "\x00" in raw:
        raise BrowseError("invalid path")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = root / p
    for part in p.parts:
        if part == "..":
            raise BrowseError("that folder is outside the area you can browse")
    try:
        resolved = p.resolve()
    except OSError as e:
        raise BrowseError(str(e)) from e
    if not resolved.is_relative_to(root):
        raise BrowseError("that folder is outside the area you can browse")
    if not resolved.is_dir():
        raise BrowseError("no such folder")
    return resolved


def list_dirs(folder: Path) -> list[Path]:
    out = []
    try:
        entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except OSError as e:
        raise BrowseError(f"can't list {folder}: {e.strerror or e}") from e
    for p in entries:
        if p.name.startswith(".") or p.is_symlink():
            continue
        try:
            if p.is_dir():
                out.append(p)
        except OSError:
            continue
        if len(out) >= MAX_DIRS:
            break
    return out


def crumbs(root: Path, folder: Path, root_label: str) -> list[tuple[str, str]]:
    out = [(root_label, str(root))]
    cur = root
    for part in folder.relative_to(root).parts:
        cur = cur / part
        out.append((part, str(cur)))
    return out


def make_dir(parent: Path, name: str) -> Path:
    name = (name or "").strip()
    if not projects.FOLDER_NAME_RE.match(name) or name.rstrip(". ") != name:
        raise BrowseError("Folder names use letters, digits, spaces, '.', '_' and '-'.")
    target = parent / name
    if target.exists():
        raise BrowseError(f"{name} already exists")
    target.mkdir()
    return target


class ProjectsPage:
    def __init__(self, ui: Any, designer: Any) -> None:
        self.ui = ui
        self.designer = designer
        self.ws = designer.ws

    def routes(self) -> list[Route]:
        return [
            Route("/projects/browse", self.browse),
            Route("/projects/mkdir", self.mkdir, methods=["POST"]),
            Route("/projects/relpath", self.relpath),
            Route("/projects/add", self.add, methods=["POST"]),
            Route("/projects/confirm-remove", self.confirm_remove),
            Route("/projects/remove", self.remove, methods=["POST"]),
            Route("/projects/settings", self.save_settings, methods=["POST"]),
            Route("/projects/confirm-reimport", self.confirm_reimport),
            Route("/projects/reimport", self.reimport, methods=["POST"]),
        ]

    # plumbing

    def project(self, request: Request) -> projects.ProjectEntry:
        pid = request.query_params.get("project") or ""
        e = self.ws.registry.get(pid)
        if e is None:
            raise HTTPException(404, f"unknown project {pid!r}")
        return e

    def job_ref(self, request: Request) -> str | None:
        ref = request.query_params.get("job") or request.query_params.get("flow") or None
        if ref is None:
            return None
        try:
            self.ws.resolve(ref)
        except PathError as e:
            raise HTTPException(400, str(e)) from e
        return ref

    def area(self, request: Request) -> tuple[Path, str, str | None]:
        """(root the browser may show, its label, the job ref relative paths are for)."""
        q = request.query_params
        ref = self.job_ref(request)
        if q.get("scope") == "project":
            if ref is not None:
                root = self.ws.home_for(ref)
            elif q.get("project"):
                root = Path(self.project(request).path)
            else:
                root = self.ws.root
            return root.resolve(), "Project", ref
        return home(), "Home", ref

    # folder browser

    async def browse(
        self, request: Request, error: str | None = None, path: str | None = None
    ) -> Response:
        root, label, ref = self.area(request)
        q = request.query_params
        try:
            folder = inside_dir(root, path or q.get("path"))
        except BrowseError as e:
            error = error or str(e)
            folder = root
        try:
            dirs = list_dirs(folder)
        except BrowseError as e:
            error, dirs = error or str(e), []
        rel = None
        if ref is not None:
            inside = folder.is_relative_to(self.ws.home_for(ref).resolve())
            rel = _rel_or_abs(folder, self.ws.base_dir(ref)) if inside else str(folder)
        keep = {k: v for k, v in q.items() if k in ("scope", "job", "flow", "project", "outside")}
        return self.ui.render(
            request,
            "_folder_browser.html",
            root=root,
            folder=folder,
            dirs=dirs,
            crumbs=crumbs(root, folder, label),
            rel=rel,
            keep=keep,
            scope=q.get("scope") or "home",
            can_outside=q.get("outside") == "1" and q.get("scope") == "project",
            error=error,
        )

    async def mkdir(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        root, _, _ = self.area(request)
        try:
            parent = inside_dir(root, request.query_params.get("path"))
            made = await asyncio.to_thread(make_dir, parent, str(form.get("name") or ""))
        except (BrowseError, OSError) as e:
            return await self.browse(request, error=str(e))
        return await self.browse(request, path=str(made))

    async def relpath(self, request: Request) -> Response:
        """A picked folder written relative to the job (and whether it is in the project)."""
        ref = self.job_ref(request)
        raw = request.query_params.get("path") or ""
        if ref is None or not raw:
            raise HTTPException(400, "job and path are required")
        target = Path(raw).expanduser()
        if not target.is_absolute():
            raise HTTPException(400, "an absolute path is required")
        target = Path(os.path.normpath(target))
        base = self.ws.base_dir(ref)
        proj = self.ws.home_for(ref).resolve()
        inside = target.resolve().is_relative_to(proj)
        rel = _rel_or_abs(target, base) if inside else str(target)
        return JSONResponse({"rel": rel, "inside": inside, "path": str(target)})

    # the project list

    async def add(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        raw = str(form.get("path") or "").strip()
        error = None
        if not raw:
            error = "Choose a folder to add."
        elif not Path(raw).expanduser().is_absolute():
            error = "Give the folder's full path."
        elif not projects.allowed_folder(raw, self.ws.registry):
            error = (
                "Pick that folder with Choose folder (folders outside your home folder need "
                "the desktop app's folder dialog)."
            )
        if error is None:
            try:
                e = self.ws.registry.add(raw, str(form.get("name") or "").strip() or None)
            except projects.ProjectError as err:
                error = str(err)
        if error is not None:
            return await self.designer.workspace(request, error=f"Add project: {error}")
        return self.designer.redirect(request, self.designer.url("/jobs", project=e.id))

    async def confirm_remove(self, request: Request) -> Response:
        e = self.project(request)
        return self.ui.render(
            request,
            "_confirm.html",
            message=f"Remove {e.name} from the project list? Its folder and files stay where "
            f"they are ({e.path}); add it again any time.",
            action=self.designer.url("/projects/remove", project=e.id),
            label="Remove from list",
        )

    async def remove(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        e = self.project(request)
        self.ws.registry.remove(e.id)
        return self.designer.redirect(request, "/jobs")

    async def save_settings(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        e = self.project(request)
        folder = Path(e.path)
        try:
            s = projects.load_settings(folder)
            name = str(form.get("name") or "").strip()
            s.name = name or s.name
            s.files_folder = projects.check_files_folder(
                str(form.get("files_folder") or projects.DEFAULT_FILES_FOLDER)
            )
            s.profile = str(form.get("profile") or "").strip() or None
            if "environment" in form:
                s.environment = str(form.get("environment") or "").strip() or None
            projects.save_settings(folder, s)
            if name and name != e.name:
                self.ws.registry.rename(e.id, name)
        except (projects.ProjectError, ValueError) as err:
            return await self.designer.workspace(request, error=f"Project settings: {err}")
        return self.designer.redirect(
            request, self.designer.url("/jobs", project=e.id, saved="settings")
        )

    async def confirm_reimport(self, request: Request) -> Response:
        e = self.project(request)
        try:
            s = projects.load_settings(Path(e.path))
        except projects.ProjectError as err:
            return self.ui.error(request, str(err))
        if not s.source:
            return self.ui.error(request, f"{e.name} was not imported from SSIS.")
        return self.ui.render(
            request,
            "_confirm.html",
            message=f"Import {s.source} again into {e.path}? Jobs, flows and scripts the "
            "import writes are replaced (their previous content is kept as a version); other "
            "files, such as your data files, are left alone.",
            action=self.designer.url("/projects/reimport", project=e.id),
            label="Re-import",
        )

    async def reimport(self, request: Request) -> Response:
        from d365tool.importers.ssis import SsisParseError
        from d365tool.importers.ssis.refresh import reimport_project

        await self.ui.check_csrf(request)
        e = self.project(request)
        try:
            summary = await asyncio.to_thread(reimport_project, Path(e.path))
        except (projects.ProjectError, SsisParseError, ValueError, OSError) as err:
            return self.ui.error(request, f"Re-import: {err}")
        return self.ui.render(
            request,
            "_reimport_result.html",
            s=summary,
            project=e,
            refs={p: _try_ref(self.ws, Path(e.path) / p) for p in summary.added + summary.changed},
        )


def _rel_or_abs(target: Path, base: Path) -> str:
    """`target` relative to `base` for a job file; absolute when on another drive."""
    try:
        return Path(os.path.relpath(target, base)).as_posix()
    except ValueError:
        return str(target)


def _try_ref(ws: Any, path: Path) -> str | None:
    if path.suffix.lower() not in (".yaml", ".yml"):
        return None
    try:
        return ws.ref(path)
    except ValueError:
        return None
