"""Import an SSIS project: one job YAML per data flow, one flow YAML per package (its
control flow) plus a migration report."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

from d365tool.importers.ssis.control import (
    FLOW_SUFFIX,
    ChildPackage,
    ControlFlowConversion,
    convert_control_flow,
    dump_flow,
)
from d365tool.importers.ssis.convert import (
    ComponentResult,
    FlowConversion,
    MappingRow,
    convert_flow,
    local_path,
    slug,
)
from d365tool.importers.ssis.inventory import (
    Executable,
    Package,
    Precedence,
    Project,
    load_project,
)
from d365tool.importers.ssis.profiling import convert_profiling, is_profiling_task
from d365tool.jobs import history
from d365tool.jobs.flow_models import Flow, walk
from d365tool.jobs.io import dump_job
from d365tool.jobs.models import FileAction, Job, Todo
from d365tool.jobs.validate import Finding
from d365tool.oscompat import safe_name

SCRIPT_DIR = "scripts"


def job_file(name: str) -> str:
    """The file name a generated job is written to; valid on every OS."""
    return f"{safe_name(name, default='job', max_len=100)}.yaml"


@dataclass
class FlowResult:
    package: Package
    executable: Executable
    job: Job
    file: Path | None
    components: list[ComponentResult]
    mappings: list[MappingRow]
    connections: list[str]
    features: list[str]
    problems: list[str]
    scripts: dict[str, str] = field(default_factory=dict)

    @property
    def todo_count(self) -> int:
        return len(self.job.todo) + sum(len(s.todo) for s in self.job.steps)


@dataclass
class PackageTask:
    """A control-flow task that is not a data flow."""

    package: Package
    executable: Executable
    handled_as: str  # e.g. "post action of job x" or "not converted"


@dataclass
class ControlFlowResult:
    """A package's control flow as a flow file (`flow:`)."""

    package: Package
    conversion: ControlFlowConversion
    file: Path | None = None
    findings: list[Finding] = field(default_factory=list)

    @property
    def flow(self) -> Flow:
        return self.conversion.flow

    @property
    def todo_count(self) -> int:
        return (
            len(self.flow.todo)
            + sum(len(t.todo) for _, t in walk(self.flow.tasks))
            + sum(
                len(t.todo)
                for h in ("on_error", "on_success", "on_finish")
                for _, t in walk(getattr(self.flow, h))
            )
        )

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "error"]


@dataclass
class ImportResult:
    project: Project
    out_dir: Path
    flows: list[FlowResult] = field(default_factory=list)
    tasks: list[PackageTask] = field(default_factory=list)
    report: Path | None = None
    workbook: Path | None = None
    # Flow files written for the packages' control flows (one per package).
    control_flows: list[Path] = field(default_factory=list)
    control: list[ControlFlowResult] = field(default_factory=list)
    files_folder: str = "."  # relative to out_dir
    written: list[Path] = field(default_factory=list)  # every file the import wrote


def _all_precedence(e: Executable) -> list[Precedence]:
    out = list(e.precedence)
    for c in e.children:
        out += _all_precedence(c)
    return out


def _file_action(pkg: Package, ex: Executable) -> FileAction | None:
    fs = ex.file_system or {}
    op = (fs.get("TaskOperationType") or "").lower()
    action = {"renamefile": "rename", "copyfile": "copy", "deletefile": "delete"}.get(op)
    if action is None:
        return None

    def path(ref: str | None) -> str | None:
        if not ref:
            return None
        cm = pkg.connection(ref)
        return local_path(cm.path if cm else ref)

    src = path(fs.get("TaskSourcePath"))
    if not src:
        return None
    return FileAction(
        action=action,  # type: ignore[arg-type]
        from_=src,
        to=path(fs.get("TaskDestinationPath")),
        overwrite=(fs.get("TaskOverwriteDestFile") or "").lower() == "true",
        description=ex.name,
    )


def _jobs_in(e: Executable, flows: dict[str, FlowResult]) -> set[str]:
    out = {flows[e.ref_id].job.job} if e.ref_id in flows else set()
    for c in e.children:
        out |= _jobs_in(c, flows)
    return out


def _condition(pc: Precedence) -> str | None:
    parts = []
    if pc.value != "success":
        parts.append(f"on {pc.value}")
    if pc.expression:
        parts.append(f"when {pc.expression}")
    if not pc.logical_and:
        parts.append("(OR with the other constraints)")
    return " ".join(parts) or None


