"""An in-memory SSIS package (control flow, data flows, layout) and its .dtsx XML.

Reference ids follow the SSIS 2012+ convention: `Package\\Flow\\Component`, then
`.Inputs[name]` / `.Outputs[name]` / `.Columns[name]` / `.ExternalColumns[name]`; a
column's lineage id is its output column's reference id. DTSIDs are stable UUIDs derived
from the project name and the object's reference id, so exports are reproducible.
"""

from __future__ import annotations

import re
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

DTS_NS = "www.microsoft.com/SqlServer/Dts"
D = "{" + DTS_NS + "}"
ET.register_namespace("DTS", DTS_NS)

PRODUCT_VERSION = "17.0.1016.0"
KWS = "KingswaySoft Inc.; http://www.kingswaysoft.com; support@kingswaysoft.com"
MS = "Microsoft Corporation; Microsoft SQL Server; (C) Microsoft Corporation; All Rights Reserved; http://www.microsoft.com/sql/support"
TASK_CONTACT = (
    "Performs high-performance data extraction, transformation and loading;Microsoft "
    "Corporation; Microsoft SQL Server; (C) Microsoft Corporation; All Rights Reserved;"
    "http://www.microsoft.com/sql/support/default.asp;1"
)
_NAME_BAD = re.compile(r"[\\/:\[\].=;\"'<>|?*{}\t\r\n]+")


def object_name(text: str, fallback: str = "Component") -> str:
    """A name SSIS accepts for a component, task or connection manager."""
    s = _NAME_BAD.sub(" ", text or "").strip()
    s = re.sub(r"\s+", " ", s)
    return s[:100] or fallback


class Ids:
    """Stable DTSIDs: a UUID5 of the project name and the object's path."""

    def __init__(self, seed: str):
        self.ns = uuid.uuid5(uuid.NAMESPACE_URL, "d365tool-ssis:" + seed)

    def guid(self, key: str, upper: bool = True) -> str:
        g = str(uuid.uuid5(self.ns, key))
        return "{" + (g.upper() if upper else g) + "}"


# Data flow model


@dataclass
class Prop:
    name: str
    value: str | None
    attrs: dict[str, str] = field(default_factory=dict)
    array: list[str] | None = None


def prop(name: str, value: Any, data_type: str = "System.String", **attrs: str) -> Prop:
    if isinstance(value, bool):
        value = "true" if value else "false"
        data_type = "System.Boolean" if data_type == "System.String" else data_type
    elif isinstance(value, int):
        value = str(value)
        data_type = "System.Int32" if data_type == "System.String" else data_type
    a = {"dataType": data_type, **{k: v for k, v in attrs.items() if v is not None}}
    return Prop(name, None if value in (None, "") else str(value), a)


@dataclass
class OutCol:
    name: str
    dtype: str = "wstr"
    attrs: dict[str, str] = field(default_factory=dict)  # length, precision, scale, ...
    props: list[Prop] = field(default_factory=list)
    external: str | None = None
    sort_key: int = 0
    special: int = 0
    kind: str = "any"
    ref_id: str = ""

    @property
    def lineage(self) -> str:
        return self.ref_id


@dataclass
class InCol:
    upstream: OutCol
    name: str | None = None  # SSIS only stores a name when it differs (script inputs)
    external: str | None = None
    usage: str | None = None  # readWrite for in-place derived columns
    props: list[Prop] = field(default_factory=list)
    ref_id: str = ""


@dataclass
class ExtCol:
    name: str
    dtype: str = "wstr"
    attrs: dict[str, str] = field(default_factory=dict)
    props: list[Prop] = field(default_factory=list)


@dataclass
class Port:
    name: str
    is_input: bool
    attrs: dict[str, str] = field(default_factory=dict)
    props: list[Prop] = field(default_factory=list)
    out_cols: list[OutCol] = field(default_factory=list)
    in_cols: list[InCol] = field(default_factory=list)
    externals: list[ExtCol] = field(default_factory=list)
    sync: Port | None = None
    is_error: bool = False
    is_sorted: bool = False
    exclusive: bool = True  # synchronous outputs in one exclusion group (not Multicast)
    ref_id: str = ""
    owner: Component | None = None

    def col(self, name: str, dtype: str = "wstr", **kw: Any) -> OutCol:
        c = OutCol(name, dtype, **kw)
        self.out_cols.append(c)
        if self.owner is not None and self.owner.flow is not None:
            self.owner.flow.assign(self.owner)
        return c

    def use(self, upstream: OutCol, **kw: Any) -> InCol:
        for c in self.in_cols:
            if c.upstream is upstream and not kw:
                return c
        c = InCol(upstream, **kw)
        self.in_cols.append(c)
        if self.owner is not None and self.owner.flow is not None:
            self.owner.flow.assign(self.owner)
        return c


