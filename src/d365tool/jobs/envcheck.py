"""Check a project folder (or any folder of jobs) for environment drift.

A team keeps one folder per environment (`UAT/`, `PROD/`) whose jobs differ only in their
`profile:` line. `check_folder` reports what breaks that:

- the job profiles used: one environment per folder (`--expect`, else `environment:` or
  `profile:` in `d365-project.yaml`, else the most common one); a job on another is an error;
- sources, destinations and flow tasks that name their own environment (`envguard`), and
  flows whose job files or `after:` names are missing;
- local paths that leave the folder (warning) and inputs or scripts that don't exist (error);
  outputs that a run creates are fine;
- with `compare`, the job and flow files that differ from the sibling folder's beyond the
  job's `profile:` line, and files only one side has.

Reads files only; nothing is sent anywhere.
"""

from __future__ import annotations

import difflib
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from d365tool.jobs import envguard

if TYPE_CHECKING:
    from d365tool.config import Profile
    from d365tool.jobs.models import Job

Level = Literal["error", "warning", "info"]
SKIP_DIRS = {"output", "logs", "out", "environments", "__pycache__", "node_modules"}
MAX_FILES = 2000
_PROFILE_LINE = re.compile(r"^profile\s*:.*$", re.M)
_FLOW_NAME_LINE = re.compile(r"^flow\s*:.*$", re.M)
_TEMPLATED = re.compile(r"[{}$@]|%\w+%")
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]|^\\\\")


@dataclass
class EnvFinding:
    level: Level
    file: str  # posix path relative to the folder ("" for the folder itself)
    where: str
    message: str
    node: str | None = None  # designer node: source:<name> / dest:<i> / job, or a flow task
    kind: Literal["job", "flow", "folder"] = "job"

    def __str__(self) -> str:
        at = f"{self.file}: " if self.file else ""
        return f"{self.level}: {at}{self.where}: {self.message}"


@dataclass
class EnvCheck:
    folder: Path
    expected: str | None = None
    expected_from: str = ""
    # profile -> job files on it ("" for jobs that name none)
    profiles: dict[str, list[str]] = field(default_factory=dict)
    jobs: int = 0
    flows: int = 0
    compared: Path | None = None
    findings: list[EnvFinding] = field(default_factory=list)

    @property
    def errors(self) -> list[EnvFinding]:
        return [f for f in self.findings if f.level == "error"]

    @property
    def warnings(self) -> list[EnvFinding]:
        return [f for f in self.findings if f.level == "warning"]

    @property
    def hints(self) -> list[EnvFinding]:
        return [f for f in self.findings if f.level == "info"]

    def by_file(self) -> list[tuple[str, list[EnvFinding]]]:
        out: dict[str, list[EnvFinding]] = {}
        order = {"error": 0, "warning": 1, "info": 2}
        for f in sorted(self.findings, key=lambda x: (x.file, order[x.level])):
            out.setdefault(f.file, []).append(f)
        return list(out.items())

    def status(self) -> str:
        if self.errors:
            return "error"
        return "warning" if self.warnings else "ok"

    def summary(self) -> str:
        n = len(self.errors), len(self.warnings), len(self.hints)
        parts = [f"{n[0]} error(s)", f"{n[1]} warning(s)", f"{n[2]} hint(s)"]
        env = f" on {self.expected}" if self.expected else ""
        return f"{self.jobs} job(s), {self.flows} flow(s){env}: " + ", ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "folder": str(self.folder),
            "expected": self.expected,
            "expected_from": self.expected_from,
            "profiles": self.profiles,
            "jobs": self.jobs,
            "flows": self.flows,
            "compared": str(self.compared) if self.compared else None,
            "status": self.status(),
            "findings": [f.__dict__ for f in self.findings],
        }


def _files(folder: Path) -> Iterator[Path]:
    n = 0
    for p in sorted(folder.rglob("*")):
        rel = p.relative_to(folder).parts
        if any(x.startswith(".") or x in SKIP_DIRS for x in rel[:-1]):
            continue
        if p.suffix.lower() not in (".yaml", ".yml") or not p.is_file():
            continue
        if p.name.startswith(".") or p.name == "d365-project.yaml":
            continue
        n += 1
        if n > MAX_FILES:
            return
        yield p


def _kind(text: str) -> str | None:
    if re.search(r"^job\s*:", text, re.M):
        return "job"
    if re.search(r"^flow\s*:", text, re.M):
        return "flow"
    return None


def _rel(p: Path, folder: Path) -> str:
    try:
        return p.resolve().relative_to(folder.resolve()).as_posix()
    except ValueError:
        return str(p)


