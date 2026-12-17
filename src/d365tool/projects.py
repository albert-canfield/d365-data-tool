"""Project folders: the list of known projects (in the settings folder) and each project's
own settings file (`d365-project.yaml`).

A project folder holds jobs, flows and the data files they read and write. The default jobs
folder is always available; other folders are reachable only once they are on the list.
Removing a project from the list never deletes its files.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from d365tool.oscompat import atomic_write_text
from d365tool.store import formats

PROJECT_FILE = "d365-project.yaml"
REGISTRY_FILE = "projects.json"
REGISTRY_FORMAT = 1
DEFAULT_FILES_FOLDER = "files"
MAX_PROJECTS = 200
FOLDER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,99}$")

_lock = threading.RLock()
_granted: set[str] = set()


class ProjectError(ValueError):
    """An unknown project, a folder that can't be used, or a bad settings file."""


# one project's settings


class ProjectSettings(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str | None = Field(None, description="Shown in the project list.")
    files_folder: str = Field(
        DEFAULT_FILES_FOLDER,
        description="Folder (inside the project) for the files jobs read and write.",
    )
    profile: str | None = Field(None, description="Default profile for new jobs.")
    environment: str | None = Field(
        None,
        description="The environment (profile) every job here runs on; a real run of a job "
        "on another one is refused.",
    )
    source: str | None = Field(None, description="The SSIS project this was imported from.")
    imported_at: str | None = None

    @field_validator("files_folder")
    @classmethod
    def _inside(cls, v: str) -> str:
        return check_files_folder(v)


def check_files_folder(v: str) -> str:
    """A files folder relative to the project, staying inside it ('.' is the project)."""
    s = str(v or "").strip().replace("\\", "/").rstrip("/") or "."
    pp = PurePosixPath(s)
    if pp.is_absolute() or re.match(r"^[A-Za-z]:", s) or s.startswith("~") or ".." in pp.parts:
        raise ValueError("files_folder must be a folder inside the project")
    return pp.as_posix()


def settings_file(folder: Path) -> Path:
    return Path(folder) / PROJECT_FILE


def load_settings(folder: Path) -> ProjectSettings:
    """The project's settings; defaults when it has no settings file."""
    p = settings_file(folder)
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ProjectSettings()
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as e:
        raise ProjectError(f"{p}: {e}") from e
    if raw is None:
        return ProjectSettings()
    if not isinstance(raw, dict):
        raise ProjectError(f"{p}: expected a mapping")
    try:
        return ProjectSettings.model_validate(raw)
    except ValueError as e:
        raise ProjectError(f"{p}: {e}") from e


def save_settings(folder: Path, s: ProjectSettings) -> Path:
    data = {k: v for k, v in s.model_dump().items() if v is not None}
    text = "# D365 Data Tools project settings\n" + yaml.safe_dump(
        data, sort_keys=False, allow_unicode=True
    )
    p = settings_file(folder)
    atomic_write_text(p, text)
    return p


def expected_environment(folder: Path, max_up: int = 12) -> tuple[str, Path] | None:
    """(environment, folder of the settings file) from the nearest `d365-project.yaml` at or
    above `folder` that sets `environment:`; None when none does (or it can't be read)."""
    here = Path(folder).resolve()
    for d in [here, *list(here.parents)[:max_up]]:
        if not settings_file(d).is_file():
            continue
        try:
            env = (load_settings(d).environment or "").strip()
        except ProjectError:
            return None
        return (env, d) if env else None
    return None


def files_dir(folder: Path, s: ProjectSettings | None = None) -> Path:
    s = s or load_settings(folder)
    return Path(folder).joinpath(*PurePosixPath(s.files_folder).parts)


# the list of projects


@dataclass
class ProjectEntry:
    id: str
    name: str
    path: str
    added: float
    last_opened: float | None = None

    @property
    def folder(self) -> Path:
        return Path(self.path)

    @property
    def exists(self) -> bool:
        return self.folder.is_dir()


def registry_path() -> Path:
    from d365tool.config import home_dir

    return home_dir() / REGISTRY_FILE


def project_id(name: str, path: Path) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "project"
    digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:6]
    return f"{stem}-{digest}"


