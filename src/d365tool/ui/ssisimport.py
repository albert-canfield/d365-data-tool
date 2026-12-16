"""Import SSIS projects from the Jobs page: a searchable picker over the jobs folder (and
extra folders the user adds), uploads (files, a whole folder, a .zip or .ispac), a preview
of what a project holds, and the import itself.

Sources are named by refs `<root id>:<relative path>`; the jobs folder's id is `jobs`, an
extra folder's id is derived from its path. Every ref resolves inside its root (no `..`,
no absolute paths, no symlink that leads out). Uploads land in `<jobs>/.ssis-uploads/`.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import time
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from d365tool import projects
from d365tool.importers.ssis.inventory import is_junk
from d365tool.ui import shell

if TYPE_CHECKING:
    from d365tool.ui.app import UI
    from d365tool.ui.designer import Designer

SSIS_FILES = (".slnx", ".sln", ".dtproj", ".dtsx", ".ispac")
ARCHIVES = (".zip", ".ispac")
PROJECT_FILES = frozenset({".slnx", ".sln", ".dtproj", ".dtsx", ".params", ".conmgr", ".database"})
UPLOAD_FILES = PROJECT_FILES | set(ARCHIVES)
KIND_ORDER = {"slnx": 0, "sln": 0, "dtproj": 1, "ispac": 2, "folder": 3, "dtsx": 4}
KIND_ICON = {
    "slnx": "layers",
    "sln": "layers",
    "dtproj": "package",
    "ispac": "package",
    "dtsx": "workflow",
    "folder": "folder",
}
SKIP_DIRS = frozenset({"bin", "obj", "node_modules", "logs", "__pycache__", "venv", "__macosx"})
UPLOADS = ".ssis-uploads"
MAX_BYTES = 200 * 1024 * 1024
MAX_FILES = 5000
MAX_INDEX = 5000
MAX_VISIT = 50_000
MAX_DEPTH = 8
INDEX_TTL = 120.0
RESULTS = 30
RECENT = 10
log = logging.getLogger(__name__)


class PickError(ValueError):
    """A source that can't be used (the message is shown on the page)."""


@dataclass
class Entry:
    root: str
    rel: str
    name: str
    folder: str
    kind: str
    size: int
    mtime: float

    @property
    def ref(self) -> str:
        return f"{self.root}:{self.rel}"


# roots and refs


def root_id(path: Path) -> str:
    return "r" + hashlib.sha1(str(path).encode()).hexdigest()[:8]


def extra_roots() -> list[Path]:
    raw = shell._read_state().get("ssis_roots") or []
    return [Path(p) for p in raw if isinstance(p, str)]


def _save_state(update: Any) -> None:
    data = dict(shell._read_state())
    update(data)
    path = shell._state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)
    shell._state_cache.pop(str(path), None)


def add_root(raw: str) -> Path:
    text = raw.strip()
    if not text:
        raise PickError("type a folder to search in")
    p = Path(text).expanduser()
    if not p.is_absolute():
        raise PickError(f"{text}: use a full path, e.g. ~/Documents")
    p = p.resolve()
    if not p.is_dir():
        raise PickError(f"{text}: not a folder")
    if p == Path(p.anchor):
        raise PickError("pick a folder, not the whole drive")
    roots = [str(x) for x in extra_roots()]
    if str(p) not in roots:
        _save_state(lambda d: d.__setitem__("ssis_roots", [*roots, str(p)]))
    return p


def remove_root(rid: str) -> None:
    keep = [str(p) for p in extra_roots() if root_id(p) != rid]
    _save_state(lambda d: d.__setitem__("ssis_roots", keep))


def recent_refs() -> list[str]:
    raw = shell._read_state().get("ssis_recent") or []
    return [r for r in raw if isinstance(r, str)]


def remember(ref: str) -> None:
    refs = [ref, *[r for r in recent_refs() if r != ref]][:RECENT]
    _save_state(lambda d: d.__setitem__("ssis_recent", refs))


def _safe_rel(rel: str) -> PurePosixPath:
    rel = rel.strip()
    pp = PurePosixPath(rel)
    if "\\" in rel or "\x00" in rel or pp.is_absolute() or ".." in pp.parts or rel.startswith("~"):
        raise PickError("path must stay inside the jobs folder")
    return pp


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