def _settings(folder: Path) -> tuple[str | None, str]:
    from d365tool.projects import ProjectError, load_settings

    found = envguard.folder_environment(folder)
    if found is not None:
        return found[0], f"environment: in {_rel(found[1] / 'd365-project.yaml', folder)}"
    try:
        s = load_settings(folder)
    except ProjectError:
        return None, ""
    if s.profile:
        return s.profile, "profile: in d365-project.yaml"
    return None, ""


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


class _Checker:
    def __init__(self, folder: Path, profiles: dict[str, Profile]) -> None:
        self.folder = folder
        self.profiles = profiles
        self.out: list[EnvFinding] = []
        # Files another job in the folder writes (resolved path -> that job's file).
        self.produced: dict[Path, str] = {}

    def add(
        self,
        level: Level,
        file: str,
        where: str,
        message: str,
        node: str | None = None,
        kind: Literal["job", "flow", "folder"] = "job",
    ) -> None:
        self.out.append(EnvFinding(level, file, where, message, node, kind))

    def path(
        self,
        file: str,
        base: Path,
        where: str,
        value: str | None,
        *,
        role: Literal["input", "output", "glob", "script"],
        node: str | None = None,
        kind: Literal["job", "flow", "folder"] = "job",
        connection: str | None = None,
    ) -> None:
        """A local path a job or flow names: inside the folder, and there if it's read."""
        from d365tool.connectors.storage import is_remote
        from d365tool.oscompat import user_path

        if not value or connection or is_remote(value):
            return
        text = str(value).strip()
        templated = bool(_TEMPLATED.search(text))
        absolute = bool(_DRIVE.match(text)) or text.startswith(("/", "~"))
        if absolute:
            self.add(
                "warning",
                file,
                where,
                f"{text} is an absolute path: it points outside this folder, so a copy of "
                "the folder for another environment shares it",
                node,
                kind,
            )
        elif not templated:
            p = user_path(text, base)
            if not _inside(p, self.folder):
                self.add(
                    "warning",
                    file,
                    where,
                    f"{text} leaves the folder, so a copy of the folder for another "
                    "environment shares it",
                    node,
                    kind,
                )
        if templated or role == "output" or (absolute and _DRIVE.match(text)):
            return
        p = user_path(text, base)
        if role == "glob":
            from d365tool.jobs.files import expand_files

            try:
                hits = expand_files(text, base)
            except (OSError, ValueError):
                hits = []
            if not hits:
                self.add("warning", file, where, f"{text} matches no file now", node, kind)
        elif not p.exists():
            what = "script file" if role == "script" else "input file"
            maker = self.produced.get(p.resolve()) if role == "input" else None
            if maker:
                self.add(
                    "info",
                    file,
                    where,
                    f"{what} {text} doesn't exist yet: {maker} makes it, so run that first",
                    node,
                    kind,
                )
            else:
                self.add("error", file, where, f"{what} {text} not found", node, kind)

    def job(self, rel: str, p: Path, job: Job) -> None:
        from d365tool.jobs.models import Errors, FileDestination

        for level, where, msg in envguard.job_notes(job, self.profiles):
            if where == "job":
                node = "job"
            elif where.startswith("source ") and where[7:] in job.sources:
                node = f"source:{where[7:]}"
            else:
                node = next(
                    (f"dest:{i}" for i in range(len(job.destinations)) if _label(job, i) == where),
                    None,
                )
            self.add(level, rel, where, msg, node)  # type: ignore[arg-type]
        base = p.parent
        for name, src in job.sources.items():
            where, node = f"source {name}", f"source:{name}"
            conn = getattr(src, "connection", None)
            if getattr(src, "path", None):
                self.path(rel, base, where, src.path, role="input", node=node, connection=conn)
            if getattr(src, "files", None):
                self.path(rel, base, where, src.files, role="glob", node=node, connection=conn)
        for i, s in enumerate(job.steps):
            if s.script is not None and s.script.file:
                self.path(
                    rel, base, f"step {s.name}", s.script.file, role="script", node=f"step:{i}"
                )
        for i, d in enumerate(job.destinations):
            if not d.enabled:
                continue
            where, node = _label(job, i), f"dest:{i}"
            if isinstance(d, FileDestination):
                conn = getattr(d, "connection", None)
                self.path(rel, base, where, d.path, role="output", node=node, connection=conn)
            err = getattr(d, "errors", None)
            if isinstance(err, Errors) and err.file:
                self.path(rel, base, where, err.file, role="output", node=node)
        if job.changes_folder:
            self.path(rel, base, "job", job.changes_folder, role="output", node="job")
        for i, a in enumerate(job.post):
            node = f"post:{i}"
            self.path(rel, base, f"after the job {i + 1}", a.from_, role="output", node=node,
                      connection=a.connection)  # fmt: skip
            if a.to:
                self.path(rel, base, f"after the job {i + 1}", a.to, role="output", node=node,
                          connection=a.to_connection or a.connection)  # fmt: skip

    def flow(self, rel: str, p: Path, flow: Any, expected: str | None) -> None:
        from d365tool.jobs import load_job
        from d365tool.jobs.flow_models import HANDLERS, JobTask, ScriptTask

        fp = (flow.profile or "").strip()
        if fp and expected:
            fenv = envguard.base_env(fp, self.profiles)
            want = envguard.base_env(expected, self.profiles)
            if not envguard.same_environment(fenv, want):
                self.add(
                    "error",
                    rel,
                    "flow",
                    f"the flow's profile is {fenv.label}; this folder's environment is "
                    f"{want.label}",
                    None,
                    "flow",
                )
        base = p.parent

        def tasks(items: list[Any], prefix: str) -> None:
            names = {t.name for t in items}
            for t in items:
                path = prefix + t.name
                for c in t.after or []:
                    if c.task not in names:
                        self.add("error", rel, path, f"after: no task '{c.task}' in the same list",
                                 path, "flow")  # fmt: skip
                if isinstance(t, JobTask):
                    self.job_task(rel, base, path, t, flow, expected, load_job)
                elif isinstance(t, ScriptTask) and t.file:
                    self.path(rel, base, path, t.file, role="script", node=path, kind="flow")
                for _branch, kids in t.children():
                    tasks(kids, path + "/")
                for h in HANDLERS:
                    tasks(getattr(t, h), f"{path}/{h}/")

        tasks(flow.tasks, "")
        for h in HANDLERS:
            tasks(getattr(flow, h), f"{h}/")

    def job_task(
        self, rel: str, base: Path, path: str, t: Any, flow: Any, expected: str | None, load: Any
    ) -> None:
        if "{" in t.job:
            return
        jp = base / t.job
        if not jp.is_file():
            self.add("error", rel, path, f"job file {t.job} not found", path, "flow")
            return
        if not _inside(jp, self.folder):
            self.add("warning", rel, path, f"job file {t.job} is outside this folder", path, "flow")
        try:
            job = load(jp)
        except Exception as e:  # noqa: BLE001 - reported as found
            first = str(e).splitlines()[0] if str(e) else type(e).__name__
            self.add("error", rel, path, f"job file {t.job}: {first}", path, "flow")
            return
        tp = (t.profile or "").strip()
        if not tp:
            return
        own = envguard.job_environment(job)
        tenv = envguard.base_env(tp, self.profiles)
        if own:
            env = envguard.base_env(own, self.profiles)
            if tp.lower() == own.lower():
                self.add("info", rel, path, "names the job's own environment; the line can be "
                         "removed", path, "flow")  # fmt: skip
            elif not envguard.same_environment(tenv, env):
                level: Level = "warning" if job.cross_environment else "error"
                self.add(level, rel, path, f"runs job {job.job} on {tenv.label}, the job's "
                         f"environment is {env.label}", path, "flow")  # fmt: skip
        elif expected:
            want = envguard.base_env(expected, self.profiles)
            if not envguard.same_environment(tenv, want):
                self.add("error", rel, path, f"runs job {job.job} on {tenv.label}; this "
                         f"folder's environment is {want.label}", path, "flow")  # fmt: skip


