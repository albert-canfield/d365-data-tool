"""export-report.md: what each job construct became, and what to check in Visual Studio."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from d365tool.exporters.ssis.exporter import ExportOptions, ExportResult

CHECKLIST = [
    "Open the solution in Visual Studio 2022 with SQL Server Integration Services Projects "
    "and the KingswaySoft SSIS Integration Toolkit (Dynamics 365 and Productivity Pack / "
    "Premium File Pack) installed; the KingswaySoft developer licence is enough to open, "
    "edit and debug.",
    "Connection manager: open it, enter the credentials (no secret is exported; the project "
    "protection level is DontSaveSensitive) and press Test Connection.",
    "Dataverse sources and destinations: open each editor once so KingswaySoft refreshes "
    "column metadata (exported column types are placeholders: text unless a step uses the "
    "column as a number), then check the column mappings.",
    "Premium Service Lookup components: check the conditions and output columns.",
    "Script Component placeholders: implement the logic described in each one's Description "
    "(the step's SQL), or replace it with standard components. They have no compiled code "
    "and fail validation until then.",
    "Data flow annotations starting with TODO carry the job's open items.",
    "File paths: sources and destinations point under the --file-root folder; adjust them "
    "or parameterise them.",
    "Build the project (it validates every package) and run one package in debug mode "
    "against a test environment.",
]


def _cell(v: object) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")


def write_report(r: ExportResult, path: Path, o: ExportOptions) -> Path:
    c = r.counts()
    lines = [
        f"# SSIS export: {r.project_dir.name}",
        "",
        f"Solution: `{r.solution.name}`; project folder: `{r.project_dir.name}/`; "
        f"packages: {', '.join(f'`{p.name}`' for p in r.packages)}.",
        "",
        f"Constructs: {c['exact']} exact, {c['approximate']} approximate, "
        f"{c['placeholder']} placeholder.",
        "",
        "Statuses: exact = re-importing the package gives the same job construct; "
        "approximate = same rows, different shape (see note); placeholder = needs work in "
        "Visual Studio (the SQL is kept and re-imports unchanged).",
        "",
        "## Mapping",
        "",
        "| Job | Construct | SSIS | Status | Note |",
        "| --- | --- | --- | --- | --- |",
    ]
    for i in r.items:
        lines.append(
            f"| {_cell(i.job)} | {_cell(i.construct)} | {_cell(i.component)} | {i.status} | "
            f"{_cell(i.note)} |"
        )
    placeholders = [i for i in r.items if i.status == "placeholder"]
    if placeholders:
        lines += ["", "## To finish in Visual Studio", ""]
        lines += [f"- {i.job}: {i.construct} ({i.note})" for i in placeholders]
    if r.warnings:
        lines += ["", "## Warnings", ""]
        lines += [f"- {w}" for w in r.warnings]
    flows = r.flow_packages
    if flows:
        lines += ["", "## Control flows", ""]
        lines += [
            f"- `{p.name}.dtsx`: the control flow of flow `{f}` (containers, tasks, "
            "precedence constraints and event handlers; the designer lays it out on first open)"
            for f, p in flows.items()
        ]
        lines += [
            "- Execute SQL and Send Mail tasks use package connection managers named after "
            "the flow's data connections: fill in the server (and the sender on each Send "
            "Mail task).",
            "- Placeholders are empty Sequence Containers whose description starts with TODO.",
        ]
    lines += ["", "## Structural validation", ""]
    if r.problems:
        lines += [f"- {p}" for p in r.problems]
    else:
        lines.append(
            "Every package and the project passed the structural checks (well-formed XML, "
            "required attributes, unique DTSIDs and lineage ids, resolvable paths, columns, "
            "expressions, connections and layout)."
        )
    lines += [
        "",
        "These checks cannot replace loading the packages in SSIS: opening the solution in "
        "Visual Studio is the final check.",
        "",
        "## Check in Visual Studio",
        "",
    ]
    lines += [f"{n}. {t}" for n, t in enumerate(CHECKLIST, 1)]
    lines += [
        "",
        f"Connection: `{o.connection_name}` -> {o.url or 'placeholder URL (pass --profile)'}.",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