# index and search


class Index:
    """SSIS files and project folders under each root, rescanned after `INDEX_TTL`."""

    def __init__(self, jobs_root: Path) -> None:
        self.jobs_root = jobs_root
        self._cache: dict[str, tuple[float, list[Entry], bool]] = {}

    def roots(self) -> list[tuple[str, Path, str]]:
        """(id, path, label) of every root, the jobs folder first."""
        out = [("jobs", self.jobs_root, "jobs folder")]
        for p in extra_roots():
            out.append((root_id(p), p, str(p).replace(str(Path.home()), "~", 1)))
        return out

    def root(self, rid: str) -> tuple[Path, str]:
        for i, p, label in self.roots():
            if i == rid:
                return p, label
        raise PickError(f"'{rid}' is not one of the folders searched")

    def entries(self, refresh: bool = False) -> tuple[list[Entry], bool]:
        out: list[Entry] = []
        truncated = False
        now = time.monotonic()
        for rid, path, _ in self.roots():
            hit = self._cache.get(str(path))
            if refresh or hit is None or now - hit[0] > INDEX_TTL:
                found, cut = scan(rid, path)
                hit = (now, found, cut)
                self._cache[str(path)] = hit
            out += hit[1]
            truncated = truncated or hit[2]
        return out, truncated

    def resolve(self, ref: str) -> Path:
        """The file or folder a ref names, refusing anything outside its root."""
        rid, sep, rel = ref.partition(":")
        if not sep:
            rid, rel = "jobs", ref
        rel = rel.strip().rstrip("/")
        if not rel:
            raise PickError("pick a project, solution, package or folder, or upload a .zip")
        root, label = self.root(rid)
        pp = _safe_rel(rel)
        path = root.joinpath(*pp.parts)
        if not _inside(path, root):
            raise PickError(f"path must stay inside the {label}")
        if not path.exists():
            raise PickError(f"{rel}: not found")
        if path.is_file() and path.suffix.lower() not in SSIS_FILES:
            raise PickError(f"{rel}: expected a {', '.join(SSIS_FILES)} file or a folder")
        return path

    def ref_of(self, path: Path) -> str:
        for rid, root, _ in self.roots():
            try:
                rel = path.resolve().relative_to(root.resolve())
            except ValueError:
                continue
            return f"{rid}:{rel.as_posix()}"
        raise PickError(f"{path}: outside the folders searched")


def scan(rid: str, root: Path) -> tuple[list[Entry], bool]:
    """SSIS files under `root` and the folders holding projects or packages."""
    out: list[Entry] = []
    if not root.is_dir():
        return out, False
    real = root.resolve()
    visited = 0
    folders: set[str] = set()
    for d, dirs, files in os.walk(root, followlinks=False):
        here = Path(d)
        rel_dir = here.relative_to(root)
        depth = len(rel_dir.parts)
        dirs[:] = sorted(
            x
            for x in dirs
            if not x.startswith(".")
            and x.lower() not in SKIP_DIRS
            and depth < MAX_DEPTH
            and not (here / x).is_symlink()
        )
        visited += len(files) + len(dirs)
        if visited > MAX_VISIT or len(out) >= MAX_INDEX:
            return out, True
        holds_project = False
        folder = "" if not rel_dir.parts else rel_dir.as_posix()
        for f in sorted(files):
            suffix = Path(f).suffix.lower()
            if suffix not in SSIS_FILES or f.startswith(".") or is_junk(Path(f)):
                continue
            p = here / f
            if p.is_symlink() and not _inside(p, real):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            rel = f"{folder}/{f}" if folder else f
            out.append(Entry(rid, rel, f, folder, suffix[1:], st.st_size, st.st_mtime))
            holds_project = holds_project or suffix in (".dtproj", ".dtsx")
        if holds_project and folder and folder not in folders:
            folders.add(folder)
            parent = "" if len(rel_dir.parts) == 1 else rel_dir.parent.as_posix()
            out.append(Entry(rid, folder, rel_dir.name, parent, "folder", 0, here.stat().st_mtime))
    return out[:MAX_INDEX], len(out) > MAX_INDEX