def _label(job: Job, i: int) -> str:
    from d365tool.jobs.runner import destination_label

    return destination_label(job, i)


def strip_profile(text: str) -> str:
    """A job or flow file without its top-level `profile:` line."""
    return _PROFILE_LINE.sub("", text.replace("\r\n", "\n"))


def strip_env_lines(text: str, kind: str) -> str:
    """What two copies of a file must share: without the top-level `profile:` line and, for a
    flow, its `flow:` name (a copy may name its flow after its environment)."""
    text = strip_profile(text)
    return _FLOW_NAME_LINE.sub("", text) if kind == "flow" else text


def _produced(jobs: list[tuple[str, Path, Any]]) -> dict[Path, str]:
    """Local files the folder's jobs write (file destinations), by resolved path."""
    from d365tool.connectors.storage import is_remote
    from d365tool.jobs.models import FileDestination
    from d365tool.oscompat import user_path

    out: dict[Path, str] = {}
    for rel, p, job in jobs:
        for d in job.destinations:
            if (
                isinstance(d, FileDestination)
                and d.enabled
                and not d.connection
                and not is_remote(d.path)
                and not _TEMPLATED.search(d.path)
            ):
                out.setdefault(user_path(d.path, p.parent).resolve(), rel)
    return out


def compare_folders(folder: Path, other: Path) -> list[EnvFinding]:
    """Job and flow files of `folder` that differ from `other`'s beyond the top-level
    `profile:` line, and those only one side has."""
    out: list[EnvFinding] = []

    def index(root: Path) -> dict[str, str]:
        got: dict[str, str] = {}
        for p in _files(root):
            try:
                text = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if _kind(text):
                got[p.relative_to(root).as_posix()] = text
        return got

    mine, theirs = index(folder), index(other)
    name = other.name or str(other)
    for rel in sorted(set(mine) | set(theirs)):
        kind: Literal["job", "flow"] = (
            "flow" if _kind(mine.get(rel) or theirs[rel]) == "flow" else "job"
        )
        if rel not in theirs:
            out.append(
                EnvFinding("warning", rel, "compare", f"only here, not in {name}", None, kind)
            )
            continue
        if rel not in mine:
            out.append(EnvFinding("warning", rel, "compare", f"only in {name}", None, kind))
            continue
        a = strip_env_lines(mine[rel], kind).splitlines()
        b = strip_env_lines(theirs[rel], kind).splitlines()
        if a == b:
            continue
        diff = [
            x
            for x in difflib.unified_diff(b, a, f"{name}/{rel}", rel, n=0, lineterm="")
            if not x.startswith(("---", "+++", "@@"))
        ]
        here = folder.name or str(folder)
        shown = "; ".join(
            f"{name}: {x[1:].strip()}" if x.startswith("-") else f"{here}: {x[1:].strip()}"
            for x in diff[:4]
        )
        more = f" (+{len(diff) - 4} more)" if len(diff) > 4 else ""
        out.append(
            EnvFinding(
                "warning",
                rel,
                "compare",
                f"differs from {name}/{rel} beyond the job's profile line: {shown}{more}",
                None,
                kind,
            )
        )
    return out


