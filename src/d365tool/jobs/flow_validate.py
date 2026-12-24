"""Offline checks for a flow: names, precedence (unknown tasks, cycles), expressions,
`{name}` templates, variables, data connections and the job files it runs."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from d365tool.config import DATABASE_KINDS, STORAGE_KINDS, ConfigError, load_data_connections
from d365tool.jobs.flow_expr import FlowExpressionError, compile_check, template_names
from d365tool.jobs.flow_models import (
    HANDLERS,
    SYSTEM_VARS,
    FileTask,
    Flow,
    ForeachTask,
    ForTask,
    HttpTask,
    IfTask,
    JobTask,
    MailTask,
    ParallelTask,
    ProcessTask,
    ScriptTask,
    SetTask,
    SqlTask,
    TaskBase,
    WaitTask,
)
from d365tool.jobs.validate import Finding

SQL_KINDS = frozenset({"sqlserver", *DATABASE_KINDS})


def dependencies(tasks: list[Any]) -> dict[str, list[tuple[str, str, str | None]]]:
    """name -> [(predecessor, on, when)] including the implicit "after the previous task"."""
    out: dict[str, list[tuple[str, str, str | None]]] = {}
    prev: str | None = None
    for t in tasks:
        if t.after is None:
            out[t.name] = [(prev, "success", None)] if prev else []
        else:
            out[t.name] = [(c.task, c.on, c.when) for c in t.after]
        prev = t.name
    return out


def find_cycle(deps: dict[str, list[tuple[str, str, str | None]]]) -> list[str] | None:
    state: dict[str, int] = {}

    def visit(n: str, trail: list[str]) -> list[str] | None:
        if state.get(n) == 2:
            return None
        if state.get(n) == 1:
            return [*trail[trail.index(n) :], n]
        state[n] = 1
        for p, _, _ in deps.get(n, []):
            if p in deps:
                hit = visit(p, [*trail, n])
                if hit:
                    return hit
        state[n] = 2
        return None

    for n in deps:
        hit = visit(n, [])
        if hit:
            return list(reversed(hit))
    return None


def order(tasks: list[Any]) -> list[Any]:
    """Tasks in a run order that respects precedence (stable: list order breaks ties)."""
    deps = dependencies(tasks)
    by = {t.name: t for t in tasks}
    done: list[Any] = []
    seen: set[str] = set()

    def visit(n: str, stack: set[str]) -> None:
        if n in seen or n in stack or n not in by:
            return
        stack.add(n)
        for p, _, _ in deps[n]:
            visit(p, stack)
        stack.discard(n)
        seen.add(n)
        done.append(by[n])

    for t in tasks:
        visit(t.name, set())
    return done


class _Checker:
    def __init__(
        self,
        flow: Flow,
        base_dir: Path,
        connections: dict[str, str] | None,
        load_job: Callable[[Path], Any] | None,
        read_only: set[str] | None = None,
    ):
        self.flow = flow
        self.base = base_dir
        self.conns = connections
        self.read_only = read_only or set()
        self.load_job = load_job
        self.profiles: dict[str, Any] | None = None
        self.out: list[Finding] = []
        self.declared = set(flow.vars)
        self.params = set(flow.params)

    def add(self, level: str, where: str, msg: str) -> None:
        self.out.append(Finding(level=level, where=where, message=msg))

    def expr(self, where: str, text: str | None, names: set[str]) -> None:
        if text is None or not str(text).strip():
            return
        try:
            compile_check(str(text), names)
        except FlowExpressionError as e:
            self.add("error", where, str(e))

    def tmpl(self, where: str, v: Any, names: set[str]) -> None:
        if isinstance(v, str):
            for n in template_names(v):
                if n not in names:
                    self.add("error", where, f"{{{n}}}: no variable '{n}'")
        elif isinstance(v, list):
            for x in v:
                self.tmpl(where, x, names)
        elif isinstance(v, dict):
            for x in v.values():
                self.tmpl(where, x, names)

    def target(self, where: str, var: str | None, local: set[str]) -> None:
        if not var:
            return
        if var in self.params:
            self.add("error", where, f"'{var}' is a param; params can't be changed, use a var")
        elif var in SYSTEM_VARS:
            self.add("error", where, f"'{var}' is a built-in variable")
        elif var not in self.declared and var not in local:
            self.add("error", where, f"no var '{var}'; declare it under vars:")

    def conn(self, where: str, name: str | None, kinds: frozenset[str] | set[str], what: str):
        if not name or self.conns is None:
            return
        if name not in self.conns:
            self.add("error", where, f"no data connection '{name}'")
        elif self.conns[name] not in kinds:
            self.add("error", where, f"data connection '{name}' is {self.conns[name]}, not {what}")

    def tasks(self, tasks: list[Any], prefix: str, names: set[str], local: set[str]) -> None:
        seen: set[str] = set()
        for t in tasks:
            if t.name in seen:
                self.add("error", prefix + t.name, f"two tasks named '{t.name}' in one list")
            seen.add(t.name)
        deps = dependencies(tasks)
        for t in tasks:
            if t.after is None:
                continue
            for c in t.after:
                if c.task == t.name:
                    self.add("error", prefix + t.name, "a task can't run after itself")
                elif c.task not in seen:
                    self.add(
                        "error", prefix + t.name, f"after: no task '{c.task}' in the same list"
                    )
        cycle = find_cycle(deps)
        if cycle:
            self.add("error", prefix + cycle[0], "precedence cycle: " + " -> ".join(cycle))
        for t in tasks:
            self.task(t, prefix + t.name, names, local)

    def task(self, t: TaskBase, where: str, names: set[str], local: set[str]) -> None:
        for c in t.after or []:
            self.expr(where, c.when, names)
        for item in t.todo:
            self.add("warning", where, f"TODO ({item.kind}): {item.reason}")
        if isinstance(t, ParallelTask):
            for k in t.tasks:
                if k.after:
                    self.add(
                        "error", f"{where}/{k.name}", "tasks in a parallel group can't use after:"
                    )
        inner_names, inner_local = names, local
        if isinstance(t, ForeachTask):
            inner_names, inner_local = names | {t.as_}, local | {t.as_}
            ov = t.over
            if ov.files is not None:
                self.tmpl(where, ov.files, names)
                self.conn(where, ov.connection, STORAGE_KINDS, "a file store")
            if ov.query is not None:
                self.tmpl(where, ov.params, names)
                self.conn(where, ov.connection, SQL_KINDS, "a database")
            if ov.items is not None:
                self.tmpl(where, ov.items, names)
            for var in t.columns.values():
                self.target(where, var, local)
        elif isinstance(t, ForTask):
            for k, v in [*t.init.items(), *t.increment.items()]:
                self.target(where, k, local)
                if isinstance(v, str):
                    self.expr(where, v, names)
            self.expr(where, t.condition, names)
        elif isinstance(t, IfTask):
            self.expr(where, t.condition, names)
            kids = [k.name for k in [*t.then, *t.else_]]
            for k in {k for k in kids if kids.count(k) > 1}:
                self.add("error", where, f"'{k}' is used in both then and else")
        elif isinstance(t, JobTask):
            self.tmpl(where, t.vars, names)
            for var in t.set:
                self.target(where, var, local)
            job = self.job_file(where, t.job)
            if job is not None:
                self.environment(where, t, job)
                if self.read_only and not t.dry_run:
                    self.job_writes(where, job)
        elif isinstance(t, FileTask):
            self.tmpl(where, [t.path, t.to], names)
            self.conn(where, t.connection, STORAGE_KINDS, "a file store")
            self.conn(where, t.to_connection, STORAGE_KINDS, "a file store")
            if t.action in ("copy", "move", "rename", "zip", "unzip") and not t.to:
                self.add("error", where, f"{t.action} needs `to`")
            self.target(where, t.result_var, local)
        elif isinstance(t, MailTask):
            self.tmpl(where, [t.to, t.cc, t.bcc, t.subject, t.body, t.attach], names)
            self.conn(where, t.connection, {"smtp"}, "an smtp server")
            self.conn(where, t.attach_connection, STORAGE_KINDS, "a file store")
        elif isinstance(t, ProcessTask):
            self.tmpl(where, [t.command, t.args, t.cwd, t.env], names)
            self.target(where, t.stdout_var, local)
            self.target(where, t.exit_code_var, local)
        elif isinstance(t, SqlTask):
            self.tmpl(where, t.params, names)
            self.conn(where, t.connection, SQL_KINDS, "a database")
            self.target(where, t.result_var, local)
            if t.result != "none" and not t.result_var:
                self.add("warning", where, f"result: {t.result} is kept only with result_var")
        elif isinstance(t, HttpTask):
            self.tmpl(where, [t.url, t.headers, t.body, t.json_body], names)
            self.conn(where, t.connection, {"http", "oauth"}, "a web API")
            self.target(where, t.result_var, local)
            self.target(where, t.status_var, local)
        elif isinstance(t, SetTask):
            self.target(where, t.var, local)
            self.expr(where, t.expression, names)
            self.tmpl(where, t.value, names)
        elif isinstance(t, WaitTask):
            self.tmpl(where, t.until_file, names)
            self.conn(where, t.connection, STORAGE_KINDS, "a file store")
        elif isinstance(t, ScriptTask):
            if t.file and not (self.base / t.file).is_file():
                self.add("error", where, f"script file {t.file} not found")
        elif hasattr(t, "message") and isinstance(t.message, str):
            self.tmpl(where, t.message, names)
        if self.read_only:
            from d365tool import writeguard

            for n in writeguard.write_connections(t):
                if n in self.read_only:
                    self.add("warning", where, writeguard.connection_note(n))
        for branch, kids in t.children():
            del branch
            self.tasks(kids, where + "/", inner_names, inner_local)
        for h in HANDLERS:
            self.tasks(getattr(t, h), f"{where}/{h}/", names, local)

    def job_writes(self, where: str, job: Any) -> None:
        from d365tool import writeguard
        from d365tool.jobs.writesummary import connection_items

        for w, item in connection_items(job):
            for n in writeguard.write_connections(item):
                if n in self.read_only:
                    self.add("warning", where, f"{w}: {writeguard.connection_note(n)}")

    def job_file(self, where: str, ref: str) -> Any:
        path = (self.base / ref).expanduser()
        if not path.is_file():
            self.add("error", where, f"job file {ref} not found")
            return None
        if self.load_job is None:
            return None
        try:
            return self.load_job(path)
        except Exception as e:  # validation or YAML errors, reported as found
            first = str(e).splitlines()[0] if str(e) else type(e).__name__
            self.add("error", where, f"job file {ref}: {first}")
            return None

    def environment(self, where: str, t: JobTask, job: Any) -> None:
        """A task (or the flow) naming another environment than the job's own."""
        from d365tool.jobs import envguard as eg

        own = eg.job_environment(job) if hasattr(job, "profile") else None
        if not own:
            return
        if self.profiles is None:
            self.profiles = eg.known_profiles()
        env = eg.base_env(own, self.profiles)
        task_p = (t.profile or "").strip()
        if task_p:
            tenv = eg.base_env(task_p, self.profiles)
            if task_p.lower() == own.lower():
                self.add("info", where, "names the job's own environment; the line can be removed")
            elif eg.same_environment(tenv, env) or eg.other_system(tenv, env):
                pass
            elif getattr(job, "cross_environment", False):
                self.add(
                    "warning",
                    where,
                    f"runs job {job.job} on {tenv.label}, the job's environment is {env.label} "
                    f"(allowed: {eg.OPT_IN})",
                )
            else:
                self.add(
                    "warning",
                    where,
                    f"runs job {job.job} on {tenv.label}, the job's environment is {env.label}; "
                    f"a real run is refused unless the job says {eg.OPT_IN}",
                )
            return
        flow_p = (self.flow.profile or "").strip()
        if flow_p and flow_p.lower() != own.lower():
            fenv = eg.base_env(flow_p, self.profiles)
            if not eg.same_environment(fenv, env) and not eg.other_system(fenv, env):
                self.add(
                    "warning",
                    where,
                    f"the flow's profile {fenv.label} doesn't apply: job {job.job} runs on its "
                    f"own environment {env.label}",
                )