def score(query: str, e: Entry) -> float | None:
    """Fuzzy match of every term in `query` against the name, then the path."""
    name = e.name.lower()
    path = f"{e.folder}/{e.name}".lower()
    total = 0.0
    for term in query.lower().split():
        if name.startswith(term):
            total += 150
        elif term in name:
            total += 100
        elif term in path:
            total += 60
        else:
            gaps = _subsequence(term, path)
            if gaps is None:
                return None
            total += max(5.0, 40 - gaps)
    return total


def _subsequence(term: str, text: str) -> int | None:
    pos, gaps, last = 0, 0, -1
    for ch in term:
        i = text.find(ch, pos)
        if i < 0:
            return None
        if last >= 0:
            gaps += i - last - 1
        last, pos = i, i + 1
    return gaps


def search(index: Index, query: str, refresh: bool = False) -> dict[str, Any]:
    entries, truncated = index.entries(refresh)
    recent = recent_refs()
    rank = {r: i for i, r in enumerate(recent)}
    known = {e.ref for e in entries}
    for ref in recent:  # e.g. uploads, which the scan doesn't visit
        if ref in known:
            continue
        try:
            path = index.resolve(ref)
            st = path.stat()
        except (PickError, OSError):
            continue
        rid, _, rel = ref.partition(":")
        parent = PurePosixPath(rel).parent.as_posix()
        kind = "folder" if path.is_dir() else path.suffix.lower()[1:]
        size = 0 if path.is_dir() else st.st_size
        folder = "" if parent == "." else parent
        entries = [*entries, Entry(rid, rel, path.name, folder, kind, size, st.st_mtime)]
    labels = {rid: label for rid, _, label in index.roots()}
    q = query.strip()
    scored: list[tuple[tuple[Any, ...], Entry]] = []
    for e in entries:
        s = score(q, e) if q else 0.0
        if s is None:
            continue
        key = (rank.get(e.ref, RECENT + 1), -s, KIND_ORDER.get(e.kind, 9), -e.mtime, e.rel)
        scored.append((key, e))
    scored.sort(key=lambda x: x[0])
    results = []
    for _, e in scored[:RESULTS]:
        folder = e.folder
        if e.root != "jobs":
            folder = f"{labels.get(e.root, '')}/{folder}".rstrip("/")
        results.append(
            {
                "ref": e.ref,
                "name": e.name,
                "folder": folder,
                "kind": e.kind,
                "icon": KIND_ICON.get(e.kind, "file"),
                "size": human_size(e.size) if e.kind != "folder" else "",
                "modified": datetime.fromtimestamp(e.mtime).strftime("%Y-%m-%d"),
                "recent": e.ref in rank,
            }
        )
    return {"results": results, "total": len(scored), "truncated": truncated}


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


# staging (uploads, archives, folders picked in the desktop app)


HASH_MARK = ".upload.sha256"
USED_MARK = ".imported.json"


def member_path(name: str) -> PurePosixPath | None:
    """An archive member's or uploaded file's relative path, Windows backslashes
    normalised; refuses absolute paths, drive letters and `..` (None for an empty path)."""
    rel = PurePosixPath(name.replace("\\", "/"))
    parts = [x for x in rel.parts if x not in ("", ".")]
    if (
        rel.is_absolute()
        or "\x00" in name
        or ".." in parts
        or (parts and re.match(r"^[A-Za-z]:", parts[0]))
    ):
        raise PickError(f"{name}: unsafe path")
    return PurePosixPath(*parts) if parts else None


def _junk(rel: PurePosixPath) -> bool:
    return is_junk(Path(rel.name)) or any(x.lower() == "__macosx" for x in rel.parts)


def _digest(files: list[tuple[PurePosixPath, bytes]]) -> str:
    h = hashlib.sha256()
    for rel, data in sorted(files, key=lambda f: f[0].as_posix()):
        h.update(rel.as_posix().encode() + b"\0" + str(len(data)).encode() + b"\0" + data)
    return h.hexdigest()


def _stage(jobs_root: Path, name: str, files: list[tuple[PurePosixPath, bytes]]) -> Path:
    """Write `files` under `.ssis-uploads/<name>`; an earlier upload with the same name and
    content is reused instead of making another copy."""
    if not files:
        raise PickError("no SSIS project files were found")
    digest = _digest(files)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-") or "ssis"
    base = jobs_root / UPLOADS
    dest, n = base / name, 1
    while dest.exists():
        try:
            if (dest / HASH_MARK).read_text(encoding="utf-8").strip() == digest:
                return dest
        except OSError:
            pass
        n += 1
        dest = base / f"{name}-{n}"
    dest.mkdir(parents=True)
    root = dest.resolve()
    try:
        for rel, data in files:
            target = dest.joinpath(*rel.parts)
            if not target.resolve().is_relative_to(root):
                raise PickError(f"{rel}: unsafe path")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (dest / HASH_MARK).write_text(digest, encoding="utf-8")
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


