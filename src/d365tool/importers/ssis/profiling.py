"""SSIS Data Profiling Task -> a job that reads each profiled table and profiles it.

The task's profile requests (the ProfileInput element) name tables of ADO.NET connections; each
table becomes a `sqlserver` source and a `profile` step. Candidate key and functional
dependency thresholds carry over; the XML output file becomes a JSON profile next to it.
Value inclusion has no equivalent and becomes a TODO.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Any

from d365tool.importers.ssis.inventory import Executable, Package
from d365tool.jobs.models import Job, Origin, Todo

SUPPORTED = {
    "ColumnNullRatioProfileRequest",
    "ColumnStatisticsProfileRequest",
    "ColumnLengthDistributionProfileRequest",
    "ColumnValueDistributionProfileRequest",
    "ColumnPatternProfileRequest",
    "CandidateKeyProfileRequest",
    "FunctionalDependencyProfileRequest",
}


def is_profiling_task(ex: Executable) -> bool:
    return "dataprofiling" in ex.type.lower()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "table"


@dataclass
class _Table:
    source: str | None
    schema: str
    table: str
    columns: list[str] = field(default_factory=list)
    wildcard: bool = False
    kinds: set[str] = field(default_factory=set)
    key_threshold: float | None = None
    fd_threshold: float | None = None


def _float(text: str | None) -> float | None:
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _requests(xml: str) -> tuple[list[_Table], list[str]]:
    """Tables profiled and the request kinds with no equivalent."""
    root = ET.fromstring(xml)
    tables: dict[tuple[str | None, str, str], _Table] = {}
    unsupported: list[str] = []
    for req in root.iter():
        kind = _local(req.tag)
        if not kind.endswith("ProfileRequest"):
            continue
        if kind not in SUPPORTED:
            unsupported.append(kind)
            continue
        tab = next((x for x in req.iter() if _local(x.tag) == "Table"), None)
        if tab is None:
            continue
        ds = next((x.text for x in req.iter() if _local(x.tag) == "DataSourceID"), None)
        key = (ds, tab.get("Schema") or "dbo", tab.get("Table") or "")
        t = tables.setdefault(key, _Table(ds, key[1], key[2]))
        t.kinds.add(kind)
        for col in (x for x in req.iter() if _local(x.tag) == "Column"):
            name = col.get("ColumnName") or col.get("Name")
            if (col.get("IsWildCard") or "").lower() == "true":
                t.wildcard = True
            elif name and name not in t.columns:
                t.columns.append(name)
        for x in req.iter():
            tag = _local(x.tag)
            if tag == "KeyStrengthThreshold":
                t.key_threshold = _float(x.text)
            elif tag == "FDStrengthThreshold":
                t.fd_threshold = _float(x.text)
    return [t for t in tables.values() if t.table], unsupported


def convert_profiling(pkg: Package, ex: Executable, job_name: str) -> tuple[Job, list[str]]:
    """The job for a Data Profiling Task, and the data connections it uses."""
    td = ex.task_data
    todo: list[Todo] = []

    def gap(reason: str, original: str | None = None) -> None:
        todo.append(
            Todo(component=ex.name, kind="data_profiling", reason=reason, original=original)
        )

    xml = td.get("ProfileInputXml") or ""
    tables: list[_Table] = []
    unsupported: list[str] = []
    if xml:
        try:
            tables, unsupported = _requests(xml)
        except ET.ParseError as e:
            gap(f"the profile requests do not parse: {e}")
    if not tables:
        gap("no profiled table was found; add a source and a profile step by hand", xml or None)
    for kind in sorted(set(unsupported)):
        gap(
            f"{kind} has no equivalent (value inclusion between tables): check it with a "
            "lookup or compare step"
        )
    out_path: str | None = None
    dest = td.get("Destination") or ""
    if (td.get("DestinationType") or "0") == "0" and dest:
        cm = pkg.connection(dest)
        if cm is not None and cm.path:
            name = PureWindowsPath(cm.path).name or "profile.xml"
            out_path = "./out/" + re.sub(r"\.[^.]*$", "", name) + ".json"
    elif dest:
        gap(f"the profile was written to the variable {dest}; set file: on the profile step")
    sources: dict[str, Any] = {}
    steps: list[dict[str, Any]] = []
    conns: list[str] = []
    for t in tables:
        cm = pkg.connection(t.source) if t.source else None
        conn = _slug(cm.name) if cm is not None else "profiled_database"
        if conn not in conns:
            conns.append(conn)
        src = _slug(f"{t.schema}_{t.table}") if t.schema.lower() != "dbo" else _slug(t.table)
        cols = ", ".join(f"[{c}]" for c in t.columns) if t.columns and not t.wildcard else "*"
        sources[src] = {
            "type": "sqlserver",
            "connection": conn,
            "query": f"SELECT {cols} FROM [{t.schema}].[{t.table}]",
        }
        tr: dict[str, Any] = {"type": "profile", "input": src}
        if "CandidateKeyProfileRequest" not in t.kinds:
            tr["keys"] = False
        elif t.key_threshold is not None:
            tr["key_threshold"] = t.key_threshold
        if "FunctionalDependencyProfileRequest" not in t.kinds:
            tr["dependencies"] = False
        elif t.fd_threshold is not None:
            tr["dependency_threshold"] = t.fd_threshold
        if out_path:
            tr["file"] = out_path if len(tables) == 1 else out_path.replace(".json", f"_{src}.json")
        steps.append({"name": f"profile_{src}", "transform": tr})
    for c in conns:
        gap(
            f"create the data connection '{c}' (or put an ODBC connection string in the "
            "sources' connection)"
        )
    job = Job.model_validate(
        {
            "job": job_name,
            "description": f"From the SSIS Data Profiling Task '{ex.name}'",
            "profile": "<set me>",
            "origin": Origin(package=pkg.path.name, executable=ex.name),
            "sources": sources,
            "steps": steps,
        }
    )
    job.todo += todo
    return job, conns