def connection_kinds() -> dict[str, str] | None:
    try:
        return {n: c.kind.value for n, c in load_data_connections().items()}
    except ConfigError:
        return None


def read_only_connection_names() -> set[str] | None:
    """The data connections that don't allow writes (None: connections.yaml unreadable)."""
    try:
        return {n for n, c in load_data_connections().items() if not c.allow_writes}
    except ConfigError:
        return None


def validate_flow(
    flow: Flow,
    *,
    base_dir: Path,
    connections: dict[str, str] | None = None,
    load_job: Callable[[Path], Any] | None = None,
    read_only: set[str] | None = None,
) -> list[Finding]:
    """Findings for a flow (errors and warnings). `connections`: name -> kind of the data
    connections (None: not checked). `load_job` loads a job file to check it parses.
    `read_only`: data connections that don't allow writes (default: read from
    connections.yaml when `connections` is given); a task writing through one is warned."""
    if read_only is None and connections is not None:
        read_only = read_only_connection_names()
    c = _Checker(flow, base_dir, connections, load_job, read_only)
    names = set(flow.params) | set(flow.vars) | set(SYSTEM_VARS)
    for k, spec in flow.vars.items():
        if spec.type == "any" and spec.default is None:
            c.add("warning", f"vars.{k}", "no type and no default; it starts empty")
    c.tasks(flow.tasks, "", names, set())
    for h in HANDLERS:
        c.tasks(getattr(flow, h), f"{h}/", names, set())
    for item in flow.todo:
        c.add("warning", "flow", f"TODO ({item.kind}): {item.reason}")
    return c.out