def read_archive(data: bytes, *, url_names: bool = False) -> list[tuple[PurePosixPath, bytes]]:
    """The files of a .zip (or .ispac, whose member names are URL-encoded), without the
    junk operating systems add (`__MACOSX/`, `._x`, `.DS_Store`, `Thumbs.db`, ...)."""
    if len(data) > MAX_BYTES:
        raise PickError("the archive is too large")
    out: list[tuple[PurePosixPath, bytes]] = []
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        members = [m for m in zf.infolist() if not m.is_dir()]
        if len(members) > MAX_FILES:
            raise PickError(f"the archive holds more than {MAX_FILES} files")
        for m in members:
            try:
                rel = member_path(unquote(m.filename) if url_names else m.filename)
            except PickError:
                raise PickError(f"{m.filename}: unsafe path in the archive") from None
            if rel is None or _junk(rel):
                continue
            total += m.file_size
            if total > MAX_BYTES:
                raise PickError("the archive is too large once unpacked")
            out.append((rel, zf.read(m)))
    return out


def stage_archive(jobs_root: Path, name: str, data: bytes) -> Path:
    files = read_archive(data, url_names=name.lower().endswith(".ispac"))
    return _stage(jobs_root, Path(name).stem, files)


def stage_files(jobs_root: Path, items: list[tuple[str, bytes]]) -> Path:
    """Stage uploaded files (relative path, content); a folder upload (one common top
    folder) is named after that folder and written without it."""
    if not items:
        raise PickError("no files were uploaded")
    if len(items) > MAX_FILES:
        raise PickError(f"more than {MAX_FILES} files")
    files: list[tuple[PurePosixPath, bytes]] = []
    total = 0
    for raw, data in items:
        rel = member_path(raw)
        if rel is None or _junk(rel):
            continue
        if rel.suffix.lower() not in PROJECT_FILES:
            allowed = ", ".join(sorted(PROJECT_FILES))
            raise PickError(f"{rel.name}: not an SSIS project file ({allowed})")
        total += len(data)
        if total > MAX_BYTES:
            raise PickError("the upload is too large")
        files.append((rel, data))
    if not files:
        raise PickError("no SSIS project files were uploaded")
    tops = {rel.parts[0] for rel, _ in files}
    folder = len(tops) == 1 and all(len(rel.parts) > 1 for rel, _ in files)
    if folder:
        name = next(iter(tops))
        files = [(PurePosixPath(*rel.parts[1:]), d) for rel, d in files]
    else:
        projects = [r.stem for r, _ in files if r.suffix.lower() in (".slnx", ".sln", ".dtproj")]
        name = projects[0] if projects else files[0][0].stem
    return _stage(jobs_root, name, files)


def _collect_tree(src: Path, depth: int = 4) -> list[tuple[PurePosixPath, bytes]]:
    """The project files under `src` (no symlinks, junk or build output; capped)."""
    out: list[tuple[PurePosixPath, bytes]] = []
    total = 0
    for d, dirs, files in os.walk(src, followlinks=False):
        here = Path(d)
        rel = here.relative_to(src)
        dirs[:] = [
            x
            for x in dirs
            if not x.startswith(".") and x.lower() not in SKIP_DIRS and len(rel.parts) < depth
        ]
        for f in files:
            p = here / f
            if p.suffix.lower() not in PROJECT_FILES or p.is_symlink() or is_junk(p):
                continue
            total += p.stat().st_size
            if len(out) >= MAX_FILES or total > MAX_BYTES:
                raise PickError("the folder is too large to copy")
            out.append((PurePosixPath(*rel.parts, f), p.read_bytes()))
    return out


