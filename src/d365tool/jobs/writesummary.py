"""What a real run will write, and where: the summary a write confirmation shows.

    This run will write to Dataverse:
     • account: 1,234 updates, 5 creates — environment contoso-uat.crm.dynamics.com, profile uat

A job's summary comes from its dry run's report (planned counts by action, and, when the
dry run read the current records, how many of those rows change something and how many
change nothing); a flow has no plan, so its summary lists each job task's enabled
destinations with their action. Lines are grouped by the environment they write to (a
destination's `profile:` override, else the job's profile). A profile that doesn't allow
writes (`read_only`) or isn't configured is a `problem`: a real run isn't offered. A run
asked for anyway on a read-only profile runs as a dry run. So is a read-only data
connection something would send through (`connections`): a real run would refuse it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from d365tool.config import ConfigError, Profile
from d365tool.jobs.models import DataverseDestination, Job, ODataDestination

if TYPE_CHECKING:
    from d365tool.jobs.runner import JobReport

# Profile name -> (resolved name, profile), or None when there is no such profile.
Resolve = Callable[[str], tuple[str, Profile] | None]
KINDS = {"dataverse": "Dataverse", "fo": "Finance & Operations", "bc": "Business Central"}


@dataclass
class WriteLine:
    table: str
    what: str
    kind: str = ""
    profile: str = ""
    where: str = ""
    # Flow job task path.
    task: str = ""
    # False: listed for information only (a task that writes local files only, ...).
    writes: bool = True
    # The environment's URL.
    url: str = ""
    # From the dry run's before -> after comparison: rows that change something / nothing.
    changed: int | None = None
    unchanged: int | None = None
    # Rows the destination's guards held back (not written), when it has guards.
    held: int | None = None

    @property
    def held_text(self) -> str:
        return "" if self.held is None else f"held by guards: {self.held:,}"

    @property
    def split(self) -> str:
        if self.changed is None or self.unchanged is None:
            return ""
        return f"{self.changed:,} changed, {self.unchanged:,} unchanged"

    def text(self) -> str:
        if not self.writes:
            return f"task {self.task}: {self.what}" if self.task else self.what
        out = f"{self.table}: {self.what}"
        if self.split:
            out += f" ({self.split})"
        if self.held_text:
            out += f", {self.held_text}"
        if self.task:
            out += f" (task {self.task})"
        return out + (f" — {self.where}" if self.where else "")


@dataclass
class WriteSummary:
    lines: list[WriteLine] = field(default_factory=list)
    # Why a real run would be refused (read-only or unknown profiles).
    problems: list[str] = field(default_factory=list)
    # Profiles that need writes switched on.
    read_only: list[str] = field(default_factory=list)
    # Problems other than read-only profiles (profiles that aren't configured).
    blocking: list[str] = field(default_factory=list)
    # Profiles with writes on that a real run would write to.
    writable: list[str] = field(default_factory=list)
    # Destinations that send data off this machine without being environment writes (HTTP,
    # SQL Server, databases, email, remote files).
    external: list[str] = field(default_factory=list)
    # Every environment the run reads from and writes to (`envguard.EnvUse`).
    environments: list[Any] = field(default_factory=list)
    # Other environments a job reads or writes on purpose (`cross_environment: true`).
    crossing: list[str] = field(default_factory=list)
    # Read-only data connections a real run would send through (it would be refused).
    connections: list[str] = field(default_factory=list)

    @property
    def nothing_to_confirm(self) -> bool:
        """A real run can't change an environment or send data out: destinations writing to
        read-only profiles run dry by themselves, and everything else writes local files."""
        return not self.writable and not self.external and not self.blocking

    @property
    def writes(self) -> list[WriteLine]:
        return [x for x in self.lines if x.writes]

    @property
    def kinds(self) -> list[str]:
        return list(dict.fromkeys(x.kind for x in self.writes if x.kind))

    def headline(self) -> str:
        if not self.writes:
            return "This run writes nothing to Dataverse, Finance & Operations or Business Central."
        return f"This run will write to {_join(self.kinds)}:"

    def lead(self) -> str:
        """One plain sentence a write confirmation opens with: what happens, and where.

        "This writes to environment uat: account (1,234 updates, 5 creates); contact (12
        creates)."
        """
        if self.problems:
            return f"Nothing can be written yet: {self.problems[0].rstrip('.')}."
        by_env: dict[str, list[str]] = {}
        for x in self.writes:
            by_env.setdefault(x.profile or "the environment", []).append(f"{x.table} ({x.what})")
        if not by_env:
            if self.external:
                return f"This sends data out ({_join(self.external)}); no environment is written."
            return "This writes nothing to an environment; only local files are written."
        if len(by_env) == 1:
            env, what = next(iter(by_env.items()))
            return f"This writes to environment {env}: {'; '.join(what)}."
        parts = "; ".join(f"{env}: {', '.join(what)}" for env, what in by_env.items())
        return f"This writes to environments {_join(list(by_env))}: {parts}."

    def text(self) -> str:
        out = [self.headline(), *(f" • {x.text()}" for x in self.lines)]
        if self.environments:
            out.append("Environments:")
            out += [f" • {u.text()}" for u in self.environments]
        out += [f"Another environment, allowed: {c}" for c in self.crossing]
        return "\n".join(out + self.problems)

    def add_environments(
        self,
        job: Job,
        profile_name: str,
        *,
        task: str = "",
        base_dir: Path | None = None,
        refused: list[str] | None = None,
        run_config: Profile | None = None,
        resolve: Resolve | None = None,
    ) -> None:
        """The environments a run of `job` on `profile_name` reads and writes, and why a
        real run is refused (`refused`: from the dry run's report, else worked out)."""
        from d365tool.jobs import envguard

        resolve = resolve or configured
        names = {
            job.profile or "",
            *(getattr(x, "profile", None) or "" for x in job.sources.values()),
        }
        names |= {getattr(d, "profile", None) or "" for d in job.destinations}
        known: dict[str, Profile] = {}
        for n in sorted(x.strip() for x in names if x and x.strip()):
            got = resolve(n)
            if got is not None:
                known[n] = got[1]
        run_config = run_config or known.get(profile_name)

        self.environments += envguard.uses(
            job, profile_name, known, task=task, run_config=run_config
        )
        found = envguard.run_mismatches(
            job, profile_name, known, base_dir=base_dir, run_config=run_config
        )
        if refused is None:
            refused = [m.message for m in envguard.blocking(job, found)]
        for m in refused:
            msg = f"Environment mismatch{' in task ' + task if task else ''}: {m}."
            if msg not in self.problems:
                self.problems.append(msg)
                self.blocking.append(msg)
        for m in envguard.allowed(job, found):
            self.crossing.append(f"task {task}: {m.message}" if task else m.message)

    def add_connection_writes(self, items: list[tuple[str, Any]]) -> None:
        """(where, destination / file action / task) pairs: each read-only data connection
        they would send through is a problem; a real run refuses it."""
        from d365tool import writeguard

        for where, item in items:
            for n in writeguard.read_only_connections(writeguard.write_connections(item)):
                if n in self.connections:
                    continue
                self.connections.append(n)
                msg = (
                    f"Data connection '{n}' is read-only ({where}); switch writes on first: "
                    f"d365 connection set {n} --allow-writes"
                )
                self.problems.append(msg)
                self.blocking.append(msg)

    def _add(self, line: WriteLine, prof: Profile | None) -> None:
        self.lines.append(line)
        if not line.writes or not line.profile:
            return
        if prof is None:
            msg = f"Profile '{line.profile}' is not configured."
            if msg not in self.blocking:
                self.blocking.append(msg)
        elif prof.allow_writes:
            if line.profile not in self.writable:
                self.writable.append(line.profile)
            return
        else:
            if line.profile in self.read_only:
                return
            self.read_only.append(line.profile)
            msg = (
                f"Profile '{line.profile}' is read-only; switch writes on first: "
                f"d365 profile set {line.profile} --allow-writes"
            )
        if msg not in self.problems:
            self.problems.append(msg)

    def _group(self) -> WriteSummary:
        """Lines that write grouped by environment (first seen first), notes after."""
        order = {w: i for i, w in reversed(list(enumerate(x.where for x in self.writes)))}
        self.lines = sorted(self.writes, key=lambda x: order[x.where]) + [
            x for x in self.lines if not x.writes
        ]
        return self


def configured(name: str) -> tuple[str, Profile] | None:
    from d365tool.config import get_profile

    try:
        return get_profile(name)
    except ConfigError:
        return None


def environment(profile_name: str, profile: Profile | None) -> str:
    """`environment <name> (<host>), profile <profile>` (the name only when the profile has
    one, e.g. a Business Central environment)."""
    if profile is None:
        return f"profile {profile_name} (not configured)"
    host = urlparse(profile.url).hostname or profile.url
    name = f"{profile.environment} ({host})" if profile.environment else host
    return f"environment {name}, profile {profile_name}"


def counts_text(counts: dict[str, int]) -> str:
    """`1,234 updates, 5 creates`."""
    return ", ".join(f"{n:,} {op}{'' if n == 1 else 's'}" for op, n in counts.items() if n)


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


class _Profiles:
    def __init__(self, profile_name: str, profile: Profile | None, resolve: Resolve) -> None:
        self.default = (profile_name, profile)
        self.resolve = resolve
        self.seen: dict[str, tuple[str, Profile | None]] = {}

    def get(self, name: str | None) -> tuple[str, Profile | None]:
        if not name or name.lower() == self.default[0].lower():
            return self.default
        key = name.lower()
        if key not in self.seen:
            got = self.resolve(name)
            self.seen[key] = got if got is not None else (name, None)
        return self.seen[key]


def _local_file(d: Any) -> bool:
    from d365tool.connectors.storage import is_remote
    from d365tool.jobs.models import FileDestination

    return isinstance(d, FileDestination) and not d.connection and not is_remote(d.path)


def connection_items(job: Job, task: str = "") -> list[tuple[str, Any]]:
    """What in a job can send through a data connection, with where it is."""
    from d365tool.jobs.models import DataverseFilesSource

    if job.local_only:
        return []
    pre = f"task {task}, " if task else ""
    out: list[tuple[str, Any]] = []
    for i, d in enumerate(job.destinations):
        if d.enabled:
            label = getattr(d, "name", None) or getattr(d, "description", None) or str(i)
            out.append((f"{pre}destination {label}", d))
    for name, src in job.sources.items():
        if isinstance(src, DataverseFilesSource):
            out.append((f"{pre}source {name}", src))
    out += [(f"{pre}post[{i}]", a) for i, a in enumerate(job.post)]
    return out


def _kind(d: Any) -> str | None:
    if isinstance(d, DataverseDestination):
        return KINDS["dataverse"]
    if isinstance(d, ODataDestination):
        return KINDS.get(d.type)
    return None


def plan_summary(
    job: Job,
    report: JobReport,
    profile_name: str,
    profile: Profile | None,
    resolve: Resolve = configured,
) -> WriteSummary:
    """From a dry run's report: one line per destination that plans writes, with its
    planned counts by action."""
    out = WriteSummary()
    profiles = _Profiles(profile_name, profile, resolve)
    for d in report.destinations:
        dest = job.destinations[d.index] if 0 <= d.index < len(job.destinations) else None
        kind = _kind(dest) if dest is not None else KINDS.get(d.type)
        counts = {k: v for k, v in d.counts.items() if v}
        if kind is None or not counts or (dest is not None and not dest.enabled):
            continue
        pname, prof = profiles.get(getattr(dest, "profile", None))
        line = WriteLine(
            table=d.target,
            what=counts_text(counts),
            kind=kind,
            profile=pname,
            where=environment(pname, prof),
            url=prof.url if prof is not None else "",
        )
        if getattr(d, "compared", False) and any(k != "create" for k in counts):
            line.changed, line.unchanged = d.changed_rows, d.unchanged_rows
        if getattr(d, "guards", None):
            line.held = d.held_by_guard
        out._add(line, prof)
        if getattr(d, "guard_stop", False):
            msg = (
                f"{d.label}: a guard with on_fail: stop failed in the dry run; a real run "
                "stops before writing (see the review's Guards sheet)"
            )
            out.problems.append(msg)
            out.blocking.append(msg)
        if getattr(d, "precision_stop", False):
            msg = (
                f"{d.label}: numbers with more decimals than their column keeps; a real run "
                "stops before writing (options: precision)"
            )
            out.problems.append(msg)
            out.blocking.append(msg)
    out.add_environments(
        job,
        profile_name,
        refused=list(getattr(report, "environment_errors", None) or []),
        run_config=profile,
        resolve=resolve,
    )
    out.add_connection_writes(connection_items(job))
    return out._group()


def job_summary(
    job: Job,
    profile_name: str,
    profile: Profile | None,
    resolve: Resolve = configured,
    task: str = "",
    out: WriteSummary | None = None,
    base_dir: Path | None = None,
) -> WriteSummary:
    """Without a plan: each enabled Dataverse / F&O / Business Central destination with its
    action, and the environments the run reads and writes."""
    out = out if out is not None else WriteSummary()
    out.add_environments(
        job, profile_name, task=task, base_dir=base_dir, run_config=profile, resolve=resolve
    )
    profiles = _Profiles(profile_name, profile, resolve)
    for i, d in enumerate(job.destinations):
        kind = _kind(d)
        if kind is None and d.enabled and not _local_file(d):
            label = getattr(d, "name", None) or getattr(d, "description", None) or str(i)
            out.external.append(f"{task + ': ' if task else ''}{label}")
        if kind is None or not d.enabled:
            continue
        pname, prof = profiles.get(d.profile)
        table = d.entity
        line = WriteLine(
            table=table,
            what=d.action,
            kind=kind,
            profile=pname,
            where=environment(pname, prof),
            task=task,
            url=prof.url if prof is not None else "",
        )
        out._add(line, prof)
    out.add_connection_writes(connection_items(job, task))
    return out


def read_only_profiles(
    job: Job,
    profile_name: str,
    profile: Profile | None,
    *,
    local_only: bool = False,
    resolve: Resolve = configured,
) -> list[str]:
    """The read-only profiles a real run of the job would write to (it runs dry then)."""
    if local_only or job.local_only:
        return []
    return job_summary(job, profile_name, profile, resolve).read_only


def flow_summary(
    flow: Any,
    base_dir: Path,
    flow_profile: str | None,
    *,
    override: str | None = None,
    local_only: bool = False,
    resolve: Resolve = configured,
    load: Callable[[Path], Job] | None = None,
) -> WriteSummary:
    """Each enabled job task's writes, as the flow would run them: the job's profile is
    `override` (`--profile`), else the task's, the job's own, then the flow's."""
    from d365tool.jobs.flow_models import JobTask, walk
    from d365tool.jobs.validate import PLACEHOLDER_PROFILE

    if load is None:
        from d365tool.jobs import load_job as load
    out = WriteSummary()
    off: list[str] = []
    for path, t in walk(flow.tasks):
        if any(path.startswith(p + "/") for p in off):
            continue
        if not t.enabled:
            off.append(path)
            continue
        if not isinstance(t, JobTask):
            if not local_only:
                out.add_connection_writes([(f"task {path}", t)])
            continue

        def note(what: str, path: str = path) -> None:
            out.lines.append(WriteLine(table="", what=what, task=path, writes=False))

        if t.dry_run:
            note("dry run only, nothing written")
            continue
        if "{" in t.job:
            note(f"job file {t.job} is chosen when the flow runs; its writes aren't listed")
            continue
        try:
            job = load(base_dir / t.job)
        except Exception as e:  # noqa: BLE001 - listed, the run reports it properly
            note(f"can't read {t.job}: {e}")
            continue
        jp = (job.profile or "").strip()
        name = override or t.profile or (jp if jp and jp != PLACEHOLDER_PROFILE else None)
        name = name or flow_profile
        where = (base_dir / t.job).parent
        if local_only or job.local_only:
            note("local files only")
            if name:
                out.add_environments(job, name, task=path, base_dir=where, resolve=resolve)
            continue
        if not name:
            if any(_kind(d) and d.enabled for d in job.destinations):
                note("no profile to write to")
            continue
        got = resolve(name)
        pname, prof = got if got is not None else (name, None)
        job_summary(job, pname, prof, resolve, task=path, out=out, base_dir=where)
    return out._group()