@dataclass
class Component:
    name: str
    class_id: str
    user_type: str | None = None
    description: str = ""
    contact: str = ""
    version: str | None = None
    uses_dispositions: bool = True
    props: list[Prop] = field(default_factory=list)
    connections: list[tuple[str, str, str]] = field(default_factory=list)  # name, cm ref, cm id
    inputs: list[Port] = field(default_factory=list)
    outputs: list[Port] = field(default_factory=list)
    ref_id: str = ""
    flow: DataFlow | None = None

    def input(self, name: str, **attrs: str) -> Port:
        p = Port(name, True, attrs=dict(attrs), owner=self)
        self.inputs.append(p)
        return p

    def output(
        self,
        name: str,
        sync: Port | None = None,
        is_error: bool = False,
        is_sorted: bool = False,
        **attrs: str,
    ) -> Port:
        p = Port(name, False, attrs=dict(attrs), sync=sync, is_error=is_error, is_sorted=is_sorted)
        p.owner = self
        self.outputs.append(p)
        return p

    def error_output(self, sync: Port, name: str = "Error Output", message: bool = False) -> Port:
        e = self.output(name, sync=sync, is_error=True)
        e.col("ErrorCode", "i4", special=1)
        e.col("ErrorColumn", "i4", special=2)
        if message:
            e.col("ErrorMessage", "wstr", attrs={"length": "2048"})
        return e


@dataclass
class Path:
    start: Port
    end: Port
    name: str = ""


@dataclass
class Annotation:
    text: str
    key: str


class DataFlow:
    def __init__(self, name: str, ref_id: str, description: str = "Data Flow Task"):
        self.name = name
        self.ref_id = ref_id
        self.description = description
        self.disabled = False
        self.components: list[Component] = []
        self.paths: list[Path] = []
        self.annotations: list[Annotation] = []
        self._names: set[str] = set()

    def unique(self, base: str) -> str:
        base = object_name(base)
        name, i = base, 1
        while name.lower() in self._names:
            name = f"{base} {i}"
            i += 1
        self._names.add(name.lower())
        return name

    def add(self, c: Component) -> Component:
        c.name = self.unique(c.name)
        c.flow = self
        self.components.append(c)
        self.assign(c)
        return c

    def assign(self, c: Component) -> None:
        """(Re)compute the reference ids of a component's ports and columns."""
        c.ref_id = f"{self.ref_id}\\{c.name}"
        for p in c.inputs:
            p.ref_id = f"{c.ref_id}.Inputs[{p.name}]"
            used: set[str] = set()
            for col in p.in_cols:
                nm = col.name or col.upstream.name
                key, i = nm, 1
                while key.lower() in used:
                    key = f"{nm} ({i})"
                    i += 1
                used.add(key.lower())
                col.ref_id = f"{p.ref_id}.Columns[{key}]"
        for p in c.outputs:
            p.ref_id = f"{c.ref_id}.Outputs[{p.name}]"
            for col in p.out_cols:
                col.ref_id = f"{p.ref_id}.Columns[{col.name}]"

    def connect(self, start: Port, end: Port) -> None:
        if any(p.start is start for p in self.paths):
            raise ValueError(f"{start.ref_id} is already connected")
        names = {p.name.lower() for p in self.paths}
        base = start.name
        name, i = base, 1
        while name.lower() in names:
            name = f"{base}{i}"
            i += 1
        self.paths.append(Path(start, end, name))

    def annotate(self, text: str) -> None:
        self.annotations.append(Annotation(text, f"{self.ref_id}#note{len(self.annotations)}"))


# Control flow model