def _plan_package(
    pkg: Package, flows: dict[str, FlowResult]
) -> tuple[list[PackageTask], dict[str, set[str]]]:
    """Attach tasks to jobs (post actions, TODOs) and work out each job's `after` list."""
    preds: dict[str, list[Precedence]] = {}
    succs: dict[str, list[str]] = {}
    for pc in _all_precedence(pkg.root) if pkg.root else []:
        preds.setdefault(pc.to_ref, []).append(pc)
        succs.setdefault(pc.from_ref, []).append(pc.to_ref)
    by_ref = {e.ref_id: e for e in pkg.executables()}
    parents = pkg.parents()
    by_job = {f.job.job: f for f in flows.values()}
    owner: dict[str, set[str]] = {ref: {f.job.job} for ref, f in flows.items()}
    for e in pkg.executables():
        if e.is_container:
            owner[e.ref_id] = _jobs_in(e, flows)
    tasks: list[PackageTask] = []

    def todo_for(jobs: set[str], item: Todo) -> None:
        for j in sorted(jobs):
            by_job[j].job.todo.append(item.model_copy())

    for e in pkg.executables():
        if e.data_flow is not None or e.is_container or e.ref_id in flows:
            if e.ref_id in flows and e.data_flow is None:
                tasks.append(PackageTask(pkg, e, f"job {flows[e.ref_id].job.job}"))
            if e.is_container:
                tasks.append(PackageTask(pkg, e, f"container ({e.short_type})"))
            continue
        p = [pc.from_ref for pc in preds.get(e.ref_id, [])]
        action = _file_action(pkg, e) if e.file_system is not None else None
        if action and len(p) == 1 and p[0] in flows:
            flow = flows[p[0]]
            flow.job.post.append(action)
            owner[e.ref_id] = {flow.job.job}
            tasks.append(PackageTask(pkg, e, f"post action of job {flow.job.job}"))
        elif e.short_type == "executesqltask":
            cm = pkg.connection(e.task_data.get("Connection", ""))
            after = set().union(*(owner.get(s, set()) for s in succs.get(e.ref_id, [])))
            before = set().union(*(owner.get(x, set()) for x in p))
            jobs, when = (after, "before") if after else (before, "after")
            todo_for(
                jobs,
                Todo(
                    component=e.name,
                    kind="execute_sql",
                    reason=f"Execute SQL Task on {cm.name if cm else 'an unknown connection'} "
                    f"runs {when} this job; run it separately or move the logic into a step",
                    original=e.task_data.get("SqlStatementSource") or None,
                ),
            )
            where = ", ".join(sorted(jobs)) or "no job"
            tasks.append(PackageTask(pkg, e, f"TODO in {where}"))
        elif e.short_type == "executepackagetask":
            name = e.task_data.get("PackageName") or e.task_data.get("Connection") or "?"
            tasks.append(PackageTask(pkg, e, f"runs package {name} (job order)"))
        else:
            tasks.append(PackageTask(pkg, e, "not converted"))

    for ref, flow in flows.items():
        anc = ref
        while anc in parents and parents[anc].ref_id in by_ref:
            parent = parents[anc]
            if parent.short_type in ("forloop", "foreachloop"):
                settings = {**parent.attributes, **parent.task_data}
                keep = {
                    k: v
                    for k, v in settings.items()
                    if k.endswith("Expression") or k in parent.task_data
                }
                flow.job.todo.append(
                    Todo(
                        component=parent.name,
                        kind=parent.short_type,
                        reason=f"runs inside the {parent.short_type} '{parent.name}' (once per "
                        "iteration); run the job per item or extend it",
                        original="; ".join(f"{k}={v}" for k, v in keep.items()) or None,
                    )
                )
            anc = parent.ref_id

    for pc in _all_precedence(pkg.root) if pkg.root else []:
        cond = _condition(pc)
        if cond:
            src = by_ref.get(pc.from_ref)
            todo_for(
                owner.get(pc.to_ref, set()),
                Todo(
                    component=src.name if src else pc.from_ref,
                    kind="precedence",
                    reason=f"runs after {src.name if src else pc.from_ref} only {cond}",
                    original=pc.expression,
                ),
            )

    after: dict[str, set[str]] = {}

    def owners_before(ref: str, seen: set[str]) -> set[str]:
        out: set[str] = set()
        for pc in preds.get(ref, []):
            prev = pc.from_ref
            if prev in seen:
                continue
            if prev in owner and owner[prev]:
                out |= owner[prev]
            elif prev in by_ref:
                out |= owners_before(prev, seen | {prev})
        return out

    for ref, flow in flows.items():
        deps = owners_before(ref, {ref})
        anc = ref
        while anc in parents and parents[anc].ref_id in by_ref:
            anc = parents[anc].ref_id
            deps |= owners_before(anc, {anc})
        for task_ref, jobs in owner.items():
            if jobs == {flow.job.job} and task_ref != ref:
                deps |= owners_before(task_ref, {task_ref})
        deps.discard(flow.job.job)
        after[flow.job.job] = deps
    return tasks, after


