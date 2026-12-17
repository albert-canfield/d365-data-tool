"""The Jobs page as a folder explorer: the jobs folder and each listed project outside it,
their sub-folders that hold jobs or flows (any depth), and the `?folder=` refs that open one.

Folder refs follow job refs: "" is the jobs folder, `a/b` a folder inside it, `@<project>`
a listed project outside it and `@<project>/a/b` a folder inside that. A ref is only
accepted when it names a folder the tree shows or an existing folder inside one of those
roots (no `..`, absolute paths, hidden folders or symbolic links).

Each folder in the panel has a menu (`target` says which kind of folder a ref names). Plain
folders can be renamed, and deleted only while they hold no files at all.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlencode

from d365tool import projects
from d365tool.oscompat import is_dataless
from d365tool.ui.workspace import (
    JOB_SUFFIXES,
    MAX_DEPTH,
    PROJECT_PREFIX,
    JobEntry,
    PathError,
    Workspace,
)

ROOT_NAME = "Jobs"
MAX_DIRS = 2000
MAX_CHECK = 2000  # entries an empty-folder check looks at before giving up
# Files the operating system leaves in folders; they don't stop an empty folder being deleted.
OS_LITTER = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})


class FolderError(ValueError):
    """A `?folder=` ref that names no folder the Jobs page can show."""


@dataclass
class Row:
    entry: JobEntry
    path: Path
    group: str
    rel: str  # file path inside its group root
    folder: str  # folder path inside its group root ("" at the top)
    mtime: float | None = None


@dataclass
class Folder:
    ref: str
    name: str
    path: Path
    group: str  # "" for the jobs folder, "@<id>" for a project outside it
    rel: str  # folder path inside the group root ("" for the root itself)
    jobs: int = 0
    flows: int = 0
    cloud: int = 0  # cloud-only files and folders below, still downloading
    downloading: bool = False  # the folder itself is cloud-only
    mtime: float | None = None
    project: dict[str, Any] | None = None  # the listed project whose folder this is
    missing: bool = False
    children: dict[str, Folder] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return self.jobs + self.flows

    @property
    def key(self) -> str:
        """An HTML id for the folder."""
        digest = hashlib.sha1(self.ref.encode("utf-8")).hexdigest()[:10]
        return "f" + digest

    @property
    def subfolders(self) -> list[Folder]:
        return sorted(self.children.values(), key=lambda f: f.name.lower())

    def parent_ref(self) -> str | None:
        """The folder one level up (None at the top of a group)."""
        if not self.rel:
            return None
        up = self.rel.rpartition("/")[0]
        if self.group:
            return f"{self.group}/{up}" if up else self.group
        return up

    def contains(self, other: Folder) -> bool:
        return other.group == self.group and (
            not self.rel or other.rel == self.rel or other.rel.startswith(self.rel + "/")
        )


@dataclass
class Tree:
    groups: list[Folder]
    rows: list[Row]
    by_ref: dict[str, Folder] = field(default_factory=dict)
    projects: dict[str, dict[str, Any]] = field(default_factory=dict)  # by folder path

    def find(self, ref: str) -> Folder | None:
        return self.by_ref.get(ref)

    def direct(self, f: Folder) -> list[Row]:
        return sorted(
            (r for r in self.rows if r.group == f.group and r.folder == f.rel),
            key=lambda r: (r.entry.name.lower(), r.entry.kind),
        )

    def below(self, f: Folder) -> list[Row]:
        """Every row in the folder and its sub-folders."""
        pre = f.rel + "/" if f.rel else ""
        return sorted(
            (
                r
                for r in self.rows
                if r.group == f.group and (r.folder == f.rel or r.folder.startswith(pre))
            ),
            key=lambda r: (r.entry.name.lower(), r.entry.kind),
        )

    def trail(self, f: Folder) -> list[Folder]:
        """The folder and the folders above it, from the top of its group."""
        out = [f]
        while (up := out[0].parent_ref()) is not None:
            p = self.find(up)
            if p is None:
                break
            out.insert(0, p)
        return out

    def project_for(self, f: Folder) -> Folder | None:
        """The most specific folder at or above `f` that is a listed project."""
        for node in reversed(self.trail(f)):
            if node.project is not None:
                return node
        return None


def norm_ref(raw: str | None) -> str:
    """A `?folder=` value tidied: no surrounding slashes; "." and "/" mean the jobs folder."""
    ref = (raw or "").strip().strip("/")
    return "" if ref == "." else ref


def split_ref(ref: str) -> tuple[str, str]:
    """(group, path inside it)."""
    if ref.startswith(PROJECT_PREFIX):
        group, _, rest = ref.partition("/")
        return group, rest
    return "", ref


def _check_rel(rel: str) -> None:
    if "\x00" in rel or "\\" in rel or re.match(r"^[A-Za-z]:", rel) or rel.startswith("~"):
        raise FolderError("invalid folder")
    pp = PurePosixPath(rel)
    if pp.is_absolute() or any(p in ("..", ".") or p.startswith(".") for p in pp.parts):
        raise FolderError("that folder is outside the jobs folder")


def build(ws: Workspace, plist: list[dict[str, Any]]) -> Tree:
    """The tree for the jobs folder and every listed project outside it (blocking I/O)."""
    root = Folder("", ROOT_NAME, ws.root, "", "")
    groups = [root]
    by_path = {str(p["path"]): p for p in plist}
    for p in plist:
        path = Path(p["path"])
        if path.is_relative_to(ws.root):
            if not p["exists"]:
                groups.append(_project_group(p, path, missing=True))
            continue
        groups.append(_project_group(p, path, missing=not p["exists"]))
    tree = Tree(groups, [], projects=by_path)
    for g in groups:
        tree.by_ref[g.ref] = g
    seen: set[str] = set()
    # The most specific root claims a file first (a project folder inside another).
    for g in sorted(groups, key=lambda g: -len(g.path.parts)):
        if g.missing:
            continue
        mtimes, dirs = _scan(g.path)
        pid = g.group[1:] if g.group else None
        for e in ws.jobs(pid) + ws.flows(pid):
            try:
                path = ws.resolve(e.ref)
            except PathError:
                continue
            if str(path) in seen or not path.is_relative_to(g.path):
                continue
            seen.add(str(path))
            rel = path.relative_to(g.path).as_posix()
            folder = rel.rpartition("/")[0]
            row = Row(e, path, g.group, rel, folder, mtimes.get(str(path)))
            tree.rows.append(row)
            node = _node(tree, g, folder)
            for n in tree.trail(node):
                if e.kind == "flow":
                    n.flows += 1
                else:
                    n.jobs += 1
                if e.cloud:
                    n.cloud += 1
                if row.mtime and (n.mtime is None or row.mtime > n.mtime):
                    n.mtime = row.mtime
        for rel, (mtime, cloud) in dirs.items():
            node = _node(tree, g, rel)
            if node.mtime is None or mtime > node.mtime:
                node.mtime = mtime
            if cloud:
                node.downloading = True
                for n in tree.trail(node):
                    n.cloud += 1
    for f in tree.by_ref.values():
        if f.project is None and f.rel:
            f.project = by_path.get(str(f.path))
    return tree


def _project_group(p: dict[str, Any], path: Path, *, missing: bool) -> Folder:
    g = f"{PROJECT_PREFIX}{p['id']}"
    return Folder(g, str(p["name"]), path, g, "", project=p, missing=missing)


def _node(tree: Tree, g: Folder, rel: str) -> Folder:
    """The folder `rel` inside group `g`, made (with the folders above it) when missing."""
    node = g
    parts = [p for p in rel.split("/") if p]
    for i, part in enumerate(parts):
        child = node.children.get(part)
        if child is None:
            sub = "/".join(parts[: i + 1])
            ref = f"{g.group}/{sub}" if g.group else sub
            path = g.path.joinpath(*parts[: i + 1])
            child = Folder(ref, part, path, g.group, sub, project=tree.projects.get(str(path)))
            node.children[part] = child
            tree.by_ref[ref] = child
        node = child
    return node


def _scan(root: Path) -> tuple[dict[str, float], dict[str, tuple[float, bool]]]:
    """Job file modification times, and the folders the tree shows even without jobs in
    them: cloud-only folders (still downloading) and empty ones (just made). The same depth
    and skips as the jobs listing."""
    mtimes: dict[str, float] = {}
    dirs: dict[str, tuple[float, bool]] = {}
    count = 0

    def walk(d: Path, rel: str, depth: int) -> None:
        nonlocal count
        try:
            entries = sorted(os.scandir(d), key=lambda x: x.name.lower())
        except OSError:
            return
        visible = 0
        for x in entries:
            if x.name.startswith("."):
                continue
            visible += 1
            try:
                if x.is_symlink():
                    continue
                if x.is_dir():
                    if depth >= MAX_DEPTH or x.name == "logs" or count >= MAX_DIRS:
                        continue
                    count += 1
                    sub = f"{rel}/{x.name}" if rel else x.name
                    if is_dataless(x.path):
                        dirs[sub] = (x.stat().st_mtime, True)
                    else:
                        walk(Path(x.path), sub, depth + 1)
                elif x.name.lower().endswith(JOB_SUFFIXES):
                    mtimes[x.path] = x.stat().st_mtime
            except OSError:
                continue
        if rel and not visible:
            try:
                dirs[rel] = (d.stat().st_mtime, False)
            except OSError:
                pass

    if root.is_dir():
        walk(root, "", 0)
    return mtimes, dirs


def locate(ws: Workspace, raw: str | None) -> Path:
    """The existing folder a ref names, inside the jobs folder or a listed project."""
    group, rel = split_ref(norm_ref(raw))
    if group:
        try:
            e = ws.project(group[1:])
        except PathError as err:
            raise FolderError(str(err)[:120]) from err
        if e is None:
            raise FolderError("unknown project")
        top = Path(e.path)
    else:
        top = ws.root
    _check_rel(rel)
    path = top.joinpath(*PurePosixPath(rel).parts) if rel else top
    try:
        for p in [path, *path.parents]:
            if p == top:
                break
            if p.is_symlink():
                raise FolderError("symbolic links are not followed")
        ok = path.is_dir() and path.resolve().is_relative_to(top.resolve())
    except OSError:
        ok = False
    if not ok:
        raise FolderError(f"no folder {(rel or '.')[:80]!r} in {top.name or top}")
    return path


def resolve(ws: Workspace, tree: Tree, raw: str | None) -> Folder:
    """The folder a `?folder=` ref names: one the tree shows, or an existing folder inside
    a shown root (an empty or data-only folder opened by URL)."""
    ref = norm_ref(raw)
    hit = tree.find(ref)
    if hit is not None:
        return hit
    group, rel = split_ref(ref)
    g = tree.find(group)
    if g is None and group:
        try:
            # A project inside the jobs folder is shown as a folder of it.
            inside = ref_for(ws, group[1:])
        except PathError:
            inside = group
        if inside != group:
            return resolve(ws, tree, f"{inside}/{rel}" if rel else inside)
    if g is None:
        raise FolderError(f"unknown project {group[1:][:80]!r}" if group else "unknown folder")
    locate(ws, ref)
    return _node(tree, g, rel)


def ref_for(ws: Workspace, project: str | None) -> str:
    """The folder ref for a `?project=` id (projects inside the jobs folder are folders)."""
    e = ws.project(project)
    if e is None:
        return ""
    path = Path(e.path)
    if path.is_relative_to(ws.root) and path.is_dir():
        rel = path.relative_to(ws.root).as_posix()
        return "" if rel == "." else rel
    return f"{PROJECT_PREFIX}{e.id}"


def crumbs(ws: Workspace, job_ref: str, profile: str | None = None) -> list[tuple[str, str]]:
    """Breadcrumb links from the Jobs page down to the folder holding a job or flow."""
    out = [("Jobs", href("", profile=profile))]
    if ws.is_draft(job_ref):
        return out
    group, rel = split_ref(job_ref.rpartition("/")[0])
    if group:
        e = ws.registry.get(group[1:])
        out.append((e.name if e else group[1:], href(group, profile=profile)))
    parts: list[str] = []
    for part in [p for p in rel.split("/") if p]:
        parts.append(part)
        ref = "/".join(parts)
        out.append((part, href(f"{group}/{ref}" if group else ref, profile=profile)))
    return out


def href(ref: str, **params: str | None) -> str:
    """The Jobs page URL for a folder; slashes and `@` stay readable."""
    q = {"folder": ref or None, **params}
    q = {k: v for k, v in q.items() if v}
    return "/jobs" + ("?" + urlencode(q, safe="/@", quote_via=quote) if q else "")


def parent_of(ref: str) -> str:
    """The folder ref of the folder a job or flow ref lives in."""
    return ref.rpartition("/")[0]


def counts_text(jobs: int, flows: int) -> str:
    parts = []
    if jobs or not flows:
        parts.append(f"{jobs} job{'' if jobs == 1 else 's'}")
    if flows:
        parts.append(f"{flows} flow{'' if flows == 1 else 's'}")
    return ", ".join(parts)


@dataclass
class Target:
    """The folder a panel menu is for."""

    ref: str
    name: str
    path: Path
    kind: str  # "root" (the jobs folder), "project" (a listed project) or "folder"
    project: dict[str, Any] | None = None
    missing: bool = False

    @property
    def key(self) -> str:
        return Folder(self.ref, self.name, self.path, "", "").key


def target(ws: Workspace, raw: str | None) -> Target:
    """What a folder ref names, for its menu: the jobs folder, a listed project's folder
    (possibly gone) or a plain folder inside one of those."""
    ref = norm_ref(raw)
    group, rel = split_ref(ref)
    if group and not rel:
        e = ws.registry.get(group[1:])
        if e is None:
            raise FolderError("unknown project")
        info = projects.describe(e)
        return Target(ref, e.name, Path(e.path), "project", info, missing=not e.exists)
    path = locate(ws, ref)
    if not ref:
        return Target(ref, "All jobs", path, "root")
    e = ws.registry.by_path(path)
    if e is not None:
        return Target(ref, e.name, path, "project", projects.describe(e))
    return Target(ref, path.name, path, "folder")


def check_name(name: str) -> str:
    """A folder name: letters, digits, spaces, '.', '_' and '-', not ending in a dot or a
    space (Windows drops those)."""
    name = (name or "").strip()
    if not projects.FOLDER_NAME_RE.match(name) or name.rstrip(". ") != name:
        raise FolderError("Folder names use letters, digits, spaces, '.', '_' and '-'.")
    return name


def _plain(ws: Workspace, ref: str) -> tuple[Folder, Path]:
    """A plain folder (not a top folder, a listed project or a folder holding one) and
    where it is."""
    ref = norm_ref(ref)
    group, rel = split_ref(ref)
    if not rel:
        raise FolderError("a top folder can't be renamed or deleted here")
    path = locate(ws, ref)
    real = path.resolve()
    for e in ws.projects():
        if projects.norm(e.path).is_relative_to(real):
            raise FolderError(f"{path.name} is or holds the listed project {e.name}")
    return Folder(ref, path.name, path, group, rel), path


def fixed_because(ws: Workspace, ref: str) -> str | None:
    """Why a folder can't be renamed or deleted (a top folder or one holding a listed
    project), or None."""
    try:
        _plain(ws, ref)
    except FolderError as e:
        msg = str(e)
        return msg[:1].upper() + msg[1:]
    return None


def rename(ws: Workspace, ref: str, name: str) -> str:
    """Rename a plain folder where it is; the new folder ref. Nothing inside it changes."""
    f, path = _plain(ws, ref)
    name = check_name(name)
    up = f.parent_ref() or ""
    new_ref = f"{up}/{name}" if up else name
    if name == path.name:
        return new_ref
    dest = path.with_name(name)
    if dest.exists() or dest.is_symlink():
        try:
            same = dest.samefile(path)  # only the letter case changes
        except OSError:
            same = False
        if not same:
            raise FolderError(f"{name} already exists")
    path.rename(dest)
    return new_ref


def removable(path: Path) -> tuple[str | None, list[Path], list[Path]]:
    """Whether a folder tree can be deleted: (why not, or None; its folders, deepest first;
    the operating-system litter in them). A job, flow, any other file, a link or a
    cloud-only item keeps it."""
    dirs: list[Path] = []
    litter: list[Path] = []
    why: str | None = None
    seen = 0

    def walk(d: Path) -> None:
        nonlocal why, seen
        try:
            entries = list(os.scandir(d))
        except OSError as e:
            why = f"Can't read {d.name}: {e.strerror or e}"
            return
        for x in entries:
            seen += 1
            if seen > MAX_CHECK:
                why = "It holds too many folders to check"
                return
            try:
                if x.is_symlink():
                    why = "It holds a link; move or delete it first"
                elif x.is_dir():
                    if is_dataless(x.path):
                        why = "Part of it is still downloading from the cloud"
                    else:
                        walk(Path(x.path))
                elif x.name in OS_LITTER:
                    litter.append(Path(x.path))
                elif x.name.lower().endswith(JOB_SUFFIXES):
                    why = "Move or delete its jobs first"
                else:
                    why = "Move or delete the files in it first"
            except OSError as e:
                why = f"Can't read {x.name}: {e.strerror or e}"
            if why:
                return
        dirs.append(d)

    if is_dataless(path):
        why = "It is still downloading from the cloud"
    else:
        walk(path)
    return why, dirs, litter


def kept_because(ws: Workspace, ref: str) -> str | None:
    """Why a folder can't be deleted (None when it can)."""
    try:
        _, path = _plain(ws, ref)
    except FolderError as e:
        msg = str(e)
        return msg[:1].upper() + msg[1:]
    return removable(path)[0]


def delete_empty(ws: Workspace, ref: str) -> str:
    """Delete a plain folder that holds no files (only empty folders and operating-system
    litter); the ref of the folder above it."""
    f, path = _plain(ws, ref)
    why, dirs, litter = removable(path)
    if why:
        raise FolderError(f"{path.name} is not empty. {why}.")
    for p in litter:
        p.unlink()
    for d in dirs:
        d.rmdir()  # refuses a folder that is no longer empty
    return f.parent_ref() or ""
