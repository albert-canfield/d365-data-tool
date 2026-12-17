"""Script files in a project folder: which jobs and flows use each one, saving one in place
(with the conflict check of the Code view and a version in the file history), moving a
step's inline code to a file, and renaming a file together with the references to it.

A script step or task names its file relative to its own job or flow file (`file:
scripts/build_rows.py`), so several jobs can share one file. Every function here works on
the resolved path, so `scripts/x.py` from a job at the top of the project and
`../scripts/x.py` from a job in a subfolder are the same file.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from d365tool.oscompat import is_dataless, user_path

SCRIPT_SUFFIXES = {".py": "python", ".cs": "csharp", ".vb": "vb"}
LANG_SUFFIX = {v: k for k, v in SCRIPT_SUFFIXES.items()}
SCRIPTS_DIR = "scripts"
YAML_SUFFIXES = (".yaml", ".yml")
PROJECT_FILE = "d365-project.yaml"
MAX_DEPTH = 4
MAX_FILES = 500
PART_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9 ._-]{0,99}$")
BOM = "﻿"


class ScriptFileError(ValueError):
    """A script path that can't be used, or a file that can't be read or written."""


class ScriptConflict(ScriptFileError):
    """The file changed on disk since the editor read it."""

    def __init__(self, message: str, current_hash: str):
        super().__init__(message)
        self.current_hash = current_hash


@dataclass
class ScriptUse:
    """One script step (or flow script task) that names a script file."""

    file: Path  # the job or flow file
    kind: str  # job / flow
    name: str  # job or flow name
    step: str  # step or task name
    index: int | None  # step index in a job (for links to the designer)
    ref: str  # the path as written in the YAML
    role: str = "runs"  # runs / original (the C# / VB.NET a converted step came from)
    language: str = "python"
    mode: str = "rows"
    inputs: list[str] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.name} › {self.step}"


@dataclass
class ScriptInfo:
    path: Path
    rel: str  # relative to the project folder, with /
    language: str
    size: int
    mtime: float
    uses: list[ScriptUse]

    @property
    def jobs(self) -> list[Path]:
        return sorted({u.file for u in self.uses if u.role == "runs"})


def text_hash(text: str) -> str:
    """The hash an editor sends back to detect changes on disk (LF line ends)."""
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def language_of(path: Path | str) -> str | None:
    return SCRIPT_SUFFIXES.get(Path(path).suffix.lower())


def _key(p: Path) -> str:
    try:
        r = p.resolve()
    except OSError:
        r = p.absolute()
    return os.path.normcase(str(r))


def same_file(a: Path, b: Path) -> bool:
    return _key(a) == _key(b)


# finding the YAML files of a project


def yaml_files(home: Path) -> list[Path]:
    """Job and flow files in a project folder (as the Jobs page lists them: no hidden
    folders, no `logs`, at most MAX_DEPTH levels and MAX_FILES files)."""
    out: list[Path] = []
    if not home.is_dir():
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
                if depth < MAX_DEPTH and p.name != "logs" and not is_dataless(p):
                    walk(p, depth + 1)
            elif p.suffix.lower() in YAML_SUFFIXES and p.name != PROJECT_FILE:
                out.append(p)

    walk(home, 0)
    return out


def _load(path: Path) -> Any:
    if is_dataless(path):
        return None
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError, ValueError, RecursionError):
        return None


def _str_list(v: Any) -> list[str]:
    return [str(x) for x in v] if isinstance(v, list) else []


def _flow_tasks(node: Any, trail: str = "") -> Iterator[tuple[str, dict[str, Any]]]:
    """(name, task) for every script task in a flow, containers and handlers included."""
    if isinstance(node, dict):
        if node.get("type") == "script":
            yield str(node.get("name") or trail or "script"), node
        for k, v in node.items():
            yield from _flow_tasks(v, str(node.get("name") or trail) if k == "tasks" else trail)
    elif isinstance(node, list):
        for item in node:
            yield from _flow_tasks(item, trail)


def uses_in(path: Path, data: Any = None) -> list[ScriptUse]:
    """Every script file reference in one job or flow file (`file:` of script steps and
    tasks, and the `original:` file a converted step came from)."""
    data = _load(path) if data is None else data
    out: list[ScriptUse] = []
    if not isinstance(data, dict):
        return out
    if "job" in data:
        name = str(data.get("job"))
        for i, step in enumerate(data.get("steps") or []):
            sc = step.get("script") if isinstance(step, dict) else None
            if not isinstance(sc, dict):
                continue
            common = {
                "file": path,
                "kind": "job",
                "name": name,
                "step": str(step.get("name") or f"step {i + 1}"),
                "index": i,
                "mode": str(sc.get("mode") or "rows"),
                "inputs": _str_list(sc.get("inputs")),
                "columns": _str_list(sc.get("columns")),
            }
            if isinstance(sc.get("file"), str) and sc["file"].strip():
                lang = str(sc.get("language") or "python")
                out.append(ScriptUse(ref=sc["file"], language=lang, **common))
            orig = sc.get("original")
            if isinstance(orig, dict) and isinstance(orig.get("file"), str) and orig["file"]:
                lang = str(orig.get("language") or "csharp")
                out.append(ScriptUse(ref=orig["file"], role="original", language=lang, **common))
    elif "flow" in data:
        name = str(data.get("flow"))
        for tname, task in _flow_tasks(data.get("tasks") or data):
            if isinstance(task.get("file"), str) and task["file"].strip():
                out.append(
                    ScriptUse(
                        file=path,
                        kind="flow",
                        name=name,
                        step=tname,
                        index=None,
                        ref=task["file"],
                        language=str(task.get("language") or "python"),
                        mode="table",
                    )
                )
    return out


def resolve_use(u: ScriptUse) -> Path:
    return user_path(u.ref, u.file.parent)


def all_uses(home: Path, load: Callable[[Path], Any] | None = None) -> dict[str, list[ScriptUse]]:
    """Script file (normalised resolved path) -> the steps and tasks that name it.
    `load` reads a YAML file (a cache, say); by default it is parsed here."""
    out: dict[str, list[ScriptUse]] = {}
    for y in yaml_files(home):
        data = load(y) if load is not None else None
        for u in uses_in(y, data):
            out.setdefault(_key(resolve_use(u)), []).append(u)
    return out


def users(home: Path, target: Path) -> list[ScriptUse]:
    """The steps and tasks in the project that name `target`."""
    return all_uses(home).get(_key(target), [])


def describe_users(uses: list[ScriptUse]) -> str:
    """'used by 2 jobs and 1 flow' (only steps and tasks that run the file count)."""
    files: dict[Path, str] = {}
    for u in uses:
        if u.role == "runs":
            files[u.file] = u.kind
    jobs = sum(1 for k in files.values() if k == "job")
    flows = len(files) - jobs
    parts = []
    if jobs or not flows:
        parts.append(f"{jobs} job{'' if jobs == 1 else 's'}")
    if flows:
        parts.append(f"{flows} flow{'' if flows == 1 else 's'}")
    return "used by " + " and ".join(parts)


# listing the scripts folder


def scripts_dir(home: Path) -> Path:
    return home / SCRIPTS_DIR


def list_scripts(home: Path, uses: dict[str, list[ScriptUse]] | None = None) -> list[ScriptInfo]:
    """Script files under the project's `scripts/` folder, with the jobs that use each."""
    root = scripts_dir(home)
    if not root.is_dir():
        return []
    if uses is None:
        uses = all_uses(home)
    out: list[ScriptInfo] = []

    def walk(d: Path, depth: int) -> None:
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for p in entries:
            if len(out) >= MAX_FILES or p.name.startswith(".") or p.is_symlink():
                continue
            if p.is_dir():
                if depth < MAX_DEPTH and not is_dataless(p):
                    walk(p, depth + 1)
                continue
            lang = language_of(p)
            if lang is None:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            out.append(
                ScriptInfo(
                    path=p,
                    rel=p.relative_to(home).as_posix(),
                    language=lang,
                    size=st.st_size,
                    mtime=st.st_mtime,
                    uses=uses.get(_key(p), []),
                )
            )

    walk(root, 0)
    return out


