"""Structural checks for .dtsx packages and .dtproj projects.

Microsoft documents the package format ([MS-DTSX]) but ships no schema that validates a
real package end to end, so these checks encode the rules SSIS itself relies on when it
loads a package: required attributes and namespaces, well-formed and unique DTSIDs,
reference ids that follow the `Package\\Task\\Component.Outputs[...]` scheme, data-flow
paths whose ends exist, unique lineage ids that input columns and `#{...}` expressions
resolve to an upstream output, and a layout that names existing objects. Opening the
project in Visual Studio remains the final check.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

DTS = "{www.microsoft.com/SqlServer/Dts}"
SSIS = "{www.microsoft.com/SqlServer/SSIS}"
GUID_RE = re.compile(
    r"^\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}$"
)
REF_RE = re.compile(r"#\{([^}]*)\}")
ROOT_ATTRS = (
    "refId",
    "CreationName",
    "DTSID",
    "ExecutableType",
    "ObjectName",
    "VersionGUID",
    "LastModifiedProductVersion",
)
# Task settings that hold a connection manager DTSID.
CM_ATTRS = ("TaskSourcePath", "TaskDestinationPath", "Connection", "SMTPServer")
PROTECTION = {
    "0": "DontSaveSensitive",
    "1": "EncryptSensitiveWithUserKey",
    "2": "EncryptSensitiveWithPassword",
    "3": "EncryptAllWithPassword",
    "4": "EncryptAllWithUserKey",
    "5": "ServerStorage",
}


def _a(el: ET.Element, name: str) -> str | None:
    return el.get(DTS + name)


def validate_package(path: Path, project_connections: set[str] | None = None) -> list[str]:
    """Problems found in one .dtsx (empty when it passes every check)."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
        root = ET.fromstring(text)
    except (ET.ParseError, OSError) as e:
        return [f"not well-formed XML: {e}"]
    errors: list[str] = []
    if root.tag != DTS + "Executable":
        return ["root element is not DTS:Executable in namespace www.microsoft.com/SqlServer/Dts"]
    for a in ROOT_ATTRS:
        if not _a(root, a):
            errors.append(f"package: missing DTS:{a}")
    if _a(root, "refId") != "Package":
        errors.append("package: DTS:refId must be 'Package'")
    if _a(root, "ExecutableType") != "Microsoft.Package":
        errors.append("package: DTS:ExecutableType must be Microsoft.Package")
    fmt = [p for p in root.findall(DTS + "Property") if _a(p, "Name") == "PackageFormatVersion"]
    if not fmt or (fmt[0].text or "").strip() != "8":
        errors.append("package: PackageFormatVersion must be 8")

    dtsids: dict[str, str] = {}

    def dtsid(el: ET.Element, what: str) -> None:
        v = _a(el, "DTSID")
        if v is None:
            return
        if not GUID_RE.match(v):
            errors.append(f"{what}: DTSID {v} is not a {{GUID}}")
        elif v.upper() in dtsids:
            errors.append(f"{what}: DTSID {v} is also used by {dtsids[v.upper()]}")
        else:
            dtsids[v.upper()] = what

    dtsid(root, "package")
    cm_refs: set[str] = set()
    cm_ids: set[str] = set()
    for cm in root.iter(DTS + "ConnectionManager"):
        ref = _a(cm, "refId")
        if ref is None:
            continue
        name = _a(cm, "ObjectName") or ""
        if ref != f"Package.ConnectionManagers[{name}]":
            errors.append(f"connection {name}: refId {ref} does not match its name")
        if not _a(cm, "CreationName"):
            errors.append(f"connection {name}: missing DTS:CreationName")
        dtsid(cm, f"connection {name}")
        cm_refs.add(ref)
        cm_ids.add((_a(cm, "DTSID") or "").upper())
    project_connections = project_connections or set()

    connections = cm_refs | project_connections
    task_refs: set[str] = set()

    def scope(el: ET.Element, ref: str) -> dict[str, ET.Element]:
        """Check the executables, constraints and event handlers inside `el`."""
        execs = el.find(DTS + "Executables")
        tasks: dict[str, ET.Element] = {}
        for ex in list(execs) if execs is not None else []:
            name = _a(ex, "ObjectName") or ""
            tref = _a(ex, "refId") or ""
            if tref != f"{ref}\\{name}":
                errors.append(f"task {name}: refId {tref} must be {ref}\\{name}")
            if tref in tasks or tref in task_refs:
                errors.append(f"task {name}: duplicate refId")
            tasks[tref] = ex
            task_refs.add(tref)
            for a in ("CreationName", "ExecutableType", "DTSID"):
                if not _a(ex, a):
                    errors.append(f"task {name}: missing DTS:{a}")
            dtsid(ex, f"task {tref}")
            od = ex.find(DTS + "ObjectData")
            if _a(ex, "ExecutableType") == "Microsoft.Pipeline":
                pl = od.find("pipeline") if od is not None else None
                if pl is None:
                    errors.append(f"task {name}: data flow without <pipeline>")
                else:
                    errors.extend(_check_pipeline(pl, tref, connections))
            for data in list(od) if od is not None else []:
                for k, v in data.attrib.items():
                    key = k.rsplit("}", 1)[-1]
                    if key in CM_ATTRS and v and v.startswith("{") and v.upper() not in cm_ids:
                        errors.append(f"task {name}: {key} {v} is not a connection manager DTSID")
            for sub in ex.iter():
                if sub is not ex and sub.tag in (
                    DTS + "ForEachEnumerator",
                    DTS + "ForEachVariableMapping",
                ):
                    dtsid(sub, f"task {tref}: {sub.tag.rsplit('}', 1)[-1]}")
            if ex.find(DTS + "Executables") is not None:
                scope(ex, tref)
            handlers(ex, tref)
        pcs = el.find(DTS + "PrecedenceConstraints")
        for pc in list(pcs) if pcs is not None else []:
            pname = _a(pc, "ObjectName")
            dtsid(pc, f"constraint {ref}.{pname}")
            if (_a(pc, "refId") or "") != f"{ref}.PrecedenceConstraints[{pname}]":
                errors.append(f"constraint {pname}: refId {_a(pc, 'refId')} does not match")
            for k in ("From", "To"):
                if _a(pc, k) not in tasks:
                    errors.append(f"constraint {pname}: {k} {_a(pc, k)} is not a task")
        return tasks

    def handlers(el: ET.Element, ref: str) -> None:
        ehs = el.find(DTS + "EventHandlers")
        for eh in list(ehs) if ehs is not None else []:
            href = f"{ref}.EventHandlers[{_a(eh, 'EventName')}]"
            if _a(eh, "refId") != href:
                errors.append(f"event handler {_a(eh, 'EventName')}: refId must be {href}")
            dtsid(eh, f"event handler {href}")
            scope(eh, href)

    tasks = scope(root, "Package")
    handlers(root, "Package")
    errors += _check_layout(root, tasks)
    return errors


