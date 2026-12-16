"""Migration report (Markdown) and inventory workbook (xlsx) for an SSIS import."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from d365tool.importers.ssis import kinds
from d365tool.importers.ssis.gaps import gap_for
from d365tool.importers.ssis.inventory import Executable, Precedence
from d365tool.jobs.models import DataverseDestination

if TYPE_CHECKING:
    from d365tool.importers.ssis.importer import ControlFlowResult, FlowResult, ImportResult

STATUS_ORDER = ("converted", "partial", "todo", "skipped")


def _cell(v: object) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")


def _table(headers: list[str], rows: list[list[object]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(_cell(c) for c in r) + " |" for r in rows]
    return out


def flow_features(r: ImportResult) -> dict[str, list[str]]:
    """Feature -> names of the data flows (or 'package') that use it."""
    used: dict[str, list[str]] = {"job_runner": [f.executable.name for f in r.flows]}
    for f in r.flows:
        feats = set(f.features)
        if f.connections:
            feats.add("connection_crm")
        if f.job.vars:
            feats.add("variables")
        if any(
            isinstance(d, DataverseDestination) and d.options.bypass for d in f.job.destinations
        ):
            feats.add("bypass")
        if f.job.post:
            feats.add("file_system_task")
        if f.job.after:
            feats.add("precedence")
        for feat in feats:
            used.setdefault(feat, []).append(f.executable.name)
    if any(t.executable.file_system is not None for t in r.tasks):
        used.setdefault("file_system_task", [])
    return used


def summary_counts(r: ImportResult) -> Counter[str]:
    c: Counter[str] = Counter()
    for f in r.flows:
        for comp in f.components:
            c[comp.status] += 1
    return c


def _flow_section(f: FlowResult) -> list[str]:
    job = f.job
    out = [f"### {f.executable.name}", ""]
    out.append(
        f"- Job: `{f.file.name if f.file else job.job + '.yaml'}`"
        f" ({'enabled' if job.enabled else 'disabled in the package'})"
    )
    if job.after:
        out.append(f"- Runs after: {', '.join(job.after)}")
    if job.post:
        out.append("- Then: " + "; ".join(f"{a.action} {a.from_} -> {a.to}" for a in job.post))
    out.append(
        f"- Sources: {len(job.sources)}, steps: {len(job.steps)}, "
        f"destinations: {len(job.destinations)}, todo: {f.todo_count}"
    )
    if f.problems:
        out.append("- Problems: " + "; ".join(f.problems))
    out.append("")
    rows = [[c.name, kinds.LABELS.get(c.kind, c.kind), c.status, c.detail] for c in f.components]
    out += _table(["Component", "Type", "Status", "Detail"], rows)
    todos = [f"{t.component}: {t.reason}" for t in job.todo]
    todos += [f"step {s.name}: {x}" for s in job.steps for x in s.todo]
    if todos:
        out += ["", "TODO:", ""] + [f"- {t}" for t in todos]
    out.append("")
    return out


def _control_section(c: ControlFlowResult) -> list[str]:
    from d365tool.jobs.flow_models import HANDLERS, walk

    out = [f"### {c.package.path.name}", ""]
    out.append(
        f"- Flow: `{c.file.name if c.file else c.flow.flow + '.flow.yaml'}` "
        f"(`d365 flow validate` / `d365 flow run`), todo: {c.todo_count}"
    )
    if c.errors:
        out.append("- Validation errors: " + "; ".join(f"{e.where}: {e.message}" for e in c.errors))
    for name, ssis in sorted(c.conversion.connections.items()):
        out.append(f"- Data connection `{name}` <- connection manager {ssis}")
    out += [f"- {n}" for n in c.conversion.notes]
    out.append("")
    rows = [[r.path, r.ssis_type, r.converted_as] for r in c.conversion.rows]
    if rows:
        out += _table(["Task", "SSIS", "Flow task"], rows)
    todos = [f"flow: {t.component}: {t.reason}" for t in c.flow.todo]
    lists = [("", c.flow.tasks)] + [(f"{h}/", getattr(c.flow, h)) for h in HANDLERS]
    for prefix, tasks in lists:
        for path, t in walk(tasks, prefix):
            todos += [f"{path}: {x.reason}" for x in t.todo]
    if todos:
        out += ["", "TODO:", ""] + [f"- {t}" for t in todos]
    out.append("")
    return out


def _precedence(ex: Executable | None) -> list[Precedence]:
    if ex is None:
        return []
    out = list(ex.precedence)
    for ch in ex.children:
        out += _precedence(ch)
    return out


def write_report(r: ImportResult, path: Path) -> Path:
    counts = summary_counts(r)
    p = r.project
    lines = [f"# SSIS migration report: {p.name}", ""]
    lines += [
        f"Source: `{p.path.name}`" + (f" (SSIS {p.product_version})" if p.product_version else ""),
        "",
    ]
    rows = []
    for pkg in p.packages:
        dfs = pkg.data_flows()
        rows.append(
            [
                pkg.path.name,
                len(dfs),
                sum(1 for d in dfs if not d.disabled),
                len(pkg.executables()) - len(dfs),
                len(pkg.connection_managers),
                len(pkg.variables),
            ]
        )
    lines += _table(
        ["Package", "Data flows", "Enabled", "Other tasks", "Connections", "Variables"], rows
    )
    lines += ["", "Components: " + ", ".join(f"{counts[s]} {s}" for s in STATUS_ORDER), ""]
    lines += [
        "Statuses: converted = runs as-is once the job runner exists; partial = converted "
        "with notes or TODOs; todo = needs manual work; skipped = not connected.",
        "",
    ]

    for pkg in p.packages:
        lines += [f"## Control flow: {pkg.path.name}", ""]
        names = {e.ref_id: e.name for e in pkg.executables()}
        task_by_ref = {t.executable.ref_id: t for t in r.tasks if t.package is pkg}
        rows = []
        for e in pkg.executables():
            kind = "Data flow" if e.data_flow is not None else e.type.rsplit(".", 1)[-1]
            handled = next((f"job {f.job.job}" for f in r.flows if f.executable is e), "") or (
                task_by_ref[e.ref_id].handled_as if e.ref_id in task_by_ref else ""
            )
            rows.append([e.name, kind, "no" if e.disabled else "yes", handled])
        lines += _table(["Executable", "Type", "Enabled", "Converted as"], rows)
        prec = [
            [names.get(pc.from_ref, pc.from_ref), names.get(pc.to_ref, pc.to_ref), pc.value]
            for pc in _precedence(pkg.root)
        ]
        if prec:
            lines += ["", "Precedence constraints:", ""]
            lines += _table(["From", "To", "On"], prec)
        cms = [
            [
                cm.name,
                cm.creation_name,
                cm.path or ("URL stored" if cm.url else "connection string not saved"),
            ]
            for cm in pkg.connection_managers
        ]
        if cms:
            lines += ["", "Connection managers:", ""]
            lines += _table(["Name", "Type", "Target"], cms)
        if pkg.variables:
            lines += [
                "",
                "Variables: " + ", ".join(f"{v.namespace}::{v.name}" for v in pkg.variables),
            ]
        lines.append("")

    lines += ["## Data flows", ""]
    for f in r.flows:
        lines += _flow_section(f)

    if r.control:
        lines += [
            "## Control flows",
            "",
            "Each package's control flow is a flow file that runs the jobs above in order, "
            "with its loops, branches, tasks and error handlers. Precedence constraints "
            "become `after:`, Data Flow tasks `job` tasks, OnError handlers `on_error` and "
            "OnPostExecute handlers `on_finish`.",
            "",
        ]
        for c in r.control:
            lines += _control_section(c)

    lines += ["## Gaps", ""]
    used = flow_features(r)
    order = {"missing": 0, "planned": 1, "partial": 2, "exists": 3}
    rows = []
    for feat, flows in sorted(
        used.items(), key=lambda kv: (order.get(gap_for(kv[0]).status, 0), kv[0])
    ):
        g = gap_for(feat)
        rows.append([g.feature, len(flows), g.equivalent, g.status, g.phase, g.to_build])
    lines += _table(["Feature", "Flows", "Our equivalent", "Status", "Phase", "To build"], rows)
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _sheet(wb: Workbook, title: str, headers: list[str], rows: list[list[object]]) -> None:
    ws = wb.create_sheet(title)
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True)
    for row in rows:
        ws.append([v if isinstance(v, int | float) or v is None else str(v) for v in row])
    ws.freeze_panes = "A2"
    for i, h in enumerate(headers, start=1):
        width = max([len(str(h))] + [len(str(r[i - 1])) for r in rows if i - 1 < len(r)])
        ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 80)


def write_workbook(r: ImportResult, path: Path) -> Path:
    wb = Workbook()
    wb.remove(wb.active)
    pkgs = []
    for pkg in r.project.packages:
        dfs = pkg.data_flows()
        pkgs.append(
            [
                pkg.path.name,
                pkg.name,
                pkg.created,
                pkg.product_version,
                len(dfs),
                sum(1 for d in dfs if not d.disabled),
                len(pkg.executables()) - len(dfs),
                len(pkg.connection_managers),
                len(pkg.variables),
            ]
        )
    _sheet(
        wb,
        "Packages",
        [
            "File",
            "Name",
            "Created",
            "SSIS version",
            "Data flows",
            "Enabled",
            "Other tasks",
            "Connections",
            "Variables",
        ],
        pkgs,
    )
    flows, comps, maps = [], [], []
    for f in r.flows:
        c = Counter(x.status for x in f.components)
        flows.append(
            [
                f.package.path.name,
                f.executable.name,
                "yes" if f.job.enabled else "no",
                f.file.name if f.file else "",
                len(f.components),
                c["converted"],
                c["partial"],
                c["todo"],
                len(f.job.destinations),
                f.todo_count,
                ", ".join(f.job.after),
                "; ".join(f.problems),
            ]
        )
        for x in f.components:
            comps.append(
                [
                    f.package.path.name,
                    f.executable.name,
                    x.name,
                    kinds.LABELS.get(x.kind, x.kind),
                    x.status,
                    x.detail,
                ]
            )
        for m in f.mappings:
            maps.append(
                [
                    f.package.path.name,
                    f.executable.name,
                    m.destination,
                    m.target,
                    m.field,
                    m.source,
                    m.how,
                ]
            )
    _sheet(
        wb,
        "DataFlows",
        [
            "Package",
            "Data flow",
            "Enabled",
            "Job file",
            "Components",
            "Converted",
            "Partial",
            "Todo",
            "Destinations",
            "Todo items",
            "Runs after",
            "Problems",
        ],
        flows,
    )
    _sheet(
        wb, "Components", ["Package", "Data flow", "Component", "Type", "Status", "Detail"], comps
    )
    _sheet(
        wb,
        "Mappings",
        ["Package", "Data flow", "Destination", "Target", "Field", "Source column", "How"],
        maps,
    )
    control = [
        [c.package.path.name, row.path, row.ssis_type, row.converted_as]
        for c in r.control
        for row in c.conversion.rows
    ]
    _sheet(wb, "ControlFlow", ["Package", "Task", "SSIS", "Flow task"], control)
    gaps = []
    for feat, used in sorted(flow_features(r).items()):
        g = gap_for(feat)
        gaps.append(
            [g.feature, len(used), ", ".join(used), g.equivalent, g.status, g.phase, g.to_build]
        )
    _sheet(
        wb,
        "Gaps",
        ["Feature", "Flows", "Used in", "Our equivalent", "Status", "Phase", "To build"],
        gaps,
    )
    wb.save(path)
    return path