def safe_rel(home: Path, rel: str, *, must_exist: bool = False) -> Path:
    """A script path inside the project folder from a relative path a browser or the
    command line sent; refuses `..`, absolute paths, symlinks and other file types."""
    s = str(rel or "").strip().replace("\\", "/")
    if not s or "\x00" in s:
        raise ScriptFileError("no script file given")
    pp = PurePosixPath(s)
    if pp.is_absolute() or re.match(r"^[A-Za-z]:", s) or s.startswith("~") or ".." in pp.parts:
        raise ScriptFileError("a script file must be inside the project folder")
    for part in pp.parts:
        if not PART_RE.match(part):
            raise ScriptFileError(
                f"'{part}': use letters, digits, spaces, '.', '_' or '-' in script file names"
            )
    if language_of(pp.name) is None:
        raise ScriptFileError("a script file ends in .py, .cs or .vb")
    path = home.joinpath(*pp.parts)
    for parent in [path, *path.parents]:
        if parent == home:
            break
        if parent.is_symlink():
            raise ScriptFileError("symbolic links are not followed")
    try:
        if not path.resolve().is_relative_to(home.resolve()):
            raise ScriptFileError("a script file must be inside the project folder")
    except OSError as e:
        raise ScriptFileError(str(e)) from None
    if must_exist and not path.is_file():
        raise ScriptFileError(f"no script file {s}")
    return path


