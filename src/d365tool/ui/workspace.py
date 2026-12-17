"""The jobs folder the UI works in: listing, creating and resolving paths safely.

Every path the browser sends is relative to a folder and is resolved here; anything that
escapes it (`..`, absolute paths, symlinks pointing out) is refused. Plain refs are relative
to the jobs folder; `@<project id>/<path>` refs are relative to a project folder on the
project list (an unknown id is refused, so only listed folders are reachable).
"""

from __future__ import annotations

import os
import re
import secrets
import sys
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from d365tool.jobs.io import JobDocument, yaml_load
from d365tool.oscompat import is_dataless, request_download, safe_name
from d365tool.projects import PROJECT_FILE, ProjectEntry, Registry

JOB_SUFFIXES = (".yaml", ".yml")
DATA_SUFFIXES = (".csv", ".xlsx", ".xlsm")
DRAFTS = ".drafts"
UPLOADS = "data"
MAX_DEPTH = 4
MAX_FILES = 500
MAX_UPLOAD = 100 * 1024 * 1024
JOB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,99}$")
PROJECT_PREFIX = "@"
CLOUD_NOTE = "in iCloud — downloading" if sys.platform == "darwin" else "cloud only — downloading"


CLOUD = object()


class PathError(ValueError):
    """A path outside the jobs folder, or not a job / data file."""


@dataclass
class JobEntry:
    ref: str
    name: str
    description: str | None
    enabled: bool
    profile: str | None
    error: str | None = None
    kind: str = "job"  # job / flow
    cloud: bool = False  # a cloud-only file still downloading (not read yet)