def norm(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


class Registry:
    """The projects in `projects.json`; reads the file on every call (it is small)."""

    def __init__(self, path: Path | None = None):
        self._path = path

    @property
    def path(self) -> Path:
        return self._path or registry_path()

    def _read(self) -> list[ProjectEntry]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        out = []
        for item in raw.get("projects", []) if isinstance(raw, dict) else []:
            try:
                out.append(
                    ProjectEntry(
                        id=str(item["id"]),
                        name=str(item.get("name") or item["id"]),
                        path=str(item["path"]),
                        added=float(item.get("added") or 0),
                        last_opened=(
                            float(item["last_opened"]) if item.get("last_opened") else None
                        ),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def _write(self, items: list[ProjectEntry]) -> None:
        formats.require_writable(self.path, REGISTRY_FORMAT, "project list")
        data = formats.stamp({"projects": [asdict(e) for e in items]}, REGISTRY_FORMAT)
        atomic_write_text(self.path, json.dumps(data, indent=2) + "\n")

    def list(self) -> list[ProjectEntry]:
        return self._read()

    def get(self, pid: str) -> ProjectEntry | None:
        return next((e for e in self._read() if e.id == pid), None)

    def require(self, pid: str) -> ProjectEntry:
        e = self.get(pid)
        if e is None:
            raise ProjectError(f"unknown project {pid!r}")
        return e

    def by_path(self, path: str | Path) -> ProjectEntry | None:
        p = norm(path)
        return next((e for e in self._read() if Path(e.path) == p), None)

    def containing(self, path: str | Path) -> ProjectEntry | None:
        """The most specific project whose folder holds `path`."""
        try:
            p = norm(path)
        except OSError:
            return None
        best = None
        for e in self._read():
            if p.is_relative_to(Path(e.path)) and (best is None or len(e.path) > len(best.path)):
                best = e
        return best

    def add(self, path: str | Path, name: str | None = None) -> ProjectEntry:
        """Put a folder on the list (an existing folder; adding it again just returns it)."""
        p = norm(path)
        if not p.is_dir():
            raise ProjectError(f"{p}: not a folder")
        with _lock:
            items = self._read()
            for e in items:
                if Path(e.path) == p:
                    return e
            if len(items) >= MAX_PROJECTS:
                raise ProjectError(f"the list holds at most {MAX_PROJECTS} projects")
            try:
                label = name or load_settings(p).name or p.name
            except ProjectError:
                label = name or p.name
            e = ProjectEntry(project_id(label, p), label, str(p), time.time())
            items.append(e)
            self._write(items)
            return e

    def remove(self, key: str) -> ProjectEntry:
        """Take a project off the list by id or folder; its files stay where they are."""
        with _lock:
            items = self._read()
            hit = next((e for e in items if e.id == key), None)
            if hit is None:
                try:
                    p = norm(key)
                except OSError:
                    p = None
                hit = next((e for e in items if p is not None and Path(e.path) == p), None)
            if hit is None:
                raise ProjectError(f"no project {key!r} on the list")
            self._write([e for e in items if e.id != hit.id])
            return hit

    def touch(self, pid: str) -> None:
        with _lock:
            items = self._read()
            for e in items:
                if e.id == pid:
                    e.last_opened = time.time()
                    self._write(items)
                    return

    def rename(self, pid: str, name: str) -> None:
        with _lock:
            items = self._read()
            for e in items:
                if e.id == pid:
                    e.name = name
                    self._write(items)
                    return
        raise ProjectError(f"unknown project {pid!r}")


# folders the user picked in a native dialog (the desktop app): usable as destinations


def grant(path: str | Path) -> Path:
    p = norm(path)
    with _lock:
        _granted.add(str(p))
    return p


def granted(path: str | Path) -> bool:
    try:
        p = norm(path)
    except OSError:
        return False
    return any(p.is_relative_to(Path(g)) for g in list(_granted))


def allowed_folder(path: str | Path, registry: Registry | None = None) -> bool:
    """Whether the UI may write into `path`: under the home folder, in a registered project,
    or picked in a native dialog."""
    try:
        p = norm(path)
    except OSError:
        return False
    if p.is_relative_to(norm(Path.home())) or granted(p):
        return True
    return (registry or Registry()).containing(p) is not None


def counts(folder: Path, max_files: int = 500, max_depth: int = 4) -> dict[str, int]:
    """Jobs and flows in a project folder (a quick look at the top-level YAML keys; the
    same depth and skips as the Jobs page listing)."""
    out = {"jobs": 0, "flows": 0}
    seen = 0
    if not folder.is_dir():
        return out
    for here, dirs, files in os.walk(folder):
        depth = len(Path(here).relative_to(folder).parts)
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".")
            and depth < max_depth
            and d != "logs"
            and not (depth == 0 and d == "environments")
        )
        for name in sorted(files):
            if seen >= max_files:
                return out
            if name.startswith(".") or name == PROJECT_FILE:
                continue
            if not name.lower().endswith((".yaml", ".yml")):
                continue
            seen += 1
            kind = _kind(Path(here) / name)
            if kind:
                out[kind + "s"] += 1
    return out


def _kind(p: Path) -> str | None:
    from d365tool.oscompat import is_dataless, request_download

    if is_dataless(p):
        # Cloud-only (iCloud, OneDrive): reading it would wait for the download.
        request_download(p.parent)
        return None
    try:
        with p.open(encoding="utf-8") as f:
            head = f.read(4096)
    except (OSError, UnicodeDecodeError):
        return None
    job = re.search(r"^job\s*:", head, re.M)
    flow = re.search(r"^flow\s*:", head, re.M)
    return "job" if job else "flow" if flow else None


def describe(e: ProjectEntry) -> dict[str, Any]:
    """A project for listings: settings, counts and whether it was imported from SSIS."""
    try:
        s = load_settings(e.folder)
        error = None
    except ProjectError as err:
        s, error = ProjectSettings(), str(err)
    return {
        "id": e.id,
        "name": e.name,
        "path": e.path,
        "exists": e.exists,
        "last_opened": e.last_opened,
        "added": e.added,
        "files_folder": s.files_folder,
        "profile": s.profile,
        "environment": s.environment,
        "source": s.source,
        "error": error,
        **(counts(e.folder) if e.exists else {"jobs": 0, "flows": 0}),
    }
