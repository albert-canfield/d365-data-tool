"""Export YAML jobs as an SSIS project (Visual Studio 2022 + KingswaySoft)."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from d365tool.exporters.ssis import project as P
from d365tool.exporters.ssis.dtsx import (
    ConnectionManager,
    Constraint,
    Ids,
    Package,
    Task,
    object_name,
)
from d365tool.exporters.ssis.flow import FlowBuilder, Item, windows_path
from d365tool.jobs.flow_models import Flow, JobTask
from d365tool.jobs.models import Job

MAIN_PACKAGE = "Main"


@dataclass
class ExportOptions:
    project_name: str = "D365 Jobs"
    url: str | None = None
    client_id: str | None = None
    tenant: str | None = None
    single_package: bool = False
    file_root: str = "C:\\Data"
    connection_name: str = "Dataverse"
    metadata: Any = None
    creator: str = "d365tool"
    created: datetime | None = None
    # Job name -> folder of its job file (to read C# / VB.NET script files).
    job_dirs: dict[str, Path] = field(default_factory=dict)


@dataclass
class ExportResult:
    out_dir: Path
    project_dir: Path
    solution: Path
    dtproj: Path
    packages: list[Path] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    report: Path | None = None
    # Flow name -> the package holding its control flow.
    flow_packages: dict[str, Package] = field(default_factory=dict)

    def counts(self) -> dict[str, int]:
        out = {"exact": 0, "approximate": 0, "placeholder": 0}
        for i in self.items:
            out[i.status] = out.get(i.status, 0) + 1
        return out


def file_name(text: str) -> str:
    s = re.sub(r'[\\/:*?"<>|]+', " ", text).strip()
    return re.sub(r"\s+", " ", s) or "Project"


def _merge_vars(jobs: list[Job], warnings: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for j in jobs:
        for k, v in j.vars.items():
            if k in out and out[k] != v:
                warnings.append(
                    f"variable {k}: jobs disagree ({out[k]!r} vs {v!r} in {j.job}); "
                    "the project parameter keeps the first value"
                )
                continue
            out.setdefault(k, v)
    return out


def _post_tasks(pkg: Package, job: Job, flow_task: Task, root: str) -> list[Item]:
    items = []
    for i, fa in enumerate(job.post):
        src = pkg.file_connection(windows_path(fa.from_, root), 0)
        data = {
            "TaskOperationType": {
                "rename": "RenameFile",
                "copy": "CopyFile",
                "delete": "DeleteFile",
            }[fa.action],
            "TaskOverwriteDestFile": "True" if fa.overwrite else "False",
            "TaskSourcePath": src.dtsid,
        }
        if fa.to:
            data["TaskDestinationPath"] = pkg.file_connection(windows_path(fa.to, root), 1).dtsid
        t = pkg.task(
            fa.description or f"{fa.action.title()} file {i + 1}",
            "filesystem",
            data,
            "File System Task",
        )
        t.disabled = flow_task.disabled
        pkg.constraints.append(Constraint(flow_task, t))
        items.append(Item(job.job, f"post[{i}] {fa.action}", "File System Task", "exact"))
    return items


def _job_resolver(
    flow_tasks: dict[str, tuple[Package, Task]],
) -> Callable[[JobTask, Path | None], str | None]:
    """The package file that runs a flow's job task (None: the job is not exported)."""
    from d365tool.jobs.io import load_job

    def resolve(t: JobTask, base: Path | None) -> str | None:
        name = None
        path = (base / t.job) if base is not None else None
        if path is not None and path.is_file():
            try:
                name = load_job(path).job
            except Exception:  # noqa: BLE001 - an unreadable job counts as not exported
                name = None
        if name is None:
            name = PurePosixPath(t.job.replace("\\", "/")).stem
        hit = flow_tasks.get(name)
        return f"{hit[0].name}.dtsx" if hit else None

    return resolve


def _flow_packages(
    flows: list[tuple[Flow, Path | None]],
    ids: Ids,
    o: ExportOptions,
    flow_tasks: dict[str, tuple[Package, Task]],
    taken: set[str],
    result: ExportResult,
    params: dict[str, Any],
) -> list[Package]:
    from d365tool.exporters.ssis.control import export_flow

    out: list[Package] = []
    resolve = _job_resolver(flow_tasks)
    if o.single_package and flow_tasks:
        result.warnings.append(
            "single package: a flow's job tasks run the whole package (every data flow); "
            "export without --single-package to run one job per task"
        )
    for flow, path in flows:
        name, i = flow.flow, 2
        while name.lower() in taken:
            name, i = f"{flow.flow} flow{'' if i == 2 else f' {i - 1}'}", i + 1
        taken.add(name.lower())
        fx = export_flow(
            flow, path.parent if path is not None else None, ids, resolve, o.file_root, name
        )
        out.append(fx.package)
        result.flow_packages[flow.flow] = fx.package
        result.items += fx.items
        result.warnings += fx.warnings
        for k, v in fx.params.items():
            if k in params and params[k] != v:
                result.warnings.append(
                    f"parameter {k}: flow {flow.flow} has {v!r}, the project keeps {params[k]!r}"
                )
            params.setdefault(k, v)
    return out