def stage_local(src: Path, jobs_root: Path) -> Path:
    """Copy a file or folder picked in the desktop app into the jobs folder's staging
    area; returns what to import (the copied file, or the folder)."""
    src = Path(src).expanduser().resolve()
    if not src.exists():
        raise PickError(f"{src}: not found")
    suffix = src.suffix.lower()
    if src.is_dir():
        files = _collect_tree(src)
        if not files:
            raise PickError(f"{src.name}: no SSIS project files in this folder")
        return _stage(jobs_root, src.name, files)
    if suffix in ARCHIVES:
        return stage_archive(jobs_root, src.name, src.read_bytes())
    if suffix not in SSIS_FILES:
        raise PickError(f"{src.name}: expected {', '.join(SSIS_FILES)}, .zip or a folder")
    if suffix == ".dtsx":
        sibs = [*src.parent.glob("*.params"), *src.parent.glob("*.conmgr")]
        files = [(PurePosixPath(p.name), p.read_bytes()) for p in [src, *sibs] if not is_junk(p)]
    else:
        files = _collect_tree(src.parent)
    return _stage(jobs_root, src.stem, files) / src.name


def staging_root(jobs_root: Path, path: Path) -> Path | None:
    """The `.ssis-uploads/<name>` folder `path` lies in, if any."""
    base = (jobs_root / UPLOADS).resolve()
    try:
        rel = path.resolve().relative_to(base)
    except ValueError:
        return None
    return base / rel.parts[0] if rel.parts else None


def discard_upload(jobs_root: Path, path: Path) -> bool:
    """Remove the staging folder of an upload that could not be used (never one an
    import already came from)."""
    top = staging_root(jobs_root, path)
    if top is None or (top / USED_MARK).exists() or not top.is_dir():
        return False
    shutil.rmtree(top, ignore_errors=True)
    return True


def mark_used(jobs_root: Path, path: Path, out: str) -> None:
    top = staging_root(jobs_root, path)
    if top is not None and top.is_dir():
        (top / USED_MARK).write_text(json.dumps({"out": out, "at": time.time()}), "utf-8")