class Workspace:
    def __init__(self, root: Path, registry: Registry | None = None):
        self.root = root.expanduser().resolve()
        self.registry = registry or Registry()
        self._parsed: dict[str, tuple[tuple[int, int], Any]] = {}
        self._parsed_lock = threading.Lock()

    # projects

    def projects(self) -> list[ProjectEntry]:
        return self.registry.list()

    def project(self, pid: str | None) -> ProjectEntry | None:
        """A listed project by id (None for the jobs folder); unknown ids are refused."""
        if not pid:
            return None
        e = self.registry.get(pid)
        if e is None:
            raise PathError(f"unknown project {pid!r}")
        return e

    def project_root(self, pid: str | None) -> Path:
        e = self.project(pid)
        return self.root if e is None else Path(e.path)

    def _split(self, ref: str) -> tuple[Path, str, str]:
        """(folder, path inside it, ref prefix)."""
        if ref.startswith(PROJECT_PREFIX):
            pid, _, rest = ref[1:].partition("/")
            e = self.project(pid)
            assert e is not None
            return Path(e.path), rest, f"{PROJECT_PREFIX}{pid}/"
        return self.root, ref, ""

    def prefix(self, pid: str | None) -> str:
        return f"{PROJECT_PREFIX}{pid}/" if pid and self.project(pid) else ""

    def project_of(self, ref: str) -> str | None:
        """The project id a ref names (None for the jobs folder)."""
        if ref.startswith(PROJECT_PREFIX):
            return ref[1:].partition("/")[0] or None
        return None

    # paths

    def resolve(self, ref: str, suffixes: tuple[str, ...] = JOB_SUFFIXES) -> Path:
        """The file for a folder-relative `ref`, refusing anything outside the folder."""
        if not ref or "\x00" in ref or "\\" in ref:
            raise PathError("invalid path")
        root, rel, _ = self._split(ref)
        if not rel:
            raise PathError("invalid path")
        pp = PurePosixPath(rel)
        if (
            pp.is_absolute()
            or ".." in pp.parts
            or rel.startswith("~")
            or re.match(r"^[A-Za-z]:", rel)
        ):
            raise PathError("path must stay inside the jobs folder")
        if pp.suffix.lower() not in suffixes:
            raise PathError(f"expected a {' / '.join(suffixes)} file")
        if pp.name == PROJECT_FILE:
            raise PathError("the project settings file is not a job")
        path = root.joinpath(*pp.parts)
        if not path.resolve().is_relative_to(root):
            raise PathError("path must stay inside the jobs folder")
        for parent in [path, *path.parents]:
            if parent == root:
                break
            if parent.is_symlink():
                raise PathError("symbolic links are not followed")
        return path

    def ref(self, path: Path) -> str:
        """The ref for a file in the jobs folder or a listed project folder."""
        p = path.resolve()
        if p.is_relative_to(self.root):
            return p.relative_to(self.root).as_posix()
        e = self.registry.containing(p)
        if e is None:
            raise ValueError(f"{p} is not in the jobs folder or a listed project")
        return f"{PROJECT_PREFIX}{e.id}/{p.relative_to(Path(e.path)).as_posix()}"

    def root_for(self, ref: str) -> Path:
        """The folder a ref lives in (the jobs folder or its project's folder)."""
        return self._split(ref)[0]

    def home_for(self, ref: str) -> Path:
        """The project folder holding a job: the most specific listed project, else the
        folder the ref lives in."""
        root = self.root_for(ref)
        if self.is_draft(ref):
            return root
        e = self.registry.containing(self.resolve(ref))
        return Path(e.path) if e is not None and Path(e.path).is_relative_to(root) else root

    def is_draft(self, ref: str) -> bool:
        return ref.startswith(DRAFTS + "/")

    def base_dir(self, ref: str) -> Path:
        """Folder relative file paths in the job resolve against."""
        return self.root if self.is_draft(ref) else self.resolve(ref).parent

    def inside(self, path: Path) -> bool:
        try:
            p = path.resolve()
        except OSError:
            return False
        return p.is_relative_to(self.root) or self.registry.containing(p) is not None

    # listing

    def _walk(self, suffixes: tuple[str, ...], root: Path | None = None) -> list[Path]:
        out: list[Path] = []
        root = root or self.root
        if not root.is_dir():
            return out

        def walk(d: Path, depth: int) -> None:
            try:
                entries = sorted(d.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                return
            for p in entries:
                if len(out) >= MAX_FILES or p.name.startswith(".") or p.is_symlink():
                    continue
                if p.is_dir():
                    if depth < MAX_DEPTH and p.name != "logs":
                        if is_dataless(p):
                            request_download(p)
                        else:
                            walk(p, depth + 1)
                elif p.suffix.lower() in suffixes and p.name != PROJECT_FILE:
                    out.append(p)

        walk(root, 0)
        return out

    def _listing_root(self, project: str | None) -> tuple[Path, str]:
        if not project:
            return self.root, ""
        root = self.project_root(project).resolve()
        if root.is_relative_to(self.root):
            # Inside the jobs folder: keep the plain refs those files already have.
            rel = root.relative_to(self.root).as_posix()
            return root, "" if rel == "." else rel + "/"
        return root, self.prefix(project)

    def _entries(self, project: str | None, kind: str) -> list[JobEntry]:
        root, pre = self._listing_root(project)
        out = []
        for p in self._walk(JOB_SUFFIXES, root):
            if kind == "flow" and p.parent.name == "environments" and p.parent.parent == root:
                continue
            ref = pre + p.relative_to(root).as_posix()
            data = self._parse(p)
            if data is CLOUD:
                request_download(p.parent)
                if kind == "job":
                    out.append(JobEntry(ref, p.stem, None, True, None, CLOUD_NOTE, cloud=True))
                continue
            if isinstance(data, Exception):
                if kind == "job":
                    out.append(JobEntry(ref, p.stem, None, False, None, f"unreadable: {data}"))
                continue
            if not isinstance(data, dict):
                continue
            if kind == "job" and "job" not in data:
                continue
            if kind == "flow" and ("flow" not in data or "job" in data):
                continue
            out.append(
                JobEntry(
                    ref=ref,
                    name=str(data.get(kind)),
                    description=_str_or_none(data.get("description")),
                    enabled=data.get("enabled", True) is not False,
                    profile=_str_or_none(data.get("profile")),
                    kind=kind,
                )
            )
        return out

    def _parse(self, path: Path) -> Any:
        """A YAML file's data (cached until it changes), the exception reading it raised, or
        CLOUD for a cloud-only file, which is never read here (that would block until it
        downloads)."""
        try:
            st = path.stat()
        except OSError as e:
            return e
        if is_dataless(path):
            return CLOUD
        key, stamp = str(path), (st.st_mtime_ns, st.st_size)
        with self._parsed_lock:
            hit = self._parsed.get(key)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        data: Any
        try:
            data = yaml_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError, UnicodeDecodeError, ValueError, RecursionError) as e:
            data = e
        with self._parsed_lock:
            if len(self._parsed) > 4 * MAX_FILES:
                self._parsed.clear()
            self._parsed[key] = (stamp, data)
        return data

    def jobs(self, project: str | None = None) -> list[JobEntry]:
        return self._entries(project, "job")

    def flows(self, project: str | None = None) -> list[JobEntry]:
        """Control-flow files (top-level `flow:`) in the folder."""
        return self._entries(project, "flow")

    def outside_projects(self) -> list[ProjectEntry]:
        """Listed projects whose folders are not inside the jobs folder."""
        out = []
        for e in self.projects():
            try:
                if e.exists and not Path(e.path).resolve().is_relative_to(self.root):
                    out.append(e)
            except OSError:
                continue
        return out

    def all_jobs(self) -> list[JobEntry]:
        """Jobs in the jobs folder and in every listed project folder."""
        out = self.jobs()
        for e in self.outside_projects():
            out += self.jobs(e.id)
        return out

    def all_flows(self) -> list[JobEntry]:
        out = self.flows()
        for e in self.outside_projects():
            out += self.flows(e.id)
        return out

    def environments(self, ref: str | None = None) -> list[str]:
        """Environment names with an `environments/<name>.yaml` file (in the folder `ref`
        lives in)."""
        d = (self.root_for(ref) if ref else self.root) / "environments"
        if not d.is_dir():
            return []
        return sorted(p.stem for p in d.iterdir() if p.suffix.lower() in JOB_SUFFIXES)

    def env_ref(self, env: str, ref: str | None = None) -> str:
        pre = self._split(ref)[2] if ref else ""
        return f"{pre}environments/{env}.yaml"

    def data_files(self, relative_to: Path | None = None, ref: str | None = None) -> list[str]:
        """CSV / Excel files in the folder, as paths relative to `relative_to`."""
        root = self.root_for(ref) if ref else self.root
        base = (relative_to or root).resolve()
        out = []
        for p in self._walk(DATA_SUFFIXES, root):
            rel = Path(os.path.relpath(p.resolve(), base))
            out.append(rel.as_posix())
        return out

    # changes

    def job_ref_for(self, name: str, project: str | None = None) -> str:
        if not JOB_NAME_RE.match(name):
            raise PathError("Use 1-100 letters, digits, spaces, '.', '_' or '-'.")
        stem = re.sub(r"\s+", "-", name.strip())
        if stem.lower().endswith(JOB_SUFFIXES):
            stem = stem.rsplit(".", 1)[0]
        return f"{self.prefix(project)}{safe_name(stem, default='job', max_len=100)}.yaml"

    def create(
        self,
        name: str,
        data: dict[str, Any],
        *,
        ref: str | None = None,
        project: str | None = None,
    ) -> str:
        ref = ref or self.job_ref_for(name, project)
        path = self.resolve(ref)
        if path.exists():
            raise PathError(f"{ref} already exists")
        JobDocument.new(data).save(path, backup=False)
        return self.ref(path)

    def duplicate(self, ref: str, name: str) -> str:
        """Copy a job or a flow next to the original (so a flow's task paths still work)."""
        src = self.resolve(ref)
        flow = src.name.lower().endswith((".flow.yaml", ".flow.yml"))
        folder = "" if self.is_draft(ref) else ref.rpartition("/")[0]
        new_ref = self.job_ref_for(name)
        if flow:
            new_ref = new_ref.removesuffix(".yaml").removesuffix(".flow") + ".flow.yaml"
        new_ref = f"{folder}/{new_ref}" if folder else new_ref
        dst = self.resolve(new_ref)
        if dst.exists():
            raise PathError(f"{new_ref} already exists")
        doc = JobDocument.open(src)
        doc.doc["flow" if flow else "job"] = name.strip()
        if not flow:
            doc.save(dst, backup=False)
            return self.ref(dst)
        from d365tool.jobs.flow_runner import load_flow
        from d365tool.jobs.io import write_text_atomic

        text = doc.text()
        load_flow(text)
        write_text_atomic(dst, text, backup=False)
        return self.ref(dst)

    def delete(self, ref: str) -> None:
        path = self.resolve(ref)
        if not path.is_file():
            raise PathError(f"{ref}: no such job")
        path.unlink()

    def new_draft(self, data: dict[str, Any]) -> str:
        ref = f"{DRAFTS}/{secrets.token_hex(8)}.yaml"
        JobDocument.new(data).save(self.resolve(ref), backup=False)
        return ref

    def save_upload(self, filename: str, content: bytes, ref: str | None = None) -> str:
        """Store an uploaded data file under `data/` (of the folder `ref` lives in); returns
        its ref."""
        name = Path(filename.replace("\\", "/")).name
        stem, dot, ext = name.rpartition(".")
        if not dot or f".{ext.lower()}" not in DATA_SUFFIXES:
            raise PathError("upload a .csv or .xlsx file")
        if len(content) > MAX_UPLOAD:
            raise PathError("file is too large")
        stem = re.sub(r"[^\w.-]+", "_", stem).strip("._") or "upload"
        root, _, pre = self._split(ref) if ref and not self.is_draft(ref) else (self.root, "", "")
        folder = root / UPLOADS
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{stem}.{ext.lower()}"
        n = 1
        while path.exists():
            path = folder / f"{stem}-{n}.{ext.lower()}"
            n += 1
        out = f"{pre}{UPLOADS}/{path.name}"
        self.resolve(out, DATA_SUFFIXES)
        tmp = path.with_name(f".{path.name}.part")
        tmp.write_bytes(content)
        tmp.replace(path)
        return out


def _str_or_none(v: Any) -> str | None:
    return None if v is None else str(v)