def relative_ref(target: Path, yaml_file: Path) -> str:
    """How a job or flow file names `target` (relative, with /)."""
    try:
        return Path(os.path.relpath(target.resolve(), yaml_file.parent.resolve())).as_posix()
    except ValueError:  # another drive on Windows
        return str(target.resolve())


# reading and saving


def read_script(path: Path) -> tuple[str, str]:
    """(text with LF line ends, its hash)."""
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ScriptFileError(f"can't read {path.name}: {e.strerror or e}") from None
    text = raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
    return text, text_hash(text)


@dataclass
class SaveResult:
    path: Path
    hash: str
    changed: bool
    version: str | None = None
    versions: int = 0


def save_script(
    path: Path, text: str, *, base: str | None = None, force: bool = False, create: bool = False
) -> SaveResult:
    """Write `text` to a script file, keeping its line ends and byte order mark. With
    `base` (the hash the editor read), a file that changed on disk since raises
    ScriptConflict unless `force`. The replaced content is kept in the file history."""
    from d365tool.jobs import history
    from d365tool.jobs.io import write_text_atomic

    text = text.replace("\r\n", "\n")
    if text and not text.endswith("\n"):
        text += "\n"
    exists = path.is_file()
    if not exists and not create:
        raise ScriptFileError(f"{path.name} is gone (moved or deleted); save it as a new file")
    raw = path.read_bytes() if exists else b""
    current = raw.decode("utf-8-sig", errors="replace")
    if exists and base and not force and base != text_hash(current):
        raise ScriptConflict(
            f"{path.name} changed on disk since you opened it (another job, the Scripts "
            "page or another program saved it). Save again to replace it with your "
            "version; the version on disk is kept in the file history.",
            text_hash(current),
        )
    out = text.replace("\n", "\r\n") if "\r\n" in current else text
    if raw.startswith(BOM.encode("utf-8")):
        out = BOM + out
    if exists and out == raw.decode("utf-8", errors="replace"):
        return SaveResult(path, text_hash(text), False)
    write_text_atomic(path, out, backup=False)
    versions = history.FileHistory(path).versions()
    return SaveResult(
        path,
        text_hash(text),
        True,
        versions[-1].label if versions else None,
        len(versions),
    )


