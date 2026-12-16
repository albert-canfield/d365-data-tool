"""Builds small synthetic .dtsx packages shaped like real SSIS 2022 / KingswaySoft ones."""

from __future__ import annotations

from dataclasses import dataclass, field
from xml.sax.saxutils import escape, quoteattr

KWS = "KingswaySoft.IntegrationToolkit"
T_DV_SOURCE = f"{KWS}.DynamicsCrm.DataverseSourceComponent"
T_DV_DEST = f"{KWS}.DynamicsCrm.DataverseDestinationComponent"
T_DERIVED = f"{KWS}.ProductivityPack.PremiumDerivedColumnComponent"
T_EXCEL_DEST = f"{KWS}.ProductivityPack.ExcelDestinationComponent"
T_FF_SOURCE = f"{KWS}.PremiumFilePack.Shared.PremiumFlatFileSourceComponent"
T_FF_DEST = f"{KWS}.PremiumFilePack.Shared.PremiumFlatFileDestinationComponent"
T_LOOKUP = f"{KWS}.PremiumServiceLookup.Shared.PremiumServiceLookupComponent"
T_SCRIPT = "Microsoft.ScriptComponentHost"


def ref(col: OutCol) -> str:
    """An expression reference to a column, as SSIS stores it."""
    return "#{" + col.ref_id + "}"


@dataclass
class OutCol:
    ref_id: str
    name: str
    data_type: str = "wstr"
    props: dict[str, str] = field(default_factory=dict)
    external: str | None = None
    sort_key: int = 0
    length: int | None = None

    def xml(self, port_ref: str) -> str:
        attrs = {
            "refId": self.ref_id,
            "dataType": self.data_type,
            "lineageId": self.ref_id,
            "name": self.name,
        }
        if self.length:
            attrs["length"] = str(self.length)
        if self.sort_key:
            attrs["sortKeyPosition"] = str(self.sort_key)
        if self.external:
            attrs["externalMetadataColumnId"] = f"{port_ref}.ExternalColumns[{self.external}]"
        return _el("outputColumn", attrs, _props(self.props))


@dataclass
class InCol:
    ref_id: str
    upstream: OutCol
    name: str | None = None
    external: str | None = None
    props: dict[str, str] = field(default_factory=dict)

    def xml(self, port_ref: str) -> str:
        attrs = {
            "refId": self.ref_id,
            "cachedDataType": self.upstream.data_type,
            "cachedName": self.upstream.name,
            "lineageId": self.upstream.ref_id,
        }
        if self.name:
            attrs["name"] = self.name
        if self.external:
            attrs["externalMetadataColumnId"] = f"{port_ref}.ExternalColumns[{self.external}]"
        return _el("inputColumn", attrs, _props(self.props))


@dataclass
class In:
    ref_id: str
    name: str
    disposition: str | None = None
    cols: list[InCol] = field(default_factory=list)

    def col(
        self, upstream: OutCol, name: str | None = None, external: str | None = None, **props: str
    ) -> InCol:
        c = InCol(
            f"{self.ref_id}.Columns[{name or upstream.name}]", upstream, name, external, props
        )
        self.cols.append(c)
        return c

    def xml(self) -> str:
        attrs = {"refId": self.ref_id, "name": self.name}
        if self.disposition:
            attrs["errorRowDisposition"] = self.disposition
        ext = sorted({c.external for c in self.cols if c.external})
        body = _el("inputColumns", {}, "".join(c.xml(self.ref_id) for c in self.cols))
        if ext:
            body += _ext(self.ref_id, ext)
        return _el("input", attrs, body)


@dataclass
class Out:
    ref_id: str
    name: str
    sync: In | None = None
    is_error: bool = False
    is_sorted: bool = False
    props: dict[str, str] = field(default_factory=dict)
    cols: list[OutCol] = field(default_factory=list)

    def col(
        self,
        name: str,
        data_type: str = "wstr",
        external: str | None = None,
        sort_key: int = 0,
        **props: str,
    ) -> OutCol:
        c = OutCol(f"{self.ref_id}.Columns[{name}]", name, data_type, props, external, sort_key)
        self.cols.append(c)
        return c

    def xml(self) -> str:
        attrs = {"refId": self.ref_id, "name": self.name}
        if self.sync:
            attrs["synchronousInputId"] = self.sync.ref_id
            attrs["exclusionGroup"] = "1"
        if self.is_error:
            attrs["isErrorOut"] = "true"
        if self.is_sorted:
            attrs["isSorted"] = "true"
        body = _props(self.props)
        body += _el("outputColumns", {}, "".join(c.xml(self.ref_id) for c in self.cols))
        ext = sorted({c.external for c in self.cols if c.external})
        if ext:
            body += _ext(self.ref_id, ext)
        return _el("output", attrs, body)


