"""Import an SSIS project again into the folder it was imported into.

Files the import writes are replaced (job, flow and script files keep their previous content
as a version); files it does not write, such as data files the user added, are left alone.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from d365tool import projects
from d365tool.importers.ssis.importer import ImportResult, import_ssis
from d365tool.jobs import history

SUMMARY_SKIP = {projects.PROJECT_FILE}


@dataclass
class ReimportSummary:
    folder: Path
    source: Path
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)  # not written by the import: left alone
    result: ImportResult | None = None


def _digest(p: Path) -> str | None:
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return None


def _files(folder: Path) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for p in folder.rglob("*"):
        rel = p.relative_to(folder)
        if any(x.startswith(".") for x in rel.parts) or not p.is_file() or p.is_symlink():
            continue
        out[rel.as_posix()] = _digest(p)
    return out


def reimport_project(folder: Path) -> ReimportSummary:
    """Re-run the import recorded in the folder's `d365-project.yaml`."""
    folder = folder.resolve()
    s = projects.load_settings(folder)
    if not s.source:
        raise projects.ProjectError(f"{folder.name} was not imported from SSIS")
    src = Path(s.source)
    if not src.exists():
        raise projects.ProjectError(
            f"the SSIS project is no longer at {src}; import it again from its new place"
        )
    before = _files(folder)
    with history.source("import"):
        result = import_ssis(src, folder, files_folder=s.files_folder)
    out = ReimportSummary(folder, src, result=result)
    written = set()
    for p in dict.fromkeys(result.written):
        rel = p.resolve().relative_to(folder).as_posix()
        written.add(rel)
        if rel in SUMMARY_SKIP:
            continue
        if rel not in before:
            out.added.append(rel)
        elif before[rel] != _digest(p):
            out.changed.append(rel)
        else:
            out.unchanged.append(rel)
    out.kept = sorted(r for r in before if r not in written and r not in SUMMARY_SKIP)
    out.added.sort()
    out.changed.sort()
    out.unchanged.sort()
    return out
