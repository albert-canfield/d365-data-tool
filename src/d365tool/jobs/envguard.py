"""Which environments a job reads and writes, and when a real run must not start.

A job runs on one environment: its `profile:`, else the one the run is started on. A source
or destination may name its own `profile:`, a flow task or `--profile` may run the job on
another environment, and a project folder may expect one (`environment:` in
`d365-project.yaml`). Pointing at another environment of the same kind (another Dataverse
for a Dataverse job) is a mismatch: a real run is refused unless the job says
`cross_environment: true`. A folder's expected environment holds whatever the job says.
Dry runs still run (they never write) and show the mismatch.

Two profile names for the same URL are the same environment; an `fo` / `bc` profile named
by a Dataverse job is another system, listed but not a mismatch.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

if TYPE_CHECKING:
    from d365tool.config import Profile
    from d365tool.jobs.models import Job

PLACEHOLDER = "<set me>"
OPT_IN = "cross_environment: true"


def job_environment(job: Job) -> str | None:
    """The job's own `profile:`, None when it has none (or the import placeholder)."""
    p = (job.profile or "").strip()
    return p if p and p != PLACEHOLDER else None


def known_profiles() -> dict[str, Profile]:
    from d365tool.config import ConfigError, load_profiles

    try:
        return load_profiles()
    except ConfigError:
        return {}


@dataclass(frozen=True)
class Env:
    profile: str
    host: str | None = None
    kind: str | None = None  # dataverse, fo, bc; None: not configured

    @property
    def label(self) -> str:
        return f"{self.profile} ({self.host})" if self.host else self.profile


def env_of(name: str, profiles: dict[str, Profile], kind: str | None = None) -> Env:
    """The environment of profile `name`; `kind` is the system when the profile isn't
    configured (a part's type: dataverse, fo, bc)."""
    p = profiles.get(name)
    if p is None:
        low = {k.lower(): v for k, v in profiles.items()}
        p = low.get(name.lower())
    if p is None:
        return Env(name, None, kind)
    host = urlparse(p.url).hostname or p.url or None
    if p.environment and host:
        host = f"{host}/{p.environment}"
    return Env(name, host, p.kind.value)


def same_environment(a: Env, b: Env) -> bool:
    if a.profile.lower() == b.profile.lower():
        return True
    return bool(a.host and b.host and a.host.lower() == b.host.lower() and a.kind == b.kind)


def other_system(a: Env, b: Env) -> bool:
    return bool(a.kind and b.kind and a.kind != b.kind)


Status = Literal["other", "same", "alias", "system", "unknown"]


@dataclass
class Pin:
    """A source or enabled destination that names its own `profile:`."""

    role: Literal["source", "destination"]
    name: str
    node: str  # designer node id: source:<name> / dest:<index>
    where: str  # finding location: "source <name>" / the destination's label
    env: Env
    # other: another environment (a mismatch); same: the job's own profile; alias: another
    # profile for the job's environment; system: another kind (F&O / BC for a Dataverse
    # job); unknown: the job names no environment to compare with.
    status: Status
    base: Env | None = None

    @property
    def what(self) -> str:
        return f"{self.role} {self.name}"

    @property
    def verb(self) -> str:
        return "reads from" if self.role == "source" else "writes to"

    def message(self) -> str:
        if self.status == "same":
            return f"{self.what} names the job's own environment; the line can be removed"
        if self.status == "alias" and self.base is not None:
            return (
                f"{self.what} names profile {self.env.profile}, the same environment as the "
                f"job's {self.base.label}; the line can be removed"
            )
        if self.status == "unknown" or self.base is None:
            return (
                f"{self.what} always {self.verb} environment {self.env.label}, whichever "
                "environment the job runs on"
            )
        return (
            f"{self.what} {self.verb} environment {self.env.label}, the job runs on "
            f"{self.base.label}"
        )


def status_of(env: Env, base: Env | None) -> Status:
    if base is None:
        return "unknown"
    if env.profile.lower() == base.profile.lower():
        return "same"
    if other_system(env, base):
        return "system"
    if same_environment(env, base):
        return "alias"
    return "other"


def system_of(part: Any) -> str:
    """The system a source or destination reads or writes: fo / bc for those types, else
    Dataverse."""
    t = part if part is None or isinstance(part, str) else getattr(part, "type", None)
    return t if t in ("fo", "bc") else "dataverse"


def base_env(name: str, profiles: dict[str, Profile]) -> Env:
    """The environment a job runs on (a Dataverse one when its profile isn't configured)."""
    return env_of(name, profiles, "dataverse")


def with_run(
    profiles: dict[str, Profile] | None, name: str, run: Profile | None
) -> dict[str, Profile]:
    profiles = known_profiles() if profiles is None else profiles
    return {**profiles, name: run} if run is not None else profiles