def _orchestrate(plans: list[tuple[Package, Path, dict[str, FlowResult]]]) -> None:
    """Execute Package Tasks with precedence constraints order the called packages' jobs."""
    jobs_by_pkg: dict[str, list[Job]] = {}
    for pkg, _, flows in plans:
        jobs = [f.job for f in flows.values()]
        jobs_by_pkg[pkg.path.name.lower()] = jobs
        jobs_by_pkg[f"{pkg.name}.dtsx".lower()] = jobs
    for pkg, _, _ in plans:
        _order_called_packages(pkg, jobs_by_pkg)


def _order_called_packages(pkg: Package, jobs_by_pkg: dict[str, list[Job]]) -> None:
    execs = {e.ref_id: e for e in pkg.executables() if e.task_data.get("PackageName")}
    if not execs:
        return
    preds: dict[str, list[str]] = {}
    for pc in _all_precedence(pkg.root) if pkg.root else []:
        preds.setdefault(pc.to_ref, []).append(pc.from_ref)
    by_ref = {e.ref_id: e for e in pkg.executables()}

    def called(ref: str) -> list[Job]:
        e = by_ref.get(ref)
        if e is None:
            return []
        if ref in execs:
            name = PureWindowsPath(e.task_data["PackageName"]).name.lower()
            return jobs_by_pkg.get(name, [])
        out: list[Job] = []
        for c in e.children:
            out += called(c.ref_id)
        return out

    def before(ref: str, seen: set[str]) -> list[Job]:
        out: list[Job] = []
        for prev in preds.get(ref, []):
            if prev in seen:
                continue
            got = called(prev)
            out += got if got else before(prev, seen | {prev})
        return out

    for ref in execs:
        earlier = {j.job for j in before(ref, {ref})}
        for job in called(ref):
            job.after = sorted((set(job.after) | earlier) - {job.job})


def _annotation_todos(texts: list[str]) -> list[Todo]:
    out = []
    for text in texts:
        lines = text.replace("\r\n", "\n").split("\n")
        m = re.match(r"^TODO \(([^)]*)\) (.*?): (.*)$", lines[0])
        if not m:
            if lines[0].upper().startswith("TODO"):
                out.append(Todo(component="annotation", kind="annotation", reason=text.strip()))
            continue
        kind, component, reason = m.groups()
        original: list[str] | None = None
        file = None
        extra: list[str] = []
        for line in lines[1:]:
            if line.startswith("Original: ") and original is None:
                original = [line[len("Original: ") :]]
            elif line.startswith("File: "):
                file = line[len("File: ") :]
            elif original is not None:
                original.append(line)
            else:
                extra.append(line)
        if extra:
            reason = "\n".join([reason, *extra])
        out.append(
            Todo(
                component=component,
                kind=kind,
                reason=reason,
                original="\n".join(original) if original is not None else None,
                file=file,
            )
        )
    return out


def _header(flow: FlowResult, crm_urls: dict[str, str | None]) -> str:
    lines = [
        "Imported from SSIS by `d365 import ssis`. Review before running.",
        f"Package: {flow.package.path.name}; data flow: {flow.executable.name}"
        + (" (disabled in the package)" if flow.executable.disabled else ""),
    ]
    for name in flow.connections:
        url = crm_urls.get(name)
        where = f"URL {url}" if url else "the package does not store its URL"
        lines.append(f"Connection '{name}': {where}. Set `profile:` to a d365 profile.")
    if flow.todo_count:
        lines.append(f"TODO: {flow.todo_count} item(s) need manual work (search for 'todo').")
    if flow.problems:
        lines.append("Table references to fix: " + "; ".join(flow.problems))
    return "\n".join(lines)