def export_ssis(
    jobs: list[Job],
    out_dir: Path,
    options: ExportOptions | None = None,
    flows: list[tuple[Flow, Path | None]] | None = None,
) -> ExportResult:
    """Write `<out>/<Project>.slnx` and `<out>/<Project>/` (dtproj, packages, params).

    `flows`: control flows to export as packages of their own, with the flow file each was
    read from (its job tasks run the exported jobs' packages)."""
    from d365tool.exporters.ssis.report import write_report
    from d365tool.exporters.ssis.validate import validate_dtproj

    o = options or ExportOptions()
    name = file_name(o.project_name)
    ids = Ids(name)
    out_dir = Path(out_dir)
    pdir = out_dir / name
    pdir.mkdir(parents=True, exist_ok=True)
    created = o.created or datetime.now(UTC)
    stamp = created.strftime("%m/%d/%Y %I:%M:%S %p").lstrip("0").replace("/0", "/")
    result = ExportResult(out_dir, pdir, out_dir / f"{name}.slnx", pdir / f"{name}.dtproj")

    cm_name = object_name(o.connection_name, "Dataverse")
    crm = ConnectionManager(
        cm_name,
        "DynamicsCRM",
        ids.guid(f"cm:{cm_name}"),
        P.crm_connection_string(o.url, o.client_id, o.tenant),
        crm=True,
        project=True,
    )
    cm_ref = (crm.ref_id, crm.component_id)
    params = _merge_vars(jobs, result.warnings)

    packages: list[tuple[Package, bool]] = []
    flow_tasks: dict[str, tuple[Package, Task]] = {}
    if o.single_package:
        single = Package(name, ids)
        packages.append((single, True))
    for job in jobs:
        if o.single_package:
            pkg = single
        else:
            pkg = Package(job.job, ids)
            packages.append((pkg, True))
        flow = pkg.data_flow(job.job, job.description or "")
        task = pkg.task_of(flow)
        task.disabled = not job.enabled
        builder = FlowBuilder(job, pkg, flow, cm_ref, o.file_root, o.metadata)
        builder.job_dir = o.job_dirs.get(job.job)
        builder.build()
        task.flow = builder.flow
        result.items += builder.items
        result.items += _post_tasks(pkg, job, task, o.file_root)
        flow_tasks[job.job] = (pkg, task)

    known = {j.job for j in jobs}
    deps = [(a, j.job) for j in jobs for a in j.after if a in known]
    for j in jobs:
        for a in j.after:
            if a not in known:
                result.warnings.append(f"{j.job}: after '{a}' is not part of this export")
    if deps and o.single_package:
        for a, b in deps:
            single.constraints.append(Constraint(flow_tasks[a][1], flow_tasks[b][1]))
    elif deps:
        main = Package(MAIN_PACKAGE if MAIN_PACKAGE not in known else f"{MAIN_PACKAGE} jobs", ids)
        tasks: dict[str, Task] = {}
        for j in jobs:
            pkg = flow_tasks[j.job][0]
            t = main.task(
                j.job,
                "execpackage",
                {"UseProjectReference": "True", "PackageName": f"{pkg.name}.dtsx"},
                "Execute Package Task",
            )
            t.disabled = not j.enabled
            tasks[j.job] = t
        for a, b in deps:
            main.constraints.append(Constraint(tasks[a], tasks[b]))
        packages.append((main, True))
        result.items.append(
            Item("*", "after (job order)", f"{main.name}.dtsx: Execute Package Tasks", "exact")
        )
    for a, b in deps:
        if o.single_package:
            result.items.append(Item(b, f"after {a}", "precedence constraint", "exact"))
    if flows:
        taken = {p.name.lower() for p, _ in packages}
        for fp in _flow_packages(flows, ids, o, flow_tasks, taken, result, params):
            packages.append((fp, True))

    def write(path: Path, text: str, bom: bool = False) -> Path:
        # newline="": project files already carry \r\n; don't translate them again.
        path.write_text(("\ufeff" if bom else "") + text, encoding="utf-8", newline="")
        result.files.append(path)
        return path

    who = o.creator
    for pkg, _ in packages:
        p = write(pdir / f"{pkg.name}.dtsx", pkg.to_xml(stamp, who))
        result.packages.append(p)
    write(pdir / f"{cm_name}.conmgr", P.conmgr(cm_name, crm.dtsid, crm.connection_string))
    write(pdir / "Project.params", P.params(params, ids), bom=True)
    write(pdir / f"{name}.database", P.database(name, ids), bom=True)
    write(
        result.dtproj,
        P.dtproj(name, packages, [f"{cm_name}.conmgr"], ids, created.isoformat(), who),
        bom=True,
    )
    write(result.solution, P.slnx(name))

    result.problems += validate_dtproj(result.dtproj)
    result.report = write_report(result, out_dir / "export-report.md", o)
    return result