def check_folder(
    folder: Path,
    *,
    expect: str | None = None,
    compare: Path | None = None,
    profiles: dict[str, Profile] | None = None,
) -> EnvCheck:
    """Findings for every job and flow under `folder` (see the module docstring)."""
    from d365tool.jobs.flow_runner import load_flow
    from d365tool.jobs.io import yaml_load
    from d365tool.jobs.models import Job

    folder = Path(folder)
    profiles = envguard.known_profiles() if profiles is None else profiles
    rep = EnvCheck(folder=folder, compared=compare)
    if not folder.is_dir():
        rep.findings.append(
            EnvFinding("error", "", "folder", f"{folder} is not a folder", None, "folder")
        )
        return rep
    c = _Checker(folder, profiles)
    jobs: list[tuple[str, Path, Job]] = []
    flows: list[tuple[str, Path, Any]] = []
    for p in _files(folder):
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        kind = _kind(text)
        if kind is None:
            continue
        rel = p.relative_to(folder).as_posix()
        try:
            if kind == "job":
                jobs.append((rel, p, Job.model_validate(yaml_load(text))))
            else:
                flows.append((rel, p, load_flow(p)))
        except Exception as e:  # noqa: BLE001 - reported as found
            first = str(e).splitlines()[0] if str(e) else type(e).__name__
            c.add("error", rel, kind, f"can't read it: {first}", None, kind)  # type: ignore[arg-type]
    rep.jobs, rep.flows = len(jobs), len(flows)
    for rel, _p, job in jobs:
        rep.profiles.setdefault(envguard.job_environment(job) or "", []).append(rel)
    expected, source = (expect, "--expect") if expect else _settings(folder)
    if not expected:
        used = Counter({k: len(v) for k, v in rep.profiles.items() if k})
        if used:
            top = used.most_common()
            expected, source = top[0][0], "most jobs"
            if len(top) > 1 and top[0][1] == top[1][1]:
                c.add(
                    "warning",
                    "",
                    "folder",
                    "jobs here are split between "
                    + ", ".join(f"{k} ({n})" for k, n in top)
                    + "; set the folder's environment (environment: in d365-project.yaml, "
                    "or --expect) to say which is right",
                    None,
                    "folder",
                )
    rep.expected, rep.expected_from = expected, source
    c.produced = _produced(jobs)
    want = envguard.base_env(expected, profiles) if expected else None
    for rel, p, job in jobs:
        own = envguard.job_environment(job)
        if want is not None and own:
            env = envguard.base_env(own, profiles)
            if not envguard.same_environment(env, want):
                c.add(
                    "error",
                    rel,
                    "job",
                    f"runs on {env.label}; this folder's environment is {want.label} ({source})",
                    "job",
                )
        elif not own:
            c.add(
                "warning",
                rel,
                "job",
                "names no environment (profile:), so it runs on whichever one is picked",
                "job",
            )
        c.job(rel, p, job)
    for rel, p, flow in flows:
        c.flow(rel, p, flow, expected)
    rep.findings = c.out
    if compare is not None:
        if not Path(compare).is_dir():
            rep.findings.append(
                EnvFinding("error", "", "compare", f"{compare} is not a folder", None, "folder")
            )
        else:
            rep.findings += compare_folders(folder, Path(compare))
    return rep