@dataclass
class ConnectionManager:
    name: str
    creation_name: str
    dtsid: str
    connection_string: str = ""
    file_usage: int | None = None
    crm: bool = False
    project: bool = False  # lives in a .conmgr file

    @property
    def ref_id(self) -> str:
        scope = "Project" if self.project else "Package"
        return f"{scope}.ConnectionManagers[{self.name}]"

    @property
    def component_id(self) -> str:
        """The `connectionManagerID` a component stores for this connection."""
        return f"{self.dtsid}:external" if self.project else self.ref_id


@dataclass
class Task:
    name: str
    kind: str  # pipeline | filesystem | execpackage
    flow: DataFlow | None = None
    data: dict[str, str] = field(default_factory=dict)
    description: str = ""
    disabled: bool = False

    @property
    def ref_id(self) -> str:
        return f"Package\\{self.name}"


@dataclass
class Constraint:
    start: Task
    end: Task


class Package:
    def __init__(self, name: str, ids: Ids):
        self.name = object_name(name, "Package")
        self.ids = ids
        self.dtsid = ids.guid(f"package:{self.name}")
        self.version_guid = ids.guid(f"package-version:{self.name}")
        self.connections: list[ConnectionManager] = []
        self.tasks: list[Task] = []
        self.constraints: list[Constraint] = []
        self.description = ""
        self._names: set[str] = set()
        # User variables (row counts write to these): name -> integer value.
        self.variables: dict[str, int] = {}

    def unique(self, base: str) -> str:
        base = object_name(base, "Task")
        name, i = base, 1
        while name.lower() in self._names:
            name = f"{base} {i}"
            i += 1
        self._names.add(name.lower())
        return name

    def data_flow(self, name: str, description: str = "") -> DataFlow:
        n = self.unique(name)
        flow = DataFlow(n, f"Package\\{n}", description or "Data Flow Task")
        self.tasks.append(Task(n, "pipeline", flow=flow, description=flow.description))
        return flow

    def task(self, name: str, kind: str, data: dict[str, str], description: str) -> Task:
        t = Task(self.unique(name), kind, data=data, description=description)
        self.tasks.append(t)
        return t

    def task_of(self, flow: DataFlow) -> Task:
        return next(t for t in self.tasks if t.flow is flow)

    def file_connection(self, path: str, usage: int) -> ConnectionManager:
        for cm in self.connections:
            if cm.creation_name == "FILE" and cm.connection_string.lower() == path.lower():
                if usage == 1:
                    cm.file_usage = 1
                return cm
        names = {c.name.lower() for c in self.connections}
        base = object_name(path.replace("\\", "/").rsplit("/", 1)[-1], "File")
        name, i = base, 1
        while name.lower() in names:
            name = f"{base} {i}"
            i += 1
        cm = ConnectionManager(
            name, "FILE", self.ids.guid(f"cm:{self.name}:{name}"), path, file_usage=usage
        )
        self.connections.append(cm)
        return cm

    # XML

    def to_xml(self, created: str, creator: str) -> str:
        root = ET.Element(
            D + "Executable",
            _dts(
                refId="Package",
                CreationDate=created,
                CreationName="Microsoft.Package",
                CreatorComputerName="",
                CreatorName=creator,
                Description=self.description or None,
                DTSID=self.dtsid,
                ExecutableType="Microsoft.Package",
                LastModifiedProductVersion=PRODUCT_VERSION,
                LocaleID="1033",
                ObjectName=self.name,
                PackageType="5",
                ProtectionLevel="0",
                VersionBuild="1",
                VersionGUID=self.version_guid,
            ),
        )
        p = ET.SubElement(root, D + "Property", _dts(Name="PackageFormatVersion"))
        p.text = "8"
        cms = ET.SubElement(root, D + "ConnectionManagers")
        for cm in self.connections:
            if cm.project:
                continue
            el = ET.SubElement(
                cms,
                D + "ConnectionManager",
                _dts(
                    refId=cm.ref_id,
                    CreationName=cm.creation_name,
                    DTSID=cm.dtsid,
                    ObjectName=cm.name,
                ),
            )
            od = ET.SubElement(el, D + "ObjectData")
            attrs = _dts(ConnectionString=cm.connection_string)
            if cm.file_usage:
                attrs = _dts(
                    FileUsageType=str(cm.file_usage), ConnectionString=cm.connection_string
                )
            ET.SubElement(od, D + "ConnectionManager", attrs)
        vs = ET.SubElement(root, D + "Variables")
        for vname, value in self.variables.items():
            v = ET.SubElement(
                vs,
                D + "Variable",
                _dts(
                    CreationName="",
                    DTSID=self.ids.guid(f"variable:{self.name}:{vname}"),
                    IncludeInDebugDump="6789",
                    Namespace="User",
                    ObjectName=vname,
                ),
            )
            val = ET.SubElement(v, D + "VariableValue", _dts(DataType="3"))
            val.text = str(value)
        execs = ET.SubElement(root, D + "Executables")
        for t in self.tasks:
            execs.append(self._task_xml(t))
        pcs = ET.SubElement(root, D + "PrecedenceConstraints")
        for i, c in enumerate(self.constraints):
            name = "Constraint" if i == 0 else f"Constraint {i}"
            ET.SubElement(
                pcs,
                D + "PrecedenceConstraint",
                _dts(
                    refId=f"Package.PrecedenceConstraints[{name}]",
                    CreationName="",
                    DTSID=self.ids.guid(f"pc:{self.name}:{name}"),
                    From=c.start.ref_id,
                    LogicalAnd="True",
                    ObjectName=name,
                    To=c.end.ref_id,
                ),
            )
        dtp = ET.SubElement(root, D + "DesignTimeProperties")
        dtp.text = "@@LAYOUT@@"
        ET.indent(root, space="  ")
        text = ET.tostring(root, encoding="unicode")
        from d365tool.exporters.ssis.layout import package_layout

        return '<?xml version="1.0"?>\n' + text.replace(
            "@@LAYOUT@@", "<![CDATA[" + package_layout(self) + "]]>"
        )

    def _task_xml(self, t: Task) -> ET.Element:
        if t.kind == "pipeline":
            creation, contact = "Microsoft.Pipeline", TASK_CONTACT
        elif t.kind == "filesystem":
            creation, contact = "Microsoft.FileSystemTask", None
        else:
            creation, contact = "Microsoft.ExecutePackageTask", None
        el = ET.Element(
            D + "Executable",
            _dts(
                refId=t.ref_id,
                CreationName=creation,
                Description=t.description or None,
                Disabled="True" if t.disabled else None,
                DTSID=self.ids.guid(f"task:{self.name}:{t.name}"),
                ExecutableType=creation,
                LocaleID="-1",
                ObjectName=t.name,
                TaskContact=contact,
            ),
        )
        ET.SubElement(el, D + "Variables")
        od = ET.SubElement(el, D + "ObjectData")
        if t.kind == "pipeline":
            assert t.flow is not None
            od.append(_pipeline_xml(t.flow))
        elif t.kind == "filesystem":
            ET.SubElement(od, "FileSystemData", t.data)
        else:
            ep = ET.SubElement(od, "ExecutePackageTask")
            for k in ("UseProjectReference", "PackageName"):
                ET.SubElement(ep, k).text = t.data.get(k, "")
        return el