@dataclass
class Comp:
    ref_id: str
    name: str
    class_id: str
    props: dict[str, str] = field(default_factory=dict)
    arrays: dict[str, list[str]] = field(default_factory=dict)
    conns: dict[str, str] = field(default_factory=dict)
    inputs: list[In] = field(default_factory=list)
    outputs: list[Out] = field(default_factory=list)

    def input(self, name: str = "Input", disposition: str | None = None) -> In:
        i = In(f"{self.ref_id}.Inputs[{name}]", name, disposition)
        self.inputs.append(i)
        return i

    def output(
        self,
        name: str = "Output",
        sync: In | None = None,
        is_error: bool = False,
        is_sorted: bool = False,
        **props: str,
    ) -> Out:
        o = Out(f"{self.ref_id}.Outputs[{name}]", name, sync, is_error, is_sorted, props)
        self.outputs.append(o)
        return o

    def xml(self) -> str:
        props = _props(self.props)
        for k, vals in self.arrays.items():
            items = "".join(
                _el("arrayElement", {"dataType": "System.String"}, escape(v)) for v in vals
            )
            props = props.replace("</properties>", "") if props else "<properties>"
            props += _el(
                "property",
                {"name": k, "isArray": "true"},
                _el("arrayElements", {"arrayElementCount": str(len(vals))}, items),
            )
            props += "</properties>"
        conns = "".join(
            _el(
                "connection",
                {
                    "refId": f"{self.ref_id}.Connections[{n}]",
                    "name": n,
                    "connectionManagerRefId": cm,
                },
            )
            for n, cm in self.conns.items()
        )
        body = props
        if conns:
            body += _el("connections", {}, conns)
        body += _el("inputs", {}, "".join(i.xml() for i in self.inputs))
        body += _el("outputs", {}, "".join(o.xml() for o in self.outputs))
        return _el(
            "component",
            {"refId": self.ref_id, "name": self.name, "componentClassID": self.class_id},
            body,
        )


class Flow:
    def __init__(
        self,
        name: str,
        disabled: bool = False,
        description: str = "Data Flow Task",
        parent: str = "Package",
    ):
        self.name = name
        self.ref_id = f"{parent}\\{name}"
        self.disabled = disabled
        self.description = description
        self.comps: list[Comp] = []
        self.paths: list[tuple[str, str]] = []

    def comp(self, name: str, type_name: str, **props: str) -> Comp:
        managed = type_name.startswith(KWS) or type_name == T_SCRIPT
        class_id = "Microsoft.ManagedComponentHost" if managed else type_name
        if managed:
            props = {"UserComponentTypeName": type_name, **props}
        c = Comp(f"{self.ref_id}\\{name}", name, class_id, dict(props))
        self.comps.append(c)
        return c

    def path(self, out: Out, inp: In) -> None:
        self.paths.append((out.ref_id, inp.ref_id))

    def xml(self) -> str:
        comps = "".join(c.xml() for c in self.comps)
        paths = "".join(
            _el("path", {"refId": f"{self.ref_id}.Paths[{i}]", "startId": a, "endId": b})
            for i, (a, b) in enumerate(self.paths)
        )
        pipeline = _el(
            "pipeline", {"version": "1"}, _el("components", {}, comps) + _el("paths", {}, paths)
        )
        attrs = {
            "DTS:refId": self.ref_id,
            "DTS:CreationName": "Microsoft.Pipeline",
            "DTS:Description": self.description,
            "DTS:ExecutableType": "Microsoft.Pipeline",
            "DTS:ObjectName": self.name,
        }
        if self.disabled:
            attrs["DTS:Disabled"] = "True"
        return _el("DTS:Executable", attrs, _el("DTS:ObjectData", {}, pipeline))


