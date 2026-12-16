"""Read an SSIS project (.slnx/.sln/.dtproj/.dtsx/.params/.conmgr) into an inventory.

Parsing only: no conversion. Sensitive values (properties flagged `Sensitive="1"`, secrets
in connection strings) are never read into the model.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

DTS = "{www.microsoft.com/SqlServer/Dts}"
SSIS = "{www.microsoft.com/SqlServer/SSIS}"
SKIP_DIRS = {"bin", "obj", ".vs", "__macosx"}
# Files operating systems add next to real ones: macOS AppleDouble ("._x"), Finder and
# Explorer metadata.
JUNK_FILES = {".ds_store", "thumbs.db", "desktop.ini"}


def is_junk(path: Path) -> bool:
    name = path.name.lower()
    return name.startswith("._") or name in JUNK_FILES


SECRET_KEY_RE = re.compile(r"pass|pwd|secret|token|credential|cert|apikey|clientkey", re.I)
URL_KEY_RE = re.compile(r"url|server|endpoint|organization|discovery|address", re.I)


class SsisParseError(Exception):
    pass


@dataclass
class Column:
    ref_id: str
    name: str
    lineage_id: str
    data_type: str | None = None
    length: int | None = None
    precision: int | None = None
    scale: int | None = None
    external: str | None = None  # external metadata column name (attribute / file column)
    sort_key: int = 0
    properties: dict[str, str] = field(default_factory=dict)


@dataclass
class Port:
    ref_id: str
    name: str
    kind: str  # input | output
    is_error: bool = False
    sync_input: str | None = None
    is_sorted: bool = False
    error_disposition: str | None = None
    properties: dict[str, str] = field(default_factory=dict)
    columns: list[Column] = field(default_factory=list)
    external_columns: list[str] = field(default_factory=list)


@dataclass
class Component:
    ref_id: str
    name: str
    class_id: str
    type_name: str
    description: str = ""
    properties: dict[str, str] = field(default_factory=dict)
    array_properties: dict[str, list[str]] = field(default_factory=dict)
    connections: dict[str, str] = field(default_factory=dict)  # name -> connection manager ref
    inputs: list[Port] = field(default_factory=list)
    outputs: list[Port] = field(default_factory=list)

    @property
    def short_type(self) -> str:
        return self.type_name.rsplit(".", 1)[-1]


@dataclass
class DataFlow:
    components: list[Component] = field(default_factory=list)
    paths: list[tuple[str, str]] = field(default_factory=list)  # (output ref, input ref)


@dataclass
class Executable:
    ref_id: str
    name: str
    type: str
    disabled: bool = False
    description: str = ""
    data_flow: DataFlow | None = None
    file_system: dict[str, str] | None = None
    children: list[Executable] = field(default_factory=list)
    precedence: list[Precedence] = field(default_factory=list)
    # DTS attributes of the executable (loop expressions and the like).
    attributes: dict[str, str] = field(default_factory=dict)
    # Task-specific settings: Execute SQL, Execute Package, Foreach enumerator.
    task_data: dict[str, str] = field(default_factory=dict)
    # Repeated task settings: (tag, attributes), e.g. SQL result / parameter bindings,
    # Execute Package parameter assignments, Foreach item enumerator rows.
    task_items: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    # Property name -> SSIS expression (DTS:PropertyExpression); enumerator ones are
    # prefixed "Enumerator.".
    property_expressions: dict[str, str] = field(default_factory=dict)
    variables: list[Variable] = field(default_factory=list)
    # Event name (OnError, ...) -> handler; its children and precedence are the tasks.
    event_handlers: list[Executable] = field(default_factory=list)

    @property
    def short_type(self) -> str:
        return self.type.rsplit(".", 1)[-1].replace("STOCK:", "").lower()

    @property
    def is_container(self) -> bool:
        return self.short_type in ("sequence", "forloop", "foreachloop")


@dataclass
class Precedence:
    from_ref: str
    to_ref: str
    value: str = "success"
    expression: str | None = None
    logical_and: bool = True
    # 1 expression, 2 constraint, 3 expression and constraint, 4 expression or constraint.
    eval_op: str = "2"


@dataclass
class ConnectionManager:
    ref_id: str
    dtsid: str
    name: str
    creation_name: str
    path: str | None = None  # file connections
    url: str | None = None  # CRM / HTTP connections, when stored
    keys: list[str] = field(default_factory=list)  # connection string keys (values dropped)
    connection_string_saved: bool = False
    file_usage: str | None = None  # FILE: 0 file, 1 create file, 2 folder, 3 create folder
    smtp_server: str | None = None  # SMTP connections


@dataclass
class Variable:
    namespace: str
    name: str
    data_type: str | None
    value: str | None
    expression: str | None = None


@dataclass
class Package:
    path: Path
    name: str
    creator: str | None = None
    created: str | None = None
    product_version: str | None = None
    protection_level: str | None = None
    connection_managers: list[ConnectionManager] = field(default_factory=list)
    variables: list[Variable] = field(default_factory=list)
    root: Executable | None = None
    parameters: list[Parameter] = field(default_factory=list)
    # Data flow ref id -> annotation texts from the designer layout.
    annotations: dict[str, list[str]] = field(default_factory=dict)
    project_connections: list[ConnectionManager] = field(default_factory=list)
    project_parameters: list[Parameter] = field(default_factory=list)

    def executables(self) -> list[Executable]:
        out: list[Executable] = []

        def walk(e: Executable) -> None:
            for c in e.children:
                out.append(c)
                walk(c)

        if self.root:
            walk(self.root)
        return out

    def data_flows(self) -> list[Executable]:
        return [e for e in self.executables() if e.data_flow is not None]

    def connection(self, ref: str) -> ConnectionManager | None:
        for cm in self.connection_managers:
            if ref in (cm.ref_id, cm.dtsid, cm.name):
                return cm
        key = ref.removesuffix(":external")
        m = re.fullmatch(r"Project\.ConnectionManagers\[(.*)\]", ref)
        for cm in self.project_connections:
            if key == cm.dtsid or (m and m.group(1) == cm.name) or ref == cm.name:
                return cm
        return None

    def parents(self) -> dict[str, Executable]:
        """Executable ref id -> its parent executable."""
        out: dict[str, Executable] = {}

        def walk(e: Executable) -> None:
            for c in e.children:
                out[c.ref_id] = e
                walk(c)

        if self.root:
            walk(self.root)
        return out


@dataclass
class Parameter:
    scope: str
    name: str
    data_type: str | None = None
    value: str | None = None
    sensitive: bool = False


@dataclass
class Project:
    path: Path
    name: str
    packages: list[Package] = field(default_factory=list)
    parameters: list[Parameter] = field(default_factory=list)
    connection_managers: list[ConnectionManager] = field(default_factory=list)
    product_version: str | None = None


def _int(v: str | None) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except ValueError:
        return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _props(el: ET.Element | None) -> tuple[dict[str, str], dict[str, list[str]]]:
    plain: dict[str, str] = {}
    arrays: dict[str, list[str]] = {}
    if el is None:
        return plain, arrays
    for p in el.findall("property"):
        name = p.get("name") or ""
        if p.get("Sensitive") == "1" or p.get("sensitive") == "1":
            continue
        arr = p.find("arrayElements")
        if arr is not None:
            arrays[name] = [a.text or "" for a in arr]
        else:
            plain[name] = p.text or ""
    return plain, arrays


def _ref(v: str | None) -> str:
    v = (v or "").strip()
    return v[2:-1] if v.startswith("#{") and v.endswith("}") else v


def _parse_port(el: ET.Element, kind: str, ext_names: dict[str, str]) -> Port:
    props, _ = _props(el.find("properties"))
    port = Port(
        ref_id=el.get("refId") or "",
        name=el.get("name") or "",
        kind=kind,
        is_error=el.get("isErrorOut") == "true",
        sync_input=el.get("synchronousInputId"),
        is_sorted=el.get("isSorted") == "true",
        error_disposition=el.get("errorRowDisposition"),
        properties=props,
    )
    ext = el.find("externalMetadataColumns")
    if ext is not None:
        for e in ext:
            port.external_columns.append(e.get("name") or "")
            ext_names[e.get("refId") or ""] = e.get("name") or ""
    cols = el.find(f"{kind}Columns")
    for c in cols if cols is not None else []:
        cprops, _ = _props(c.find("properties"))
        ref_id = c.get("refId") or ""
        port.columns.append(
            Column(
                ref_id=ref_id,
                name=c.get("name") or c.get("cachedName") or "",
                lineage_id=c.get("lineageId") or ref_id,
                data_type=c.get("dataType") or c.get("cachedDataType"),
                length=_int(c.get("length") or c.get("cachedLength")),
                precision=_int(c.get("precision") or c.get("cachedPrecision")),
                scale=_int(c.get("scale") or c.get("cachedScale")),
                external=c.get("externalMetadataColumnId"),
                sort_key=_int(c.get("sortKeyPosition") or c.get("cachedSortKeyPosition")) or 0,
                properties=cprops,
            )
        )
    return port


def _parse_pipeline(pl: ET.Element) -> DataFlow:
    df = DataFlow()
    comps = pl.find("components")
    for c in comps if comps is not None else []:
        props, arrays = _props(c.find("properties"))
        ext_names: dict[str, str] = {}
        comp = Component(
            ref_id=c.get("refId") or "",
            name=c.get("name") or "",
            class_id=c.get("componentClassID") or "",
            type_name=props.get("UserComponentTypeName") or c.get("componentClassID") or "",
            description=c.get("description") or "",
            properties=props,
            array_properties=arrays,
        )
        conns = c.find("connections")
        for cn in conns if conns is not None else []:
            comp.connections[cn.get("name") or ""] = cn.get("connectionManagerRefId") or cn.get(
                "connectionManagerID", ""
            )
        ins = c.find("inputs")
        outs = c.find("outputs")
        comp.inputs = [_parse_port(i, "input", ext_names) for i in (ins if ins is not None else [])]
        comp.outputs = [
            _parse_port(o, "output", ext_names) for o in (outs if outs is not None else [])
        ]
        for port in comp.inputs + comp.outputs:
            for col in port.columns:
                if col.external is not None:
                    col.external = ext_names.get(col.external) or _bracket_tail(col.external)
        df.components.append(comp)
    paths = pl.find("paths")
    for p in paths if paths is not None else []:
        df.paths.append((p.get("startId") or "", p.get("endId") or ""))
    return df


def _bracket_tail(ref: str) -> str | None:
    m = re.search(r"\[([^\]]*)\]$", ref or "")
    return m.group(1) if m else None


def _parse_connection_string(cs: str) -> tuple[str | None, list[str]]:
    url: str | None = None
    keys: list[str] = []
    for part in cs.split(";"):
        k, sep, v = part.partition("=")
        k = k.strip()
        if not sep or not k:
            continue
        keys.append(k)
        if SECRET_KEY_RE.search(k):
            continue
        v = v.strip()
        if url is None and URL_KEY_RE.search(k) and v.lower().startswith("http"):
            url = v
    return url, keys


def _parse_cm(el: ET.Element) -> ConnectionManager:
    cm = ConnectionManager(
        ref_id=el.get(f"{DTS}refId") or "",
        dtsid=el.get(f"{DTS}DTSID") or "",
        name=el.get(f"{DTS}ObjectName") or "",
        creation_name=el.get(f"{DTS}CreationName") or "",
    )
    od = el.find(f"{DTS}ObjectData")
    inner = list(od)[0] if od is not None and len(od) else None
    if inner is None:
        return cm
    cs = inner.get(f"{DTS}ConnectionString") or inner.get("ConnectionString") or ""
    if cm.creation_name.upper() in ("FILE", "FLATFILE", "MULTIFILE", "EXCEL"):
        cm.path = cs or None
        cm.connection_string_saved = bool(cs)
        cm.file_usage = inner.get(f"{DTS}FileUsageType") or inner.get("FileUsageType")
    elif cm.creation_name.upper() == "SMTP":
        for part in cs.split(";"):
            k, _, v = part.partition("=")
            if k.strip().lower() == "smtpserver":
                cm.smtp_server = v.strip() or None
        cm.connection_string_saved = bool(cs)
    elif cs:
        cm.url, cm.keys = _parse_connection_string(cs)
        cm.connection_string_saved = True
    return cm


def _parse_executable(el: ET.Element) -> Executable:
    ex = Executable(
        ref_id=el.get(f"{DTS}refId") or "",
        name=el.get(f"{DTS}ObjectName") or "",
        type=el.get(f"{DTS}ExecutableType") or el.get(f"{DTS}CreationName") or "",
        disabled=(el.get(f"{DTS}Disabled") or "").lower() == "true",
        description=el.get(f"{DTS}Description") or "",
    )
    ex.attributes = {_local(k): v for k, v in el.attrib.items()}
    od = el.find(f"{DTS}ObjectData")
    if od is not None:
        pl = od.find("pipeline")
        if pl is not None:
            ex.data_flow = _parse_pipeline(pl)
        for child in od:
            tag = _local(child.tag)
            if tag == "FileSystemData":
                ex.file_system = {_local(k): v for k, v in child.attrib.items()}
            elif tag == "SqlTaskData":
                ex.task_data = {
                    _local(k): v for k, v in child.attrib.items() if not SECRET_KEY_RE.search(k)
                }
            elif tag == "ExecutePackageTask":
                for x in child:
                    if _local(x.tag) == "ParameterAssignment":
                        ex.task_items.append(
                            (
                                "ParameterAssignment",
                                {_local(y.tag): (y.text or "").strip() for y in x},
                            )
                        )
                    else:
                        ex.task_data[_local(x.tag)] = (x.text or "").strip()
            elif tag in TASK_DATA_TAGS:
                ex.task_data = _safe_attrs(child)
                if tag == "DataProfilingTaskData":
                    for x in child:
                        if _local(x.tag) == "ProfileInput" and (x.text or "").strip():
                            ex.task_data["ProfileInputXml"] = x.text or ""
                if tag == "ScriptProject":
                    code = _script_code(child)
                    if code:
                        ex.task_data["ScriptCode"] = code
            if tag == "SqlTaskData":
                for x in child:
                    ex.task_items.append((_local(x.tag), _safe_attrs(x)))
    for pe in el.findall(f"{DTS}PropertyExpression"):
        ex.property_expressions[pe.get(f"{DTS}Name") or ""] = pe.text or ""
    ex.variables = _parse_variables(el)
    fe = el.find(f"{DTS}ForEachEnumerator")
    if fe is not None:
        ex.task_data["Enumerator"] = fe.get(f"{DTS}CreationName") or ""
        for pe in fe.findall(f"{DTS}PropertyExpression"):
            ex.property_expressions[f"Enumerator.{pe.get(f'{DTS}Name') or ''}"] = pe.text or ""
        for node in fe.iter():
            tag = _local(node.tag)
            if tag == "FEIEItem":
                values = [
                    (v.get("Type") or "8", v.get("Value") or "")
                    for v in node
                    if _local(v.tag) == "FEIEItemValue"
                ]
                ex.task_items.append(
                    ("FEIEItem", {str(i): f"{t}:{v}" for i, (t, v) in enumerate(values)})
                )
                continue
            if tag == "FEIEItemValue":
                continue
            for k, v in node.attrib.items():
                name = _local(k)
                if tag in ("FEFEProperty", "FEEADO", "FEESchemaRowset") or name in (
                    "Folder",
                    "FileSpec",
                    "Recurse",
                    "FileNameRetrievalType",
                ):
                    ex.task_data[name] = v
    vm = el.find(f"{DTS}ForEachVariableMappings")
    for m in vm if vm is not None else []:
        ex.task_data[f"Variable[{m.get(f'{DTS}ValueIndex') or '0'}]"] = (
            m.get(f"{DTS}VariableName") or ""
        )
    execs = el.find(f"{DTS}Executables")
    for c in execs if execs is not None else []:
        ex.children.append(_parse_executable(c))
    pcs = el.find(f"{DTS}PrecedenceConstraints")
    for pc in pcs if pcs is not None else []:
        value = {"0": "success", "1": "failure", "2": "completion"}.get(
            pc.get(f"{DTS}Value") or "0", "success"
        )
        ex.precedence.append(
            Precedence(
                from_ref=pc.get(f"{DTS}From") or "",
                to_ref=pc.get(f"{DTS}To") or "",
                value=value,
                expression=pc.get(f"{DTS}Expression"),
                logical_and=(pc.get(f"{DTS}LogicalAnd") or "True").lower() == "true",
                eval_op=pc.get(f"{DTS}EvalOp") or ("3" if pc.get(f"{DTS}Expression") else "2"),
            )
        )
    ehs = el.find(f"{DTS}EventHandlers")
    for eh in ehs if ehs is not None else []:
        handler = _parse_executable(eh)
        handler.name = eh.get(f"{DTS}EventName") or handler.name
        handler.type = "EventHandler"
        ex.event_handlers.append(handler)
    return ex


TASK_DATA_TAGS = (
    "DataProfilingTaskData",
    "ExecuteProcessData",
    "SendMailTaskData",
    "ScriptProject",
    "ExpressionTask",
)


def _safe_attrs(el: ET.Element) -> dict[str, str]:
    return {_local(k): v for k, v in el.attrib.items() if not SECRET_KEY_RE.search(_local(k))}


def _script_code(project: ET.Element) -> str | None:
    """The main source file of a Script Task project (ScriptMain.cs / .vb)."""
    items = [x for x in project.iter() if _local(x.tag) == "ProjectItem"]
    for x in items:
        name = (x.get("Name") or "").lower()
        if name.rsplit("\\", 1)[-1].startswith("scriptmain.") and (x.text or "").strip():
            return x.text
    return None


def _parse_variables(el: ET.Element) -> list[Variable]:
    out: list[Variable] = []
    vs = el.find(f"{DTS}Variables")
    for v in vs if vs is not None else []:
        if v.get(f"{DTS}Sensitive") == "1":
            continue
        val = v.find(f"{DTS}VariableValue")
        out.append(
            Variable(
                namespace=v.get(f"{DTS}Namespace") or "User",
                name=v.get(f"{DTS}ObjectName") or "",
                data_type=val.get(f"{DTS}DataType") if val is not None else None,
                value=(val.text or "").strip() if val is not None else None,
                expression=v.get(f"{DTS}Expression"),
            )
        )
    return out


def parse_package(path: Path) -> Package:
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as e:
        raise SsisParseError(f"{path.name}: not valid XML ({e})") from e
    if _local(root.tag) != "Executable":
        raise SsisParseError(f"{path.name}: not an SSIS package")
    pkg = Package(
        path=path,
        name=root.get(f"{DTS}ObjectName") or path.stem,
        creator=root.get(f"{DTS}CreatorName"),
        created=root.get(f"{DTS}CreationDate"),
        product_version=root.get(f"{DTS}LastModifiedProductVersion"),
        protection_level=root.get(f"{DTS}ProtectionLevel"),
    )
    cms = root.find(f"{DTS}ConnectionManagers")
    for cm in cms if cms is not None else []:
        pkg.connection_managers.append(_parse_cm(cm))
    pkg.variables = _parse_variables(root)
    pps = root.find(f"{DTS}PackageParameters")
    for pp in pps if pps is not None else []:
        sensitive = pp.get(f"{DTS}Sensitive") in ("1", "True", "true")
        val = pp.find(f"{DTS}Property")
        pkg.parameters.append(
            Parameter(
                scope="Package",
                name=pp.get(f"{DTS}ObjectName") or "",
                data_type=pp.get(f"{DTS}DataType"),
                value=None if sensitive or val is None else (val.text or "").strip(),
                sensitive=sensitive,
            )
        )
    pkg.root = _parse_executable(root)
    dtp = root.find(f"{DTS}DesignTimeProperties")
    if dtp is not None and (dtp.text or "").strip():
        pkg.annotations = _annotations(dtp.text or "")
    return pkg


def _annotations(layout: str) -> dict[str, list[str]]:
    try:
        objects = ET.fromstring(layout.strip())
    except ET.ParseError:
        return {}
    out: dict[str, list[str]] = {}
    for host in objects:
        owner = host.get("design-time-name") or ""
        for el in host.iter():
            if _local(el.tag) == "AnnotationLayout" and el.get("Text"):
                out.setdefault(el.get("ParentId") or owner, []).append(el.get("Text") or "")
    return out


def _parse_params(path: Path) -> list[Parameter]:
    out: list[Parameter] = []
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return out
    for p in root.iter(f"{SSIS}Parameter"):
        props = {x.get(f"{SSIS}Name"): (x.text or "").strip() for x in p.iter(f"{SSIS}Property")}
        sensitive = props.get("Sensitive") == "1"
        out.append(
            Parameter(
                scope="Project",
                name=p.get(f"{SSIS}Name") or "",
                data_type=props.get("DataType"),
                value=None if sensitive else props.get("Value"),
                sensitive=sensitive,
            )
        )
    return out


def _parse_conmgr(path: Path) -> ConnectionManager | None:
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return None
    if _local(root.tag) != "ConnectionManager":
        return None
    return _parse_cm(root)


def _dtproj_packages(path: Path) -> list[Path]:
    base = path.parent
    out: list[Path] = []
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as e:
        raise SsisParseError(f"{path.name}: not valid XML ({e})") from e
    for p in root.iter(f"{SSIS}Package"):
        name = p.get(f"{SSIS}Name")
        if name and (base / name).exists():
            out.append(base / name)
    for el in root.iter():
        if _local(el.tag) in ("FullPath", "Include") and (el.text or "").endswith(".dtsx"):
            cand = base / (el.text or "").replace("\\", "/")
            if cand.exists() and cand not in out:
                out.append(cand)
    if not out:
        out = sorted(p for p in base.glob("*.dtsx") if not is_junk(p))
    return out


def _solution_projects(path: Path) -> list[Path]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    rels = re.findall(r'Path="([^"]+\.dtproj)"', text) + re.findall(r'"([^"]+\.dtproj)"', text)
    out: list[Path] = []
    for r in rels:
        p = path.parent / r.replace("\\", "/")
        if p.exists() and p not in out:
            out.append(p)
    return out


def _walk_files(folder: Path, suffix: str) -> list[Path]:
    out: list[Path] = []
    for p in sorted(folder.rglob(f"*{suffix}")):
        if any(part.lower() in SKIP_DIRS for part in p.relative_to(folder).parts[:-1]):
            continue
        if is_junk(p):
            continue
        out.append(p)
    return out


def load_project(path: Path) -> Project:
    """Load whatever `path` points at: a solution, project, package or folder."""
    path = Path(path)
    if not path.exists():
        raise SsisParseError(f"{path}: not found")
    suffix = path.suffix.lower()
    dtprojs: list[Path] = []
    packages: list[Path] = []
    if path.is_dir():
        dtprojs = _walk_files(path, ".dtproj")
        if not dtprojs:
            packages = _walk_files(path, ".dtsx")
    elif suffix in (".slnx", ".sln"):
        dtprojs = _solution_projects(path)
    elif suffix == ".dtproj":
        dtprojs = [path]
    elif suffix == ".dtsx":
        packages = [path]
    else:
        raise SsisParseError(f"{path.name}: expected .slnx, .sln, .dtproj, .dtsx or a folder")

    project = Project(path=path, name=path.stem if not path.is_dir() else path.name)
    for dp in dtprojs:
        if project.name in (path.stem, path.name) and len(dtprojs) == 1:
            project.name = dp.stem
        for pk in _dtproj_packages(dp):
            if pk not in packages:
                packages.append(pk)
        params = dp.parent / "Project.params"
        if params.exists():
            project.parameters += _parse_params(params)
        for cm_path in sorted(dp.parent.glob("*.conmgr")):
            cm = _parse_conmgr(cm_path)
            if cm:
                project.connection_managers.append(cm)
        try:
            pv = ET.parse(dp).getroot().find("ProductVersion")
            project.product_version = pv.text if pv is not None else None
        except ET.ParseError:
            pass
    if not packages:
        raise SsisParseError(f"{path}: no .dtsx packages found")
    if not dtprojs:
        folder = path if path.is_dir() else path.parent
        params = folder / "Project.params"
        if params.exists():
            project.parameters += _parse_params(params)
        for cm_path in sorted(folder.glob("*.conmgr")):
            cm = _parse_conmgr(cm_path)
            if cm:
                project.connection_managers.append(cm)
    project.packages = [parse_package(p) for p in packages]
    for pkg in project.packages:
        pkg.project_connections = project.connection_managers
        pkg.project_parameters = project.parameters
    return project