def _dts(**attrs: str | None) -> dict[str, str]:
    return {D + k: v for k, v in attrs.items() if v is not None}


def _props_xml(parent: ET.Element, props: list[Prop]) -> None:
    if not props:
        return
    el = ET.SubElement(parent, "properties")
    for p in props:
        attrs = dict(p.attrs)
        attrs["name"] = p.name
        pe = ET.SubElement(el, "property", attrs)
        if p.array is not None:
            pe.set("isArray", "true")
            arr = ET.SubElement(pe, "arrayElements", {"arrayElementCount": str(len(p.array))})
            for v in p.array:
                ET.SubElement(arr, "arrayElement", {"dataType": "System.String"}).text = v
        elif p.value is not None:
            pe.text = p.value


def _ext_xml(parent: ET.Element, port: Port) -> None:
    if not port.externals:
        ET.SubElement(parent, "externalMetadataColumns")
        return
    el = ET.SubElement(parent, "externalMetadataColumns", {"isUsed": "True"})
    for x in port.externals:
        attrs = {
            "refId": f"{port.ref_id}.ExternalColumns[{x.name}]",
            "dataType": x.dtype,
            **x.attrs,
            "name": x.name,
        }
        xe = ET.SubElement(el, "externalMetadataColumn", attrs)
        _props_xml(xe, x.props)