def pins(job: Job, base: str | None, profiles: dict[str, Profile] | None = None) -> list[Pin]:
    """Sources and enabled destinations with a `profile:`, compared with `base` (the
    environment the job runs on; None: unknown)."""
    from d365tool.jobs.runner import destination_label

    profiles = known_profiles() if profiles is None else profiles
    benv = base_env(base, profiles) if base else None
    out: list[Pin] = []
    for name, src in job.sources.items():
        p = str(getattr(src, "profile", None) or "").strip()
        if p:
            env = env_of(p, profiles, system_of(src))
            st = status_of(env, benv)
            out.append(Pin("source", name, f"source:{name}", f"source {name}", env, st, benv))
    for i, d in enumerate(job.destinations):
        p = str(getattr(d, "profile", None) or "").strip()
        if p and d.enabled:
            env = env_of(p, profiles, system_of(d))
            label = destination_label(job, i)
            st = status_of(env, benv)
            out.append(Pin("destination", label, f"dest:{i}", label, env, st, benv))
    return out


@dataclass
class Mismatch:
    message: str
    # cross_environment: true allows it (a folder's expected environment always holds).
    waivable: bool = True
    node: str | None = None


def folder_environment(base_dir: Path | None) -> tuple[str, Path] | None:
    if base_dir is None:
        return None
    from d365tool.projects import expected_environment

    try:
        return expected_environment(base_dir)
    except OSError:
        return None


def run_mismatches(
    job: Job,
    run_profile: str,
    profiles: dict[str, Profile] | None = None,
    *,
    base_dir: Path | None = None,
    run_config: Profile | None = None,
) -> list[Mismatch]:
    """Everything that makes a run of `job` on `run_profile` (configured as `run_config`)
    touch an environment other than the job's (and the folder's)."""
    profiles = with_run(profiles, run_profile, run_config)
    run = base_env(run_profile, profiles)
    out: list[Mismatch] = []
    folder = folder_environment(base_dir)
    if folder is not None:
        want = base_env(folder[0], profiles)
        if not same_environment(want, run):
            out.append(
                Mismatch(
                    f"this folder ({folder[1].name}) is the {want.profile} copy (environment: "
                    f"{want.profile} in d365-project.yaml); the job runs on {run.label}",
                    waivable=False,
                )
            )
    own = job_environment(job)
    if own:
        env = base_env(own, profiles)
        if not same_environment(env, run) and not other_system(env, run):
            out.append(
                Mismatch(f"the job's environment is {env.label}; this run is on {run.label}")
            )
    for p in pins(job, run_profile, profiles):
        if p.status == "other":
            out.append(Mismatch(p.message(), node=p.node))
    return out


def blocking(job: Job, found: list[Mismatch]) -> list[Mismatch]:
    return [m for m in found if not (m.waivable and job.cross_environment)]


def allowed(job: Job, found: list[Mismatch]) -> list[Mismatch]:
    return [m for m in found if m.waivable and job.cross_environment]


def refusal(job: Job, found: list[Mismatch]) -> str:
    lines = "\n- ".join(m.message for m in found)
    text = f"environment mismatch, nothing was read or written:\n- {lines}"
    if all(m.waivable for m in found):
        text += (
            f"\nIf job '{job.job}' copies between environments on purpose, add `{OPT_IN}` to it."
        )
    return text


def job_notes(
    job: Job, profiles: dict[str, Profile] | None = None, *, base_dir: Path | None = None
) -> list[tuple[str, str, str]]:
    """(level, where, message) findings for job validation: overrides of the job's
    environment, redundant ones, and a job on another environment than its folder."""
    profiles = known_profiles() if profiles is None else profiles
    own = job_environment(job)
    out: list[tuple[str, str, str]] = []
    folder = folder_environment(base_dir)
    if folder is not None and own:
        want = base_env(folder[0], profiles)
        env = base_env(own, profiles)
        if not same_environment(want, env):
            out.append(
                (
                    "error",
                    "environment",
                    f"this folder ({folder[1].name}) is the {want.profile} copy (environment: "
                    f"{want.profile} in d365-project.yaml), but the job runs on {env.label}; "
                    "a real run is refused",
                )
            )
    crossing = False
    for p in pins(job, own, profiles):
        if p.status in ("same", "alias"):
            out.append(("info", p.where, p.message()))
        elif p.status == "unknown":
            out.append(("warning", p.where, p.message()))
        elif p.status == "other":
            crossing = True
            if job.cross_environment:
                out.append(("warning", p.where, f"{p.message()} (allowed: {OPT_IN})"))
            else:
                out.append(
                    (
                        "error",
                        p.where,
                        f"{p.message()}; a real run is refused unless the job says {OPT_IN}",
                    )
                )
    if job.cross_environment and not crossing:
        out.append(
            (
                "info",
                "job",
                f"{OPT_IN} is set but no source or destination names another environment; "
                "without it a mismatch is refused",
            )
        )
    return out