def uploads(jobs_root: Path) -> list[dict[str, Any]]:
    """The staging folders, with their size and the import each one was the source of."""
    base = jobs_root / UPLOADS
    out = []
    if not base.is_dir():
        return out
    for d in sorted(base.iterdir(), key=lambda p: p.name.lower()):
        if not d.is_dir() or d.is_symlink():
            continue
        size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file() and not f.is_symlink())
        try:
            used = json.loads((d / USED_MARK).read_text(encoding="utf-8")).get("out")
        except (OSError, ValueError):
            used = None
        out.append(
            {
                "name": d.name,
                "size": human_size(size),
                "bytes": size,
                "modified": datetime.fromtimestamp(d.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                "used": used,
            }
        )
    return out


# preview


def preview_of(path: Path) -> dict[str, Any]:
    """What a source holds (read-only parsing, nothing converted)."""
    from d365tool.importers.ssis.inventory import load_project

    project = load_project(path)
    packages = []
    conns: dict[str, dict[str, Any]] = {}
    params: dict[str, dict[str, Any]] = {}
    for cm in project.connection_managers:
        conns[cm.name] = {"name": cm.name, "type": cm.creation_name, "scope": "project"}
    for p in project.parameters:
        params[f"{p.scope}.{p.name}"] = {**asdict(p), "where": "project"}
    for pkg in project.packages:
        packages.append(
            {
                "name": pkg.name,
                "file": pkg.path.name,
                "data_flows": len(pkg.data_flows()),
                "tasks": len(pkg.executables()),
                "connections": len(pkg.connection_managers),
            }
        )
        for cm in pkg.connection_managers:
            conns.setdefault(
                cm.name, {"name": cm.name, "type": cm.creation_name, "scope": pkg.name}
            )
        for p in pkg.parameters:
            params.setdefault(f"{p.scope}.{p.name}", {**asdict(p), "where": pkg.name})
    return {
        "name": project.name,
        "packages": packages,
        "connections": sorted(conns.values(), key=lambda c: c["name"].lower()),
        "params": list(params.values()),
        "data_flows": sum(p["data_flows"] for p in packages),
        "version": project.product_version,
    }


# routes


class SsisImport:
    """The Jobs page's Import SSIS panel."""

    def __init__(self, ui: UI, designer: Designer) -> None:
        self.ui = ui
        self.designer = designer
        self.index = Index(designer.ws.root)
        ui.templates.env.globals["ssis_picker"] = self.picker_ctx

    @property
    def jobs_root(self) -> Path:
        return self.designer.ws.root

    def routes(self) -> list[Route]:
        return [
            Route("/jobs/ssis/search", self.search, methods=["GET"]),
            Route("/jobs/ssis/preview", self.preview, methods=["POST"]),
            Route("/jobs/ssis/upload", self.upload, methods=["POST"]),
            Route("/jobs/ssis/roots", self.roots, methods=["POST"]),
            Route("/jobs/ssis/uploads", self.uploads, methods=["GET"]),
            Route("/jobs/ssis/uploads/clean", self.clean_uploads, methods=["POST"]),
            Route("/jobs/import-ssis", self.import_ssis, methods=["POST"]),
        ]

    def picker_ctx(self) -> dict[str, Any]:
        """Suggestions and folders for the picker's first render."""
        try:
            found = search(self.index, "")
        except OSError:
            found = {"results": [], "total": 0, "truncated": False}
        return {**found, "roots": self.index.roots()}

    async def _form(self, request: Request) -> FormData:
        form = await request.form(max_files=MAX_FILES + 5, max_fields=MAX_FILES + 50)
        sent = request.headers.get("x-csrf-token") or str(form.get("csrf") or "")
        if not secrets.compare_digest(sent.encode(), self.ui.token.encode()):
            raise HTTPException(403, "Missing or invalid CSRF token")
        return form

    def _error(self, request: Request, msg: str) -> Response:
        return self.ui.render(request, "_error.html", message=f"SSIS import: {msg}")

    async def search(self, request: Request) -> Response:
        q = request.query_params.get("q", "")[:200]
        refresh = request.query_params.get("refresh") == "1"
        return JSONResponse(await asyncio.to_thread(search, self.index, q, refresh))

    async def _card(self, request: Request, ref: str, path: Path) -> Response:
        try:
            info = await asyncio.to_thread(preview_of, path)
        except Exception as e:  # noqa: BLE001 - parse problems are shown on the card
            return self._error(request, str(e))
        return self.ui.render(
            request,
            "_ssis_preview.html",
            ref=ref,
            info=info,
            source=ref.partition(":")[2] if ref.startswith("jobs:") else str(path),
            out=f"imported/{_out_stem(path)}/",
        )

    async def preview(self, request: Request) -> Response:
        form = await self._form(request)
        try:
            ref, path = await asyncio.to_thread(self._source, form)
        except (PickError, OSError, zipfile.BadZipFile) as e:
            return self._error(request, str(e))
        return await self._card(request, ref, path)

    def _source(self, form: FormData) -> tuple[str, Path]:
        """The ref and path a form names; an archive is unpacked into the staging area."""
        ref = str(form.get("ref") or "")
        if not ref and form.get("path") is not None:
            ref = f"jobs:{form.get('path')}"
        path = self.index.resolve(ref)
        if path.is_file() and path.suffix.lower() == ".ispac":
            path = stage_archive(self.jobs_root, path.name, path.read_bytes())
            ref = self.index.ref_of(path)
        return ref if ":" in ref else f"jobs:{ref}", path

    async def upload(self, request: Request) -> Response:
        form = await self._form(request)
        try:
            path = await self._stage_upload(form)
            ref = self.index.ref_of(path)
        except (PickError, OSError, zipfile.BadZipFile) as e:
            return self._error(request, str(e))
        try:
            await asyncio.to_thread(preview_of, path)
        except Exception as e:  # noqa: BLE001 - an upload that isn't a project is dropped
            log.warning("SSIS upload %s can't be read: %s", path, e)
            discard_upload(self.jobs_root, path)
            return self._error(request, str(e))
        return await self._card(request, ref, path)

    async def _stage_upload(self, form: FormData) -> Path:
        files = [f for f in form.getlist("files") if isinstance(f, UploadFile) and f.filename]
        zip_up = form.get("zip")
        if isinstance(zip_up, UploadFile) and zip_up.filename:
            files.insert(0, zip_up)
        if not files:
            raise PickError("no files were uploaded")
        paths = [str(p) for p in form.getlist("paths")]
        first = files[0].filename or ""
        if len(files) == 1 and Path(first).suffix.lower() in ARCHIVES:
            data = await files[0].read()
            return await asyncio.to_thread(stage_archive, self.jobs_root, first, data)
        items = []
        total = 0
        for i, f in enumerate(files):
            data = await f.read()
            total += len(data)
            if total > MAX_BYTES:
                raise PickError("the upload is too large")
            items.append((paths[i] if i < len(paths) and paths[i] else f.filename or "", data))
        return await asyncio.to_thread(stage_files, self.jobs_root, items)

    async def roots(self, request: Request) -> Response:
        form = await self._form(request)
        error = None
        try:
            if form.get("remove"):
                remove_root(str(form.get("remove")))
            else:
                add_root(str(form.get("path") or ""))
        except PickError as e:
            error = str(e)
        sp = await asyncio.to_thread(self.picker_ctx)
        return self.ui.render(request, "_ssis_roots.html", sp=sp, roots_error=error)

    async def import_ssis(self, request: Request) -> Response:
        from d365tool.importers.ssis import SsisParseError, import_ssis

        form = await self._form(request)
        src: Path | None = None
        try:
            zip_up = form.get("zip")
            if isinstance(zip_up, UploadFile) and zip_up.filename:
                src = await self._stage_upload(form)
                ref = self.index.ref_of(src)
            else:
                ref, src = await asyncio.to_thread(self._source, form)
            out = self._destination(form, src)
            files = str(form.get("files_folder") or "").strip() or None
            result = await asyncio.to_thread(import_ssis, src, out, False, files)
        except (PickError, SsisParseError, ValueError, zipfile.BadZipFile, OSError) as e:
            log.warning("SSIS import failed: %s", e)
            if src is not None and not form.get("dest"):
                discard_upload(self.jobs_root, src)
            return self._error(request, str(e))
        ws = self.designer.ws
        entry = ws.registry.add(out)

        def shown_path(p: Path) -> str:
            r = p.resolve()
            return r.relative_to(ws.root).as_posix() if r.is_relative_to(ws.root) else str(r)

        shown = shown_path(out)
        mark_used(self.jobs_root, src, shown)
        remember(ref)
        created = [(f.job.job, ws.ref(f.file), len(f.job.todo)) for f in result.flows if f.file]
        flows = [ws.ref(p) for p in result.control_flows]
        return self.ui.render(
            request,
            "_ssis_result.html",
            created=created,
            flows=flows,
            out=shown,
            report=shown_path(result.report) if result.report else None,
            project=result.project.name,
            project_id=entry.id,
            files_folder=result.files_folder,
        )

    def _destination(self, form: FormData, src: Path) -> Path:
        """The folder to import into: the one chosen, else a new `imported/<name>` folder."""
        dest = str(form.get("dest") or "").strip()
        if dest:
            p = Path(dest).expanduser()
            if not p.is_absolute():
                raise PickError("give the destination folder's full path")
            if not projects.allowed_folder(p, self.designer.ws.registry):
                raise PickError(
                    "choose the destination with Choose folder (folders outside your home "
                    "folder need the desktop app's folder dialog)"
                )
            p = p.resolve()
            if p.exists() and not p.is_dir():
                raise PickError(f"{p} is a file, not a folder")
            return p
        base = self.jobs_root / "imported"
        stem = _out_stem(src)
        out, n = base / stem, 1
        while out.exists():
            n += 1
            out = base / f"{stem}-{n}"
        return out

    async def uploads(self, request: Request) -> Response:
        items = await asyncio.to_thread(uploads, self.jobs_root)
        return self.ui.render(request, "_ssis_uploads.html", items=items)

    async def clean_uploads(self, request: Request) -> Response:
        form = await self._form(request)
        names = {str(n) for n in form.getlist("name")}
        base = self.jobs_root / UPLOADS

        def clean() -> tuple[list[dict[str, Any]], list[str]]:
            removed = []
            for item in uploads(self.jobs_root):
                if item["name"] in names:
                    shutil.rmtree(base / item["name"], ignore_errors=True)
                    removed.append(item["name"])
            return uploads(self.jobs_root), removed

        items, removed = await asyncio.to_thread(clean)
        return self.ui.render(request, "_ssis_uploads.html", items=items, removed=removed)


def _out_stem(src: Path) -> str:
    from d365tool.importers.ssis.convert import slug

    return slug(src.stem if src.is_file() else src.name, "-")