class Package:
    def __init__(self, name: str = "Mini"):
        self.name = name
        self.cms: list[str] = []
        self.vars: list[str] = []
        self.execs: list[str] = []
        self.prec: list[tuple[str, str]] = []
        self.raw_prec: list[str] = []
        self.handlers: list[str] = []
        self.params: list[str] = []

    def file_cm(self, name: str, path: str, dtsid: str) -> str:
        inner = _el(
            "DTS:ConnectionManager", {"DTS:FileUsageType": "1", "DTS:ConnectionString": path}
        )
        self.cms.append(
            _el(
                "DTS:ConnectionManager",
                {
                    "DTS:refId": f"Package.ConnectionManagers[{name}]",
                    "DTS:CreationName": "FILE",
                    "DTS:DTSID": dtsid,
                    "DTS:ObjectName": name,
                },
                _el("DTS:ObjectData", {}, inner),
            )
        )
        return f"Package.ConnectionManagers[{name}]"

    def crm_cm(self, name: str, connection_string: str = "") -> str:
        inner = _el("CrmConnectionManager", {"ConnectionString": connection_string})
        self.cms.append(
            _el(
                "DTS:ConnectionManager",
                {
                    "DTS:refId": f"Package.ConnectionManagers[{name}]",
                    "DTS:CreationName": "DynamicsCRM",
                    "DTS:DTSID": "{00000000-0000-0000-0000-0000000000C1}",
                    "DTS:ObjectName": name,
                },
                _el("DTS:ObjectData", {}, inner),
            )
        )
        return f"Package.ConnectionManagers[{name}]"

    def var(self, name: str, value: str = "", data_type: str = "8") -> None:
        self.vars.append(
            _el(
                "DTS:Variable",
                {"DTS:Namespace": "User", "DTS:ObjectName": name},
                _el("DTS:VariableValue", {"DTS:DataType": data_type}, escape(value)),
            )
        )

    def param(self, name: str, value: str, data_type: str = "3") -> None:
        self.params.append(
            _el(
                "DTS:PackageParameter",
                {"DTS:ObjectName": name, "DTS:DataType": data_type},
                _el("DTS:Property", {"DTS:Name": "ParameterValue"}, escape(value)),
            )
        )

    def cm(self, name: str, creation: str, dtsid: str, connection_string: str, **attrs: str) -> str:
        inner = _el("DTS:ConnectionManager", {"DTS:ConnectionString": connection_string, **attrs})
        self.cms.append(
            _el(
                "DTS:ConnectionManager",
                {
                    "DTS:refId": f"Package.ConnectionManagers[{name}]",
                    "DTS:CreationName": creation,
                    "DTS:DTSID": dtsid,
                    "DTS:ObjectName": name,
                },
                _el("DTS:ObjectData", {}, inner),
            )
        )
        return dtsid

    def add_exec(self, ex: Exec) -> Exec:
        self.execs.append(ex.xml())
        return ex

    def add(self, flow: Flow) -> Flow:
        self.execs.append(flow.xml())
        return flow

    def rename_task(self, name: str, src_dtsid: str, dst_dtsid: str) -> str:
        ref_id = f"Package\\{name}"
        data = _el(
            "FileSystemData",
            {
                "TaskOperationType": "RenameFile",
                "TaskOverwriteDestFile": "True",
                "TaskSourcePath": src_dtsid,
                "TaskDestinationPath": dst_dtsid,
            },
        )
        self.execs.append(
            _el(
                "DTS:Executable",
                {
                    "DTS:refId": ref_id,
                    "DTS:CreationName": "Microsoft.FileSystemTask",
                    "DTS:ExecutableType": "Microsoft.FileSystemTask",
                    "DTS:ObjectName": name,
                },
                _el("DTS:ObjectData", {}, data),
            )
        )
        return ref_id

    def precedence(self, a: str, b: str) -> None:
        self.prec.append((a, b))

    def xml(self) -> str:
        prec = "".join(
            _el(
                "DTS:PrecedenceConstraint",
                {
                    "DTS:refId": f"Package.PrecedenceConstraints[{i}]",
                    "DTS:From": a,
                    "DTS:To": b,
                    "DTS:LogicalAnd": "True",
                    "DTS:ObjectName": f"Constraint {i}",
                },
            )
            for i, (a, b) in enumerate(self.prec)
        )
        body = _el("DTS:Property", {"DTS:Name": "PackageFormatVersion"}, "8")
        body += _el("DTS:ConnectionManagers", {}, "".join(self.cms))
        body += _el("DTS:Variables", {}, "".join(self.vars))
        body += _el("DTS:Executables", {}, "".join(self.execs))
        body += _el("DTS:PrecedenceConstraints", {}, prec + "".join(self.raw_prec))
        if self.handlers:
            body += _el("DTS:EventHandlers", {}, "".join(self.handlers))
        if self.params:
            body = _el("DTS:PackageParameters", {}, "".join(self.params)) + body
        attrs = {
            "xmlns:DTS": "www.microsoft.com/SqlServer/Dts",
            "DTS:refId": "Package",
            "DTS:CreationName": "Microsoft.Package",
            "DTS:CreatorName": "TEST\\someone",
            "DTS:ExecutableType": "Microsoft.Package",
            "DTS:LastModifiedProductVersion": "17.0.1016.0",
            "DTS:ObjectName": self.name,
        }
        return '<?xml version="1.0"?>\n' + _el("DTS:Executable", attrs, body)