def _pipeline_xml(flow: DataFlow) -> ET.Element:
    pl = ET.Element("pipeline", {"version": "1"})
    comps = ET.SubElement(pl, "components")
    for c in flow.components:
        flow.assign(c)
    for c in flow.components:
        attrs = {
            "refId": c.ref_id,
            "componentClassID": c.class_id,
            "contactInfo": c.contact,
            "description": c.description,
            "name": c.name,
        }
        if c.uses_dispositions:
            attrs["usesDispositions"] = "true"
        if c.version:
            attrs["version"] = c.version
        ce = ET.SubElement(comps, "component", attrs)
        props = list(c.props)
        if c.user_type:
            props.append(Prop("UserComponentTypeName", c.user_type, {"dataType": "System.String"}))
        _props_xml(ce, props)
        if c.connections:
            conns = ET.SubElement(ce, "connections")
            for name, cm_ref, cm_id in c.connections:
                ET.SubElement(
                    conns,
                    "connection",
                    {
                        "refId": f"{c.ref_id}.Connections[{name}]",
                        "connectionManagerID": cm_id,
                        "connectionManagerRefId": cm_ref,
                        "name": name,
                    },
                )
        if c.inputs:
            ins = ET.SubElement(ce, "inputs")
            for p in c.inputs:
                pe = ET.SubElement(ins, "input", {"refId": p.ref_id, **p.attrs, "name": p.name})
                _props_xml(pe, p.props)
                if p.in_cols:
                    cols = ET.SubElement(pe, "inputColumns")
                    for col in p.in_cols:
                        u = col.upstream
                        a = {"refId": col.ref_id, "cachedDataType": u.dtype}
                        for k in ("length", "precision", "scale", "codePage"):
                            if k in u.attrs:
                                key = "cachedCodepage" if k == "codePage" else "cached" + k.title()
                                a[key] = u.attrs[k]
                        a["cachedName"] = u.name
                        if u.sort_key:
                            a["cachedSortKeyPosition"] = str(u.sort_key)
                        if col.external:
                            a["externalMetadataColumnId"] = (
                                f"{p.ref_id}.ExternalColumns[{col.external}]"
                            )
                        a["lineageId"] = u.lineage
                        if col.name:
                            a["name"] = col.name
                        if col.usage:
                            a["usageType"] = col.usage
                        cel = ET.SubElement(cols, "inputColumn", a)
                        _props_xml(cel, col.props)
                _ext_xml(pe, p)
        if c.outputs:
            outs = ET.SubElement(ce, "outputs")
            for p in c.outputs:
                a = {"refId": p.ref_id}
                if p.sync is not None and p.exclusive:
                    a["exclusionGroup"] = "1"
                if p.is_error:
                    a["isErrorOut"] = "true"
                if p.is_sorted:
                    a["isSorted"] = "true"
                a.update(p.attrs)
                a["name"] = p.name
                if p.sync is not None:
                    a["synchronousInputId"] = p.sync.ref_id
                pe = ET.SubElement(outs, "output", a)
                _props_xml(pe, p.props)
                if p.out_cols:
                    cols = ET.SubElement(pe, "outputColumns")
                    for col in p.out_cols:
                        oa = {"refId": col.ref_id, "dataType": col.dtype, **col.attrs}
                        if col.external:
                            oa["externalMetadataColumnId"] = (
                                f"{p.ref_id}.ExternalColumns[{col.external}]"
                            )
                        oa["lineageId"] = col.lineage
                        oa["name"] = col.name
                        if col.sort_key:
                            oa["sortKeyPosition"] = str(col.sort_key)
                        if col.special:
                            oa["specialFlags"] = str(col.special)
                        cel = ET.SubElement(cols, "outputColumn", oa)
                        _props_xml(cel, col.props)
                _ext_xml(pe, p)
    paths = ET.SubElement(pl, "paths")
    for p in flow.paths:
        ET.SubElement(
            paths,
            "path",
            {
                "refId": f"{flow.ref_id}.Paths[{p.name}]",
                "endId": p.end.ref_id,
                "name": p.name,
                "startId": p.start.ref_id,
            },
        )
    return pl