def _rel(target: Path, start: Path) -> str:
    return os.path.relpath(target, start).replace(os.sep, "/")


def _flow_header(c: ControlFlowResult, n_errors: int) -> str:
    lines = [
        "Imported from SSIS by `d365 import ssis`. Review before running.",
        f"Package: {c.package.path.name} (control flow)",
    ]
    for name, ssis in sorted(c.conversion.connections.items()):
        lines.append(f"Data connection '{name}': from connection manager {ssis}; create it.")
    if c.todo_count:
        lines.append(f"TODO: {c.todo_count} item(s) need manual work (search for 'todo').")
    if n_errors:
        lines.append(f"{n_errors} validation error(s): run `d365 flow validate` on this file.")
    return "\n".join(lines)


def _control_flows(
    result: ImportResult,
    plans: list[tuple[Package, Path, dict[str, FlowResult]]],
    report_only: bool,
    files_abs: Path | None,
) -> None:
    from d365tool.importers.ssis.convert import files_folder as in_files
    from d365tool.jobs.flow_validate import validate_flow
    from d365tool.jobs.io import load_job

    files = {
        pkg.path.name.lower(): pkg_dir / f"{slug(pkg.path.stem, '-')}{FLOW_SUFFIX}"
        for pkg, pkg_dir, _ in plans
    }
    for pkg, pkg_dir, flows in plans:
        children: dict[str, ChildPackage] = {}
        for child, child_dir, child_flows in plans:
            if child is pkg:
                continue
            job = None
            if len(child.executables()) == 1 and len(child_flows) == 1:
                only = next(iter(child_flows.values()))
                job = _rel(child_dir / job_file(only.job.job), pkg_dir)
            entry = ChildPackage(_rel(files[child.path.name.lower()], pkg_dir), job)
            children[child.path.name.lower()] = entry
            children.setdefault(f"{child.name}.dtsx".lower(), entry)
        job_files = {ref: job_file(f.job.job) for ref, f in flows.items()}
        with in_files(_files_rel(files_abs, pkg_dir)):
            conv = convert_control_flow(
                pkg, result.project, job_files, children, slug(pkg.path.stem, "-")
            )
        c = ControlFlowResult(pkg, conv)
        if not report_only:
            c.file = files[pkg.path.name.lower()]
            c.file.parent.mkdir(parents=True, exist_ok=True)
            c.findings = validate_flow(c.flow, base_dir=pkg_dir, load_job=load_job)
            text = dump_flow(c.flow, _flow_header(c, len(c.errors)))
            c.file.parent.mkdir(parents=True, exist_ok=True)
            with history.tracking(c.file, "import"):
                c.file.write_text(text, encoding="utf-8")
            result.control_flows.append(c.file)
            result.written.append(c.file)
        result.control.append(c)


def import_ssis(
    path: Path,
    out_dir: Path,
    report_only: bool = False,
    files_folder: str | None = None,
) -> ImportResult:
    """Parse `path` and write jobs and control flows (unless `report_only`), report.md and
    inventory.xlsx.

    Hard-coded package paths (flat files, script folders) are re-rooted in the project's
    files folder: `files_folder`, else the one in the folder's `d365-project.yaml`, else
    `files`; '.' keeps them next to the job files."""
    from d365tool import projects

    files_rel = projects.check_files_folder(
        files_folder
        if files_folder is not None
        else _existing_files_folder(out_dir) or projects.DEFAULT_FILES_FOLDER
    )
    files_abs = out_dir.joinpath(*Path(files_rel).parts) if files_rel != "." else None
    result = ImportResult(project=load_project(path), out_dir=out_dir, files_folder=files_rel)
    _convert(result, files_abs, report_only)
    if not report_only:
        out_dir.mkdir(parents=True, exist_ok=True)
        if files_abs is not None:
            files_abs.mkdir(parents=True, exist_ok=True)
        _write_settings(out_dir, path, result.project.name, files_rel, result)
    return result


def _existing_files_folder(out_dir: Path) -> str | None:
    from d365tool import projects

    try:
        if projects.settings_file(out_dir).is_file():
            return projects.load_settings(out_dir).files_folder
    except projects.ProjectError:
        return None
    return None