@dataclass
class EnvUse:
    """One environment a run reads from or writes to."""

    role: Literal["reads", "writes"]
    env: Env
    parts: list[str]
    # Not the environment the job runs on (an environment-to-environment copy).
    other: bool = False
    # A real run is refused because of it.
    blocked: bool = False
    task: str = ""

    def text(self) -> str:
        what = "Reads from" if self.role == "reads" else "Writes to"
        out = f"{what} {self.env.label}: {', '.join(self.parts)}"
        if self.task:
            out += f" (task {self.task})"
        if self.blocked:
            out += " [another environment: refused]"
        elif self.other:
            out += " [another environment]"
        return out


def uses(
    job: Job,
    run_profile: str,
    profiles: dict[str, Profile] | None = None,
    *,
    task: str = "",
    run_config: Profile | None = None,
) -> list[EnvUse]:
    """Every environment a run on `run_profile` reads from and writes to, with what reads
    or writes it (Dataverse, F&O and Business Central sources and enabled destinations)."""
    from d365tool.jobs.models import (
        DATAVERSE_SOURCES,
        DataverseDestination,
        ODataDestination,
        ODataSource,
    )
    from d365tool.jobs.runner import destination_label

    profiles = with_run(profiles, run_profile, run_config)
    run = base_env(run_profile, profiles)
    groups: dict[tuple[str, str], EnvUse] = {}

    def add(role: Literal["reads", "writes"], name: str | None, part: str, x: Any) -> None:
        env = env_of(name, profiles, system_of(x)) if name else run
        key = (role, env.profile.lower())
        if key not in groups:
            other = not same_environment(env, run) and not other_system(env, run)
            groups[key] = EnvUse(role, env, [], other=other, task=task)
            groups[key].blocked = other and not job.cross_environment
        groups[key].parts.append(part)

    for name, src in job.sources.items():
        if isinstance(src, (*DATAVERSE_SOURCES, ODataSource)):
            add("reads", str(getattr(src, "profile", None) or "").strip() or None, name, src)
    for i, d in enumerate(job.destinations):
        if d.enabled and isinstance(d, DataverseDestination | ODataDestination):
            add("writes", (d.profile or "").strip() or None, destination_label(job, i), d)
    own = job_environment(job)
    if own and not job.cross_environment:
        env = base_env(own, profiles)
        if not same_environment(env, run) and not other_system(env, run):
            for u in groups.values():
                u.blocked = True
    return list(groups.values())


@dataclass
class TaskEnv:
    """A job task of a flow, the environment it runs on, and what doesn't match."""

    path: str
    job: Job
    profile: str
    mismatches: list[Mismatch]

    @property
    def blocking(self) -> list[Mismatch]:
        return blocking(self.job, self.mismatches)

    @property
    def allowed(self) -> list[Mismatch]:
        return allowed(self.job, self.mismatches)


def flow_tasks(
    flow: Any,
    base_dir: Path,
    flow_profile: str | None,
    *,
    override: str | None = None,
    profiles: dict[str, Profile] | None = None,
    load: Any = None,
) -> list[TaskEnv]:
    """Each enabled job task (with a fixed job file) and the environment it runs on, as the
    flow's launcher picks it: `override` (`--profile`), else the task's, the job's own, the
    flow's."""
    from d365tool.jobs.flow_models import JobTask, walk

    if load is None:
        from d365tool.jobs import load_job as load
    profiles = known_profiles() if profiles is None else profiles
    out: list[TaskEnv] = []
    off: list[str] = []
    for path, t in walk(flow.tasks):
        if any(path.startswith(p + "/") for p in off):
            continue
        if not t.enabled:
            off.append(path)
            continue
        if not isinstance(t, JobTask) or "{" in t.job:
            continue
        file = Path(base_dir) / t.job
        try:
            job = load(file)
        except Exception:  # noqa: BLE001 - the run (and validation) report it
            continue
        name = override or (t.profile or "").strip() or job_environment(job) or flow_profile
        if not name:
            continue
        found = run_mismatches(job, name, profiles, base_dir=file.parent)
        out.append(TaskEnv(path, job, name, found))
    return out


def flow_refusal(flow_name: str, tasks: list[TaskEnv]) -> str | None:
    """Why a real run of the flow is refused, or None."""
    bad = [t for t in tasks if t.blocking]
    if not bad:
        return None
    lines = [f"task {t.path}: {m.message}" for t in bad for m in t.blocking]
    text = (
        f"flow '{flow_name}': environment mismatch, nothing was read or written:\n- "
        + "\n- ".join(lines)
    )
    if all(m.waivable for t in bad for m in t.blocking):
        text += f"\nIf a job copies between environments on purpose, add `{OPT_IN}` to that job."
    return text