def unique_script_path(home: Path, stem: str, language: str = "python") -> Path:
    """`scripts/<stem>.py` (or `<stem>_2.py`, ...) that does not exist yet."""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_").lower() or "script"
    suffix = LANG_SUFFIX.get(language, ".py")
    root = scripts_dir(home)
    n = 1
    while True:
        name = f"{stem}{suffix}" if n == 1 else f"{stem}_{n}{suffix}"
        if not (root / name).exists():
            return root / name
        n += 1


def move_to_file(doc: Any, index: int, job_file: Path, target: Path) -> str:
    """Write a step's inline code to `target` (a new file) and point the step at it
    (`file:` instead of `code:`); returns the reference written. The job is not saved."""
    from d365tool.jobs.io import merge_into

    steps = doc.doc.get("steps")
    try:
        sc = steps[index]["script"]
    except (TypeError, IndexError, KeyError):
        raise ScriptFileError("not a script step") from None
    code = sc.get("code") if isinstance(sc, dict) else None
    if not isinstance(code, str) or not code.strip():
        raise ScriptFileError("the step has no inline code to move")
    if target.exists():
        raise ScriptFileError(f"{target.name} already exists; pick another name")
    target.parent.mkdir(parents=True, exist_ok=True)
    save_script(target, str(code), create=True)
    ref = relative_ref(target, job_file)
    merge_into(sc, {"file": ref}, remove=["code"])
    return ref


# renaming


def _rewrite(node: Any, yaml_file: Path, old: Path, new_ref: str, kind: str) -> int:
    """Point the references to `old` in a job or flow tree at `new_ref`; returns how many."""
    n = 0

    def fix(m: Any) -> None:
        nonlocal n
        v = m.get("file")
        if isinstance(v, str) and v.strip() and same_file(user_path(v, yaml_file.parent), old):
            m["file"] = new_ref
            n += 1

    if kind == "job":
        for step in node.get("steps") or []:
            sc = step.get("script") if isinstance(step, dict) else None
            if isinstance(sc, dict):
                fix(sc)
                if isinstance(sc.get("original"), dict):
                    fix(sc["original"])
        return n

    def walk(x: Any) -> None:
        if isinstance(x, dict):
            if x.get("type") == "script":
                fix(x)
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(node)
    return n


@dataclass
class RenameResult:
    old: Path
    new: Path
    updated: list[Path]  # job and flow files changed
    references: int


def rename_script(home: Path, old: Path, new: Path, *, update: bool = True) -> RenameResult:
    """Rename a script file inside the project; with `update`, every job and flow that
    names it is changed to the new path (each save keeps a version). The file's history
    moves with it."""
    from d365tool.jobs import history
    from d365tool.jobs.io import JobDocument, write_text_atomic

    if not old.is_file():
        raise ScriptFileError(f"no script file {old.name}")
    if new.exists() and not same_file(old, new):
        raise ScriptFileError(f"{new.name} already exists")
    if language_of(new) != language_of(old):
        raise ScriptFileError("keep the file type (.py, .cs or .vb) when renaming")
    uses = users(home, old) if update else []
    new.parent.mkdir(parents=True, exist_ok=True)
    os.replace(old, new)
    history.rename(old, new)
    updated: list[Path] = []
    count = 0
    for yaml_file in sorted({u.file for u in uses}):
        try:
            doc = JobDocument(yaml_file.read_text(encoding="utf-8"), yaml_file)
            kind = "job" if "job" in doc.doc else "flow"
            n = _rewrite(doc.doc, yaml_file, old, relative_ref(new, yaml_file), kind)
            if n:
                write_text_atomic(yaml_file, doc.text(), backup=True)
                updated.append(yaml_file)
                count += n
        except (OSError, ValueError) as e:
            raise ScriptFileError(f"renamed, but {yaml_file.name} could not be updated: {e}") from e
    return RenameResult(old, new, updated, count)


def new_script(home: Path, rel: str, text: str) -> Path:
    """Create a script file (refusing one that exists)."""
    path = safe_rel(home, rel)
    if path.exists():
        raise ScriptFileError(f"{rel} already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    save_script(path, text, create=True)
    return path