def _write_settings(
    out_dir: Path, source: Path, name: str, files_rel: str, result: ImportResult
) -> None:
    from datetime import UTC, datetime

    from d365tool import projects

    try:
        s = projects.load_settings(out_dir)
    except projects.ProjectError:
        s = projects.ProjectSettings()
    s.name = s.name or name
    s.files_folder = files_rel
    s.source = str(source.resolve())
    s.imported_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    result.written.append(projects.save_settings(out_dir, s))


def _files_rel(files_abs: Path | None, pkg_dir: Path) -> str:
    """The files folder relative to a package's job files; '.' (files next to each job)
    when the project has no separate files folder."""
    if files_abs is None:
        return "."
    rel = _rel(files_abs, pkg_dir)
    return "." if rel in (".", "") else rel


def _convert(result: ImportResult, files_abs: Path | None, report_only: bool) -> None:
    from d365tool.importers.ssis.convert import files_folder as in_files
    from d365tool.importers.ssis.report import write_report, write_workbook

    project = result.project
    out_dir = result.out_dir
    multi = len(project.packages) > 1
    plans: list[tuple[Package, Path, dict[str, FlowResult]]] = []
    for pkg in project.packages:
        pkg_dir = out_dir / slug(pkg.path.stem, "-") if multi else out_dir
        with in_files(_files_rel(files_abs, pkg_dir)):
            plans.append(_convert_package(result, pkg, pkg_dir))
    _orchestrate(plans)
    for pkg, pkg_dir, flows in plans:
        crm_urls = {cm.name: cm.url for cm in pkg.connection_managers + project.connection_managers}
        for flow in flows.values():
            flow.problems = flow.job.problems()
            if not report_only:
                pkg_dir.mkdir(parents=True, exist_ok=True)
                flow.file = pkg_dir / job_file(flow.job.job)
                with history.tracking(flow.file, "import"):
                    text = dump_job(flow.job, _header(flow, crm_urls))
                    flow.file.write_text(text, encoding="utf-8")
                result.written.append(flow.file)
                for rel, code in flow.scripts.items():
                    target = pkg_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with history.tracking(target, "import"):
                        target.write_text(code, encoding="utf-8")
                    result.written.append(target)
            result.flows.append(flow)
    _control_flows(result, plans, report_only, files_abs)
    out_dir.mkdir(parents=True, exist_ok=True)
    result.report = write_report(result, out_dir / "report.md")
    result.workbook = write_workbook(result, out_dir / "inventory.xlsx")
    result.written += [result.report, result.workbook]


def _convert_package(
    result: ImportResult, pkg: Package, pkg_dir: Path
) -> tuple[Package, Path, dict[str, FlowResult]]:
    project = result.project
    flows: dict[str, FlowResult] = {}
    used: set[str] = set()
    for ex in pkg.data_flows():
        name, i = slug(ex.name, "-"), 2
        while name in used:
            name, i = f"{slug(ex.name, '-')}-{i}", i + 1
        used.add(name)
        conv: FlowConversion = convert_flow(pkg, ex, name, SCRIPT_DIR)
        conv.job.origin.project = project.name if conv.job.origin else None
        conv.job.todo += _annotation_todos(pkg.annotations.get(ex.ref_id, []))
        flows[ex.ref_id] = FlowResult(
            package=pkg,
            executable=ex,
            job=conv.job,
            file=None,
            components=conv.components,
            mappings=conv.mappings,
            connections=conv.connections,
            features=conv.features,
            problems=[],
            scripts=conv.scripts,
        )
    for ex in pkg.executables():
        if not is_profiling_task(ex):
            continue
        name, i = slug(ex.name, "-"), 2
        while name in used:
            name, i = f"{slug(ex.name, '-')}-{i}", i + 1
        used.add(name)
        pjob, pconns = convert_profiling(pkg, ex, name)
        flows[ex.ref_id] = FlowResult(
            package=pkg,
            executable=ex,
            job=pjob,
            file=None,
            components=[],
            mappings=[],
            connections=pconns,
            features=["data_profiling"],
            problems=[],
        )
    tasks, after = _plan_package(pkg, flows)
    result.tasks += tasks
    for flow in flows.values():
        flow.job.after = sorted(after.get(flow.job.job, set()))
    return pkg, pkg_dir, flows