class Exec:
    """A control-flow executable (task or container) for hand-built packages."""

    def __init__(
        self,
        name: str,
        kind: str,
        object_data: str = "",
        parent: str = "Package",
        disabled: bool = False,
        **attrs: str,
    ):
        self.name = name
        self.kind = kind
        self.object_data = object_data
        self.parent = parent
        self.disabled = disabled
        self.attrs = attrs
        self.extra = ""  # e.g. a DTS:ForEachEnumerator, before the executables
        self.props: dict[str, str] = {}  # property expressions
        self.vars: list[str] = []
        self.children: list[Exec | Flow] = []
        self.prec: list[str] = []
        self.handlers: list[str] = []

    @property
    def ref_id(self) -> str:
        return f"{self.parent}\\{self.name}"

    def add(self, child: Exec | Flow) -> Exec | Flow:
        self.children.append(child)
        return child

    def xml(self) -> str:
        a = {
            "DTS:refId": self.ref_id,
            "DTS:CreationName": self.kind,
            "DTS:ExecutableType": self.kind,
            "DTS:ObjectName": self.name,
            **{f"DTS:{k}": v for k, v in self.attrs.items()},
        }
        if self.disabled:
            a["DTS:Disabled"] = "True"
        body = "".join(
            _el("DTS:PropertyExpression", {"DTS:Name": k}, escape(v)) for k, v in self.props.items()
        )
        if self.vars:
            body += _el("DTS:Variables", {}, "".join(self.vars))
        body += self.extra
        if self.children:
            body += _el("DTS:Executables", {}, "".join(c.xml() for c in self.children))
        if self.prec:
            body += _el("DTS:PrecedenceConstraints", {}, "".join(self.prec))
        if self.object_data:
            body += _el("DTS:ObjectData", {}, self.object_data)
        if self.handlers:
            body += _el("DTS:EventHandlers", {}, "".join(self.handlers))
        return _el("DTS:Executable", a, body)


def constraint(
    scope: str,
    name: str,
    frm: str,
    to: str,
    value: str = "0",
    expression: str | None = None,
    eval_op: str | None = None,
    logical_and: bool = True,
) -> str:
    """A precedence constraint inside `scope` ("Package" or a container's ref id)."""
    a = {
        "DTS:refId": f"{scope}.PrecedenceConstraints[{name}]",
        "DTS:From": frm,
        "DTS:To": to,
        "DTS:LogicalAnd": "True" if logical_and else "False",
        "DTS:ObjectName": name,
        "DTS:Value": value,
    }
    if expression is not None:
        a["DTS:Expression"] = expression
        a["DTS:EvalOp"] = eval_op or "3"
    elif eval_op:
        a["DTS:EvalOp"] = eval_op
    return _el("DTS:PrecedenceConstraint", a)


def event_handler(owner: str, event: str, *tasks: Exec) -> str:
    """An event handler of `owner`; build its tasks with parent=handler_ref(owner, event)."""
    return _el(
        "DTS:EventHandler",
        {
            "DTS:refId": handler_ref(owner, event),
            "DTS:CreationName": event,
            "DTS:EventName": event,
        },
        _el("DTS:Executables", {}, "".join(t.xml() for t in tasks)),
    )


def handler_ref(owner: str, event: str) -> str:
    return f"{owner}.EventHandlers[{event}]"


def el(tag: str, attrs: dict[str, str], body: str = "") -> str:
    return _el(tag, attrs, body)


def _el(tag: str, attrs: dict[str, str], body: str = "") -> str:
    a = "".join(f" {k}={quoteattr(v)}" for k, v in attrs.items())
    return f"<{tag}{a}>{body}</{tag}>" if body else f"<{tag}{a} />"


def _props(props: dict[str, str]) -> str:
    if not props:
        return ""
    items = "".join(_el("property", {"name": k}, escape(v)) for k, v in props.items())
    return _el("properties", {}, items)


def _ext(port_ref: str, names: list[str]) -> str:
    cols = "".join(
        _el("externalMetadataColumn", {"refId": f"{port_ref}.ExternalColumns[{n}]", "name": n})
        for n in names
    )
    return _el("externalMetadataColumns", {"isUsed": "True"}, cols)