def _check_pipeline(pl: ET.Element, flow_ref: str, connections: set[str]) -> list[str]:
    errors: list[str] = []
    ids: set[str] = set()
    lineage: dict[str, str] = {}  # lineage id -> component ref
    outputs: dict[str, ET.Element] = {}
    inputs: dict[str, ET.Element] = {}
    owner: dict[str, str] = {}  # port ref -> component ref
    comps = pl.find("components")
    comp_list = list(comps) if comps is not None else []
    comp_refs: set[str] = set()

    def unique(ref: str | None, what: str) -> None:
        if not ref:
            errors.append(f"{what}: missing refId")
        elif ref in ids:
            errors.append(f"{what}: duplicate refId {ref}")
        else:
            ids.add(ref)

    for c in comp_list:
        name = c.get("name") or ""
        cref = c.get("refId") or ""
        what = f"{flow_ref}: component {name}"
        if cref != f"{flow_ref}\\{name}":
            errors.append(f"{what}: refId {cref} does not match its name")
        unique(cref, what)
        comp_refs.add(cref)
        if not c.get("componentClassID"):
            errors.append(f"{what}: missing componentClassID")
        for cn in c.iter("connection"):
            ref = cn.get("connectionManagerRefId")
            if ref and ref not in connections:
                errors.append(f"{what}: connection {ref} is not defined")
        for tag, kind in (("inputs", "Inputs"), ("outputs", "Outputs")):
            ports = c.find(tag)
            for p in list(ports) if ports is not None else []:
                pref = p.get("refId") or ""
                if pref != f"{cref}.{kind}[{p.get('name')}]":
                    errors.append(f"{what}: port refId {pref} does not match its name")
                unique(pref, what)
                owner[pref] = cref
                (inputs if tag == "inputs" else outputs)[pref] = p
                ext = {x.get("refId") for x in p.iter("externalMetadataColumn")}
                for x in ext:
                    unique(x, what)
                for col in p.iter("outputColumn"):
                    r = col.get("refId")
                    unique(r, what)
                    if r != f"{pref}.Columns[{col.get('name')}]":
                        errors.append(f"{what}: column refId {r} does not match its name")
                    if col.get("lineageId") != r:
                        errors.append(f"{what}: output column {r} lineageId differs from refId")
                    lineage[r or ""] = cref
                    if (
                        col.get("externalMetadataColumnId")
                        and col.get("externalMetadataColumnId") not in ext
                    ):
                        errors.append(f"{what}: {r} external column is not defined on its port")
                for col in p.iter("inputColumn"):
                    unique(col.get("refId"), what)
                    if (
                        col.get("externalMetadataColumnId")
                        and col.get("externalMetadataColumnId") not in ext
                    ):
                        errors.append(
                            f"{what}: {col.get('refId')} external column is not defined on its port"
                        )
    for c in comp_list:
        cref = c.get("refId") or ""
        for p in c.iter("output"):
            sync = p.get("synchronousInputId")
            if sync and owner.get(sync) != cref:
                errors.append(f"{cref}: output {p.get('name')} is synchronous with a foreign input")
            if c.get("componentClassID") == "Microsoft.Multicast" and p.get(
                "exclusionGroup"
            ) not in (
                None,
                "0",
            ):
                errors.append(f"{cref}: Multicast output {p.get('name')} must not be exclusive")
            if p.get("isErrorOut") == "true":
                flags = {col.get("specialFlags") for col in p.iter("outputColumn")}
                if not {"1", "2"} <= flags:
                    errors.append(
                        f"{cref}: error output {p.get('name')} lacks ErrorCode/ErrorColumn"
                    )

    upstream: dict[str, set[str]] = {r: set() for r in comp_refs}
    starts: set[str] = set()
    ends: set[str] = set()
    paths = pl.find("paths")
    path_ids: set[str] = set()
    for p in list(paths) if paths is not None else []:
        ref, s, e = p.get("refId"), p.get("startId") or "", p.get("endId") or ""
        if ref != f"{flow_ref}.Paths[{p.get('name')}]":
            errors.append(f"{flow_ref}: path refId {ref} does not match its name")
        if ref in path_ids:
            errors.append(f"{flow_ref}: duplicate path {ref}")
        path_ids.add(ref or "")
        if s not in outputs:
            errors.append(f"{flow_ref}: path {ref} starts at unknown output {s}")
        if e not in inputs:
            errors.append(f"{flow_ref}: path {ref} ends at unknown input {e}")
        if s in starts:
            errors.append(f"{flow_ref}: output {s} has more than one path")
        if e in ends:
            errors.append(f"{flow_ref}: input {e} has more than one path")
        starts.add(s)
        ends.add(e)
        if s in owner and e in owner:
            upstream[owner[e]].add(owner[s])
    for e in inputs:
        if e not in ends:
            errors.append(f"{flow_ref}: input {e} is not connected")

    def ancestors(ref: str) -> set[str]:
        seen: set[str] = set()
        todo = [ref]
        while todo:
            for u in upstream.get(todo.pop(), ()):
                if u not in seen:
                    seen.add(u)
                    todo.append(u)
        return seen

    anc = {r: ancestors(r) for r in comp_refs}
    for c in comp_list:
        cref = c.get("refId") or ""
        if cref in anc[cref]:
            errors.append(f"{cref}: the data flow has a cycle")
        for col in c.iter("inputColumn"):
            lin = col.get("lineageId") or ""
            if lin not in lineage:
                errors.append(f"{cref}: input column {col.get('refId')} lineage {lin} not found")
            elif lineage[lin] not in anc[cref]:
                errors.append(
                    f"{cref}: input column {col.get('refId')} reads a column that is not upstream"
                )
        for prop in c.iter("property"):
            if prop.get("containsID") != "true":
                continue
            for ref in REF_RE.findall(prop.text or ""):
                if ref not in ids:
                    errors.append(f"{cref}: property {prop.get('name')} refers to unknown {ref}")
                elif ref in lineage and lineage[ref] != cref and lineage[ref] not in anc[cref]:
                    errors.append(
                        f"{cref}: property {prop.get('name')} reads {ref} which is not upstream"
                    )
    return errors


