"""The jobs folder the UI works in: listing, creating and resolving paths safely.

Every path the browser sends is relative to the folder and is resolved here; anything that
escapes it (`..`, absolute paths, symlinks pointing out) is refused.
"""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from d365tool.jobs.io import JobDocument, yaml_load
from d365tool.oscompat import safe_name

JOB_SUFFIXES = (".yaml", ".yml")
DATA_SUFFIXES = (".csv", ".xlsx", ".xlsm")
DRAFTS = ".drafts"
UPLOADS = "data"
MAX_DEPTH = 4
MAX_FILES = 500
MAX_UPLOAD = 100 * 1024 * 1024
JOB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,99}$")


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


class Workspace:
    def __init__(self, root: Path):
        self.root = root.expanduser().resolve()

    # paths

    def resolve(self, ref: str, suffixes: tuple[str, ...] = JOB_SUFFIXES) -> Path:
        """The file for a folder-relative `ref`, refusing anything outside the folder."""
        if not ref or "\x00" in ref or "\\" in ref:
            raise PathError("invalid path")
        pp = PurePosixPath(ref)
        if pp.is_absolute() or ".." in pp.parts or ref.startswith("~"):
            raise PathError("path must stay inside the jobs folder")
        if pp.suffix.lower() not in suffixes:
            raise PathError(f"expected a {' / '.join(suffixes)} file")
        path = self.root.joinpath(*pp.parts)
        if not path.resolve().is_relative_to(self.root):
            raise PathError("path must stay inside the jobs folder")
        for parent in [path, *path.parents]:
            if parent == self.root:
                break
            if parent.is_symlink():
                raise PathError("symbolic links are not followed")
        return path

    def ref(self, path: Path) -> str:
        return path.resolve().relative_to(self.root).as_posix()

    def is_draft(self, ref: str) -> bool:
        return ref.startswith(DRAFTS + "/")

    def base_dir(self, ref: str) -> Path:
        """Folder relative file paths in the job resolve against."""
        return self.root if self.is_draft(ref) else self.resolve(ref).parent

    def inside(self, path: Path) -> bool:
        try:
            return path.resolve().is_relative_to(self.root)
        except OSError:
            return False

    # listing

    def _walk(self, suffixes: tuple[str, ...]) -> list[Path]:
        out: list[Path] = []
        if not self.root.is_dir():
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
                        walk(p, depth + 1)
                elif p.suffix.lower() in suffixes:
                    out.append(p)

        walk(self.root, 0)
        return out

    def jobs(self) -> list[JobEntry]:
        out = []
        for p in self._walk(JOB_SUFFIXES):
            ref = self.ref(p)
            try:
                data = yaml_load(p.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError, UnicodeDecodeError) as e:
                out.append(JobEntry(ref, p.stem, None, False, None, f"unreadable: {e}"))
                continue
            if not isinstance(data, dict) or "job" not in data:
                continue
            out.append(
                JobEntry(
                    ref=ref,
                    name=str(data.get("job")),
                    description=_str_or_none(data.get("description")),
                    enabled=data.get("enabled", True) is not False,
                    profile=_str_or_none(data.get("profile")),
                )
            )
        return out

    def flows(self) -> list[JobEntry]:
        """Control-flow files (top-level `flow:`) in the folder."""
        out = []
        for p in self._walk(JOB_SUFFIXES):
            if p.parent.name == "environments" and p.parent.parent == self.root:
                continue
            try:
                data = yaml_load(p.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError, UnicodeDecodeError):
                continue
            if not isinstance(data, dict) or "flow" not in data or "job" in data:
                continue
            out.append(
                JobEntry(
                    ref=self.ref(p),
                    name=str(data.get("flow")),
                    description=_str_or_none(data.get("description")),
                    enabled=data.get("enabled", True) is not False,
                    profile=_str_or_none(data.get("profile")),
                    kind="flow",
                )
            )
        return out

    def environments(self) -> list[str]:
        """Environment names with an `environments/<name>.yaml` file."""
        d = self.root / "environments"
        if not d.is_dir():
            return []
        return sorted(p.stem for p in d.iterdir() if p.suffix.lower() in JOB_SUFFIXES)

    def data_files(self, relative_to: Path | None = None) -> list[str]:
        """CSV / Excel files in the folder, as paths relative to `relative_to`."""
        base = (relative_to or self.root).resolve()
        out = []
        for p in self._walk(DATA_SUFFIXES):
            rel = Path(os.path.relpath(p.resolve(), base))
            out.append(rel.as_posix())
        return out

    # changes

    def job_ref_for(self, name: str) -> str:
        if not JOB_NAME_RE.match(name):
            raise PathError("Use 1-100 letters, digits, spaces, '.', '_' or '-'.")
        stem = re.sub(r"\s+", "-", name.strip())
        if stem.lower().endswith(JOB_SUFFIXES):
            stem = stem.rsplit(".", 1)[0]
        return f"{safe_name(stem, default='job', max_len=100)}.yaml"

    def create(self, name: str, data: dict[str, Any], *, ref: str | None = None) -> str:
        ref = ref or self.job_ref_for(name)
        path = self.resolve(ref)
        if path.exists():
            raise PathError(f"{ref} already exists")
        JobDocument.new(data).save(path, backup=False)
        return ref

    def duplicate(self, ref: str, name: str) -> str:
        src = self.resolve(ref)
        new_ref = self.job_ref_for(name)
        dst = self.resolve(new_ref)
        if dst.exists():
            raise PathError(f"{new_ref} already exists")
        doc = JobDocument.open(src)
        doc.doc["job"] = name.strip()
        doc.save(dst, backup=False)
        return new_ref

    def delete(self, ref: str) -> None:
        path = self.resolve(ref)
        if not path.is_file():
            raise PathError(f"{ref}: no such job")
        path.unlink()

    def new_draft(self, data: dict[str, Any]) -> str:
        ref = f"{DRAFTS}/{secrets.token_hex(8)}.yaml"
        JobDocument.new(data).save(self.resolve(ref), backup=False)
        return ref

    def save_upload(self, filename: str, content: bytes) -> str:
        """Store an uploaded data file under `data/`; returns its folder-relative path."""
        name = Path(filename.replace("\\", "/")).name
        stem, dot, ext = name.rpartition(".")
        if not dot or f".{ext.lower()}" not in DATA_SUFFIXES:
            raise PathError("upload a .csv or .xlsx file")
        if len(content) > MAX_UPLOAD:
            raise PathError("file is too large")
        stem = re.sub(r"[^\w.-]+", "_", stem).strip("._") or "upload"
        folder = self.root / UPLOADS
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{stem}.{ext.lower()}"
        n = 1
        while path.exists():
            path = folder / f"{stem}-{n}.{ext.lower()}"
            n += 1
        ref = f"{UPLOADS}/{path.name}"
        self.resolve(ref, DATA_SUFFIXES)
        tmp = path.with_name(f".{path.name}.part")
        tmp.write_bytes(content)
        tmp.replace(path)
        return ref


def _str_or_none(v: Any) -> str | None:
    return None if v is None else str(v)