def _check_layout(root: ET.Element, tasks: dict[str, ET.Element]) -> list[str]:
    dtp = root.find(DTS + "DesignTimeProperties")
    if dtp is None or not (dtp.text or "").strip():
        return []
    try:
        layout = ET.fromstring((dtp.text or "").strip())
    except ET.ParseError as e:
        return [f"layout: not well-formed XML ({e})"]
    known = set(tasks)
    for ex in tasks.values():
        pl = ex.find(f"{DTS}ObjectData/pipeline")
        if pl is None:
            continue
        known |= {c.get("refId") or "" for c in pl.iter("component")}
        known |= {p.get("refId") or "" for p in pl.iter("path")}
    pcs = root.find(DTS + "PrecedenceConstraints")
    known |= {_a(pc, "refId") or "" for pc in (list(pcs) if pcs is not None else [])}
    errors = []
    for el in layout.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag in ("NodeLayout", "EdgeLayout") and el.get("Id") not in known:
            errors.append(f"layout: {tag} {el.get('Id')} names no package object")
        if tag in ("TaskHost",) and el.get("design-time-name") not in known:
            errors.append(f"layout: TaskHost {el.get('design-time-name')} names no task")
    return errors


def validate_dtproj(path: Path) -> list[str]:
    errors: list[str] = []
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError) as e:
        return [f"not well-formed XML: {e}"]
    if root.tag != "Project":
        return ["root element is not Project"]
    model = root.findtext("DeploymentModel")
    if model != "Project":
        errors.append("DeploymentModel must be Project")
    proj = root.find(f"DeploymentModelSpecificContent/Manifest/{SSIS}Project")
    if proj is None:
        return errors + ["missing SSIS:Project manifest"]
    level = proj.get(SSIS + "ProtectionLevel")
    base = path.parent
    db = root.findtext("Database/FullPath")
    if not db or not (base / db).exists():
        errors.append(f"database file {db} not found")
    if not (base / "Project.params").exists():
        errors.append("Project.params not found")
    else:
        try:
            ET.parse(base / "Project.params")
        except ET.ParseError as e:
            errors.append(f"Project.params: not well-formed XML ({e})")
    conns: set[str] = set()
    for cm in proj.iter(SSIS + "ConnectionManager"):
        n = cm.get(SSIS + "Name") or ""
        f = base / n
        if not f.exists():
            errors.append(f"connection manager file {n} not found")
            continue
        try:
            el = ET.parse(f).getroot()
        except ET.ParseError as e:
            errors.append(f"{n}: not well-formed XML ({e})")
            continue
        if el.tag != DTS + "ConnectionManager" or not GUID_RE.match(_a(el, "DTSID") or ""):
            errors.append(f"{n}: not a DTS:ConnectionManager with a DTSID")
        conns.add(f"Project.ConnectionManagers[{_a(el, 'ObjectName')}]")
    meta = {m.get(SSIS + "Name"): m for m in proj.iter(SSIS + "PackageMetaData")}
    for p in proj.iter(SSIS + "Package"):
        n = p.get(SSIS + "Name") or ""
        f = base / n
        if not f.exists():
            errors.append(f"package {n} not found")
            continue
        try:
            pk = ET.parse(f).getroot()
        except ET.ParseError as e:
            errors.append(f"{n}: not well-formed XML ({e})")
            continue
        pl = PROTECTION.get(_a(pk, "ProtectionLevel") or "1")
        if pl != level:
            errors.append(f"{n}: ProtectionLevel {pl} differs from the project's {level}")
        m = meta.get(n)
        if m is None:
            errors.append(f"{n}: no PackageMetaData entry")
        else:
            props = {
                x.get(SSIS + "Name"): (x.text or "").strip() for x in m.iter(SSIS + "Property")
            }
            if props.get("ID", "").upper() != (_a(pk, "DTSID") or "").upper():
                errors.append(f"{n}: PackageMetaData ID differs from the package DTSID")
        errors += [f"{n}: {e}" for e in validate_package(f, conns)]
    return errors
