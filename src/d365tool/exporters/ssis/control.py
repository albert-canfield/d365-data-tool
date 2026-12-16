"""Export a flow (`flow:`) as an SSIS package: its control flow.

Sequence, parallel, for and foreach (files, items, range) become containers; job tasks
Execute Package Tasks that run the job's package; sql, process, mail, file and set tasks
their SSIS tasks; `after:` precedence constraints (with expressions); `if` a sequence
whose branches hang off precedence constraints with the condition and its negation;
`on_error` / `on_finish` OnError / OnPostExecute event handlers. Anything else becomes an
empty Sequence Container whose description says what to build, listed in the export
report. The package has no designer layout: the designer arranges it on first open.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from d365tool.exporters.ssis.dtsx import (
    PRODUCT_VERSION,
    ConnectionManager,
    D,
    Ids,
    Package,
    _dts,
    object_name,
)
from d365tool.exporters.ssis.expressions import ssis_string
from d365tool.exporters.ssis.flow import Item, windows_path
from d365tool.importers.ssis.expressions import Untranslatable, tokenize
from d365tool.jobs.flow_expr import TEMPLATE_RE
from d365tool.jobs.flow_models import (
    FileTask,
    Flow,
    ForeachTask,
    ForTask,
    IfTask,
    JobTask,
    MailTask,
    ParallelTask,
    ProcessTask,
    SequenceTask,
    SetTask,
    SqlTask,
    TaskBase,
)
from d365tool.jobs.flow_validate import dependencies

SQL_NS = "www.microsoft.com/sqlserver/dts/tasks/sqltask"
MAIL_NS = "www.microsoft.com/sqlserver/dts/tasks/sendmailtask"
ET.register_namespace("SQLTask", SQL_NS)
ET.register_namespace("SendMailTask", MAIL_NS)
SQL = "{" + SQL_NS + "}"
MAIL = "{" + MAIL_NS + "}"

SEQUENCE = "STOCK:SEQUENCE"
SYSTEM_REFS = {
    "flow_name": "System::PackageName",
    "error_message": "System::ErrorDescription",
    "error_task": "System::SourceName",
    "run_id": "System::ExecutionInstanceGUID",
}
# SSIS expression functions a flow expression may use as they are.
SSIS_FUNCS = frozenset(
    """ABS CEILING CODEPOINT DATEADD DATEDIFF DATEPART DAY EXP FINDSTRING FLOOR GETDATE
    GETUTCDATE HEX ISNULL LEFT LEN LN LOG LOWER LTRIM MONTH NULL POWER REPLACE REPLACENULL
    REPLICATE REVERSE RIGHT ROUND RTRIM SIGN SQRT SQUARE SUBSTRING TOKEN TOKENCOUNT TRIM
    UPPER YEAR""".split()
)
VAR_TYPES = {"str": "8", "int": "3", "float": "5", "bool": "11", "date": "7", "datetime": "7"}
ITEM_TYPES = {bool: "3", int: "9", float: "14", str: "18"}
SQL_PARAM_TYPES = {"int": "3", "float": "5", "bool": "11", "date": "7", "datetime": "7"}
FILE_OPS = {
    "copy": "CopyFile",
    "move": "MoveFile",
    "rename": "RenameFile",
    "delete": "DeleteFile",
    "mkdir": "CreateDirectory",
}
EMPTY_OBJECT = (
    '<SOAP-ENV:Envelope xmlns:clr="http://schemas.microsoft.com/soap/encoding/clr/1.0" '
    'SOAP-ENV:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" '
    'xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/"><SOAP-ENV:Body>'
    '<xsd:anyType id="ref-1" xmlns:xsd="http://www.w3.org/2001/XMLSchema"></xsd:anyType>'
    "</SOAP-ENV:Body></SOAP-ENV:Envelope>"
)


PLACEHOLDER_NOTES = {
    "script": "port the Python script to a Script Task",
    "http": "use a Script Task or the Web Service Task",
    "wait": "no Wait task in SSIS: use WAITFOR DELAY in an Execute SQL Task or a Script Task",
    "fail": "fail with a Script Task (Dts.TaskResult = Failure)",
    "succeed": "end the package with a Script Task or precedence constraints",
}


class NotMappable(Exception):
    pass


def expression_to_ssis(text: str, ref: Callable[[str], str]) -> str:
    """A flow expression as an SSIS expression; `ref` maps a variable name to `@[ns::x]`."""
    try:
        toks = tokenize(text, job=True)
    except Untranslatable as e:
        raise NotMappable(str(e)) from None
    out: list[tuple[str, bool]] = []  # (text, glued to the previous token)
    for i, t in enumerate(toks):
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        call = nxt is not None and nxt.kind == "op" and nxt.text == "("
        glue = bool(out) and (out[-1][0] in ("(", "!") or t.text in (")", ","))
        if t.kind == "var":
            out.append((ref(t.text), glue))
        elif t.kind == "str":
            out.append((ssis_string(t.text), glue))
        elif t.kind == "num":
            out.append((t.text, glue))
        elif t.kind == "ident":
            up = t.text.upper()
            if call and up not in SSIS_FUNCS:
                raise NotMappable(f"function {t.text} has no SSIS equivalent")
            if not call and up not in ("TRUE", "FALSE") and not up.startswith("DT_"):
                raise NotMappable(f"'{t.text}' is not a variable")
            out.append((up, glue))
        elif t.kind == "op" and t.text == "NOT":
            if not call:
                raise NotMappable("NOT without parentheses")
            out.append(("!", glue))
        elif t.kind == "op":
            prev_call = bool(out) and t.text == "(" and re.fullmatch(r"[A-Z_]+", out[-1][0])
            out.append((t.text, glue or bool(prev_call)))
        else:
            raise NotMappable(f"unexpected '{t.text}'")
    text_out = ""
    for s, glue in out:
        text_out += s if glue or not text_out else " " + s
    return text_out


@dataclass
class _Con:
    start: _Node
    end: _Node
    on: str = "success"
    expression: str | None = None
    logical_and: bool = True


@dataclass
class _Node:
    name: str
    creation: str
    ref_id: str
    description: str = ""
    disabled: bool = False
    attrs: dict[str, str] = field(default_factory=dict)
    props: dict[str, str] = field(default_factory=dict)
    data: ET.Element | None = None
    extra: list[ET.Element] = field(default_factory=list)
    children: list[_Node] = field(default_factory=list)
    constraints: list[_Con] = field(default_factory=list)
    handlers: list[tuple[str, list[_Node], list[_Con]]] = field(default_factory=list)
    container: bool = False


class FlowPackage(Package):
    """A package holding one flow's control flow (no data flows of its own)."""

    def __init__(self, name: str, ids: Ids):
        super().__init__(name, ids)
        self.nodes: list[_Node] = []
        self.root_constraints: list[_Con] = []
        self.handlers: list[tuple[str, list[_Node], list[_Con]]] = []
        # name -> (DataType, value text, expression or None)
        self.typed_vars: dict[str, tuple[str, str, str | None]] = {}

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
        ET.SubElement(root, D + "Property", _dts(Name="PackageFormatVersion")).text = "8"
        cms = ET.SubElement(root, D + "ConnectionManagers")
        for cm in self.connections:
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
            if cm.creation_name == "SMTP":
                ET.SubElement(
                    od, "SmtpConnectionManager", {"ConnectionString": cm.connection_string}
                )
            else:
                ET.SubElement(od, D + "ConnectionManager", attrs)
        vs = ET.SubElement(root, D + "Variables")
        for name, (dtype, value, expression) in self.typed_vars.items():
            v = ET.SubElement(
                vs,
                D + "Variable",
                _dts(
                    CreationName="",
                    DTSID=self.ids.guid(f"variable:{self.name}:{name}"),
                    EvaluateAsExpression="True" if expression else None,
                    Expression=expression,
                    IncludeInDebugDump="2345",
                    Namespace="User",
                    ObjectName=name,
                ),
            )
            if dtype == "13":
                val = ET.SubElement(
                    v, D + "VariableValue", _dts(DataSubType="ManagedSerializable", DataType="13")
                )
                val.append(ET.fromstring(EMPTY_OBJECT))
            else:
                ET.SubElement(v, D + "VariableValue", _dts(DataType=dtype)).text = value
        self._body(root, self.nodes, self.root_constraints, "Package")
        self._handlers(root, self.handlers, "Package")
        ET.indent(root, space="  ")
        return '<?xml version="1.0"?>\n' + ET.tostring(root, encoding="unicode")

    def _body(self, parent: ET.Element, nodes: list[_Node], cons: list[_Con], scope: str) -> None:
        execs = ET.SubElement(parent, D + "Executables")
        for n in nodes:
            execs.append(self._node(n))
        pcs = ET.SubElement(parent, D + "PrecedenceConstraints")
        for i, c in enumerate(cons):
            name = "Constraint" if i == 0 else f"Constraint {i}"
            ET.SubElement(
                pcs,
                D + "PrecedenceConstraint",
                _dts(
                    refId=f"{scope}.PrecedenceConstraints[{name}]",
                    CreationName="",
                    DTSID=self.ids.guid(f"pc:{self.name}:{scope}:{name}"),
                    EvalOp="3" if c.expression else None,
                    Expression=c.expression,
                    From=c.start.ref_id,
                    LogicalAnd="True" if c.logical_and else "False",
                    ObjectName=name,
                    To=c.end.ref_id,
                    Value={"success": None, "failure": "1", "completion": "2"}[c.on],
                ),
            )

    def _handlers(
        self, parent: ET.Element, handlers: list[tuple[str, list[_Node], list[_Con]]], ref: str
    ) -> None:
        if not handlers:
            return
        ehs = ET.SubElement(parent, D + "EventHandlers")
        for event, nodes, cons in handlers:
            href = f"{ref}.EventHandlers[{event}]"
            eh = ET.SubElement(
                ehs,
                D + "EventHandler",
                _dts(
                    refId=href,
                    CreationName=event,
                    DTSID=self.ids.guid(f"handler:{self.name}:{href}"),
                    EventID="0",
                    EventName=event,
                    LocaleID="-1",
                ),
            )
            ET.SubElement(eh, D + "Variables")
            self._body(eh, nodes, cons, href)

    def _node(self, n: _Node) -> ET.Element:
        el = ET.Element(
            D + "Executable",
            _dts(
                refId=n.ref_id,
                CreationName=n.creation,
                Description=n.description or None,
                Disabled="True" if n.disabled else None,
                DTSID=self.ids.guid(f"task:{self.name}:{n.ref_id}"),
                ExecutableType=n.creation,
                LocaleID="-1",
                ObjectName=n.name,
                **n.attrs,
            ),
        )
        ET.SubElement(el, D + "Variables")
        for k, v in n.props.items():
            ET.SubElement(el, D + "PropertyExpression", _dts(Name=k)).text = v
        for x in n.extra:
            el.append(x)
        if n.container:
            self._body(el, n.children, n.constraints, n.ref_id)
        if n.data is not None:
            ET.SubElement(el, D + "ObjectData").append(n.data)
        self._handlers(el, n.handlers, n.ref_id)
        return el


@dataclass
class FlowExport:
    package: FlowPackage
    items: list[Item]
    warnings: list[str]
    params: dict[str, Any]


class _Exporter:
    def __init__(
        self,
        flow: Flow,
        flow_dir: Path | None,
        pkg: FlowPackage,
        job_packages: Callable[[JobTask, Path | None], str | None],
        file_root: str,
    ):
        self.flow = flow
        self.dir = flow_dir
        self.pkg = pkg
        self.job_packages = job_packages
        self.root = file_root
        self.items: list[Item] = []
        self.warnings: list[str] = []
        self.var_types: dict[str, str] = {k: s.type for k, s in flow.vars.items()}
        self.cms: dict[tuple[str, str], str] = {}

    def item(self, path: str, construct: str, ssis: str, status: str, note: str = "") -> None:
        self.items.append(Item(self.flow.flow, f"{path} ({construct})", ssis, status, note))

    # Variables and expressions

    def declare(self) -> None:
        for name, spec in self.flow.vars.items():
            self.pkg.typed_vars[name] = (*_var_value(spec.type, spec.default), None)
        for _, t in _walk(self.flow):
            if isinstance(t, ForeachTask) and t.as_ not in self.pkg.typed_vars:
                typ = "str" if t.over.files is not None else "any"
                self.var_types[t.as_] = typ
                self.pkg.typed_vars[t.as_] = (*_var_value(typ, None), None)

    def ref(self, name: str) -> str:
        if "::" in name:
            return f"@[{name}]"
        if name in self.flow.params:
            return f"@[$Project::{name}]"
        if name in self.var_types:
            return f"@[User::{name}]"
        if name in SYSTEM_REFS:
            return f"@[{SYSTEM_REFS[name]}]"
        raise NotMappable(f"no variable {name}")

    def var_name(self, name: str) -> str:
        return self.ref(name)[2:-1]

    def expr(self, text: str) -> str:
        return expression_to_ssis(text, self.ref)

    def template(self, text: str) -> tuple[str, str | None]:
        """(literal text, SSIS expression or None when the text has no placeholders)."""
        parts: list[str] = []
        literal: list[str] = []
        buf = ""
        pos = 0
        has_var = False
        for m in TEMPLATE_RE.finditer(text):
            buf += text[pos : m.start()]
            pos = m.end()
            if m.group(0) in ("{{", "}}"):
                buf += m.group(0)[0]
                continue
            if m.group(2):
                raise NotMappable(f"{m.group(0)}: fields of a value")
            if buf:
                parts.append(ssis_string(buf))
                literal.append(buf)
                buf = ""
            ref = self.ref(m.group(1))
            typ = self.var_types.get(m.group(1), "str")
            if m.group(1) in self.flow.params:
                typ = self.flow.params[m.group(1)].type
            if typ in ("list", "any") and m.group(1) not in SYSTEM_REFS:
                raise NotMappable(f"{{{m.group(1)}}} is not a text value")
            parts.append(ref if typ == "str" else f"(DT_WSTR, 4000){ref}")
            literal.append(m.group(0))
            has_var = True
        buf += text[pos:]
        if buf:
            parts.append(ssis_string(buf))
            literal.append(buf)
        if not has_var:
            return "".join(literal), None
        return "", " + ".join(parts)

    def text_prop(self, n: _Node, prop: str, text: str) -> str:
        """Literal value for a property; a template becomes a property expression."""
        lit, ex = self.template(text)
        if ex:
            n.props[prop] = ex
        return lit

    # Connections

    def connection(self, name: str, kind: str) -> str:
        key = (kind, name)
        if key not in self.cms:
            cm_name = object_name(name, "Connection")
            cs = {
                "OLEDB": "Data Source=;Initial Catalog=;Provider=MSOLEDBSQL19.1;"
                "Integrated Security=SSPI;Auto Translate=False;",
                "SMTP": "SmtpServer=;UseWindowsAuthentication=False;EnableSsl=False;",
            }[kind]
            cm = ConnectionManager(
                cm_name, kind, self.pkg.ids.guid(f"cm:{self.pkg.name}:{name}"), cs
            )
            self.pkg.connections.append(cm)
            self.cms[key] = cm.dtsid
        return self.cms[key]

    # Tasks

    def build(self) -> None:
        self.declare()
        self.pkg.description = self.flow.description or ""
        nodes, cons = self.tasks(self.flow.tasks, "Package", "")
        self.pkg.nodes, self.pkg.root_constraints = nodes, cons
        self.pkg.handlers = self.handlers(self.flow, "Package", "")
        for t in self.flow.todo:
            self.warnings.append(f"{self.flow.flow}: TODO {t.component}: {t.reason}")

    def tasks(self, tasks: list[Any], scope: str, path: str) -> tuple[list[_Node], list[_Con]]:
        nodes: dict[str, _Node] = {}
        used: set[str] = set()
        for t in tasks:
            nodes[t.name] = self.task(t, scope, f"{path}{t.name}", used)
        cons: list[_Con] = []
        deps = dependencies(tasks)
        for t in tasks:
            for pred, on, when in deps[t.name]:
                if pred not in nodes:
                    continue
                expression = None
                if when:
                    try:
                        expression = self.expr(when)
                    except NotMappable as e:
                        self.item(
                            f"{path}{t.name}",
                            f"when {when}",
                            "precedence constraint",
                            "placeholder",
                            f"condition not exported ({e})",
                        )
                cons.append(_Con(nodes[pred], nodes[t.name], on, expression, t.after_mode == "all"))
        return list(nodes.values()), cons

    def handlers(self, t: Any, ref: str, path: str) -> list[tuple[str, list[_Node], list[_Con]]]:
        out = []
        for attr, event in (("on_error", "OnError"), ("on_finish", "OnPostExecute")):
            items = getattr(t, attr)
            if not items:
                continue
            href = f"{ref}.EventHandlers[{event}]"
            nodes, cons = self.tasks(items, href, f"{path}{attr}/")
            out.append((event, nodes, cons))
            note = ""
            if event == "OnPostExecute":
                note = "SSIS also fires OnPostExecute after each task inside"
            self.item(
                path + attr,
                attr,
                f"{event} event handler",
                "approximate" if note else "exact",
                note,
            )
        if t.on_success:
            self.item(
                path + "on_success",
                "on_success",
                "-",
                "placeholder",
                "no SSIS event for success only; add a success constraint to these tasks",
            )
        return out

    def task(self, t: TaskBase, scope: str, path: str, used: set[str]) -> _Node:
        name = object_name(t.name, "Task")
        base, i = name, 1
        while name.lower() in used:
            name, i = f"{base} {i}", i + 1
        used.add(name.lower())
        n = _Node(name, SEQUENCE, f"{scope}\\{name}", description=t.description or "")
        n.disabled = not t.enabled
        try:
            self.fill(n, t, path)
        except NotMappable as e:
            n = _Node(name, SEQUENCE, f"{scope}\\{name}", disabled=n.disabled, container=True)
            n.description = f"TODO: {t.type} task {t.name} not exported: {e}"
            self.item(path, t.type, "Sequence Container (empty)", "placeholder", str(e))
        n.handlers = self.handlers(t, n.ref_id, path + "/")
        for attr in ("retry", "timeout"):
            if getattr(t, attr):
                self.item(path, attr, "-", "approximate", f"{attr} is not exported")
        if t.continue_on_error:
            self.item(
                path,
                "continue_on_error",
                "-",
                "approximate",
                "set FailParentOnFailure / MaximumErrorCount in the designer",
            )
        for x in t.todo:
            self.warnings.append(f"{self.flow.flow}/{path}: TODO {x.component}: {x.reason}")
        return n

    def fill(self, n: _Node, t: TaskBase, path: str) -> None:
        if isinstance(t, SequenceTask | ParallelTask):
            n.container = True
            if isinstance(t, ParallelTask):
                n.children, _ = self.tasks(t.tasks, n.ref_id, path + "/")
                note = "tasks without constraints run in parallel"
                if t.max_concurrency:
                    note += "; max_concurrency is not exported"
                self.item(path, "parallel", "Sequence Container", "exact", note)
            else:
                n.children, n.constraints = self.tasks(t.tasks, n.ref_id, path + "/")
                self.item(path, "sequence", "Sequence Container", "exact")
        elif isinstance(t, ForTask):
            self.for_loop(n, t, path)
        elif isinstance(t, ForeachTask):
            self.foreach(n, t, path)
        elif isinstance(t, IfTask):
            self.if_task(n, t, path)
        elif isinstance(t, JobTask):
            self.job(n, t, path)
        elif isinstance(t, SqlTask):
            self.sql(n, t, path)
        elif isinstance(t, ProcessTask):
            self.process(n, t, path)
        elif isinstance(t, MailTask):
            self.mail(n, t, path)
        elif isinstance(t, FileTask):
            self.file(n, t, path)
        elif isinstance(t, SetTask):
            self.set_task(n, t, path)
        else:
            raise NotMappable(PLACEHOLDER_NOTES.get(t.type, f"no SSIS task for {t.type}"))

    def assignment(self, var: str, value: Any) -> str:
        rhs = self.expr(value) if isinstance(value, str) else _literal(value)
        return f"{self.ref(var)} = {rhs}"

    def for_loop(self, n: _Node, t: ForTask, path: str) -> None:
        n.creation, n.container = "STOCK:FORLOOP", True
        status, notes = "exact", []
        for key, values in (("InitExpression", t.init), ("AssignExpression", t.increment)):
            if values:
                var, value = next(iter(values.items()))
                n.attrs[key] = self.assignment(var, value)
                if len(values) > 1:
                    status = "approximate"
                    notes.append(f"{key}: only the first assignment is exported")
        n.attrs["EvalExpression"] = self.expr(t.condition)
        n.attrs["MaxConcurrent"] = "-1"
        n.children, n.constraints = self.tasks(t.tasks, n.ref_id, path + "/")
        self.item(path, "for", "For Loop Container", status, "; ".join(notes))

    def _enumerator(self, n: _Node, creation: str, data: ET.Element) -> ET.Element:
        guid = self.pkg.ids.guid(f"enum:{self.pkg.name}:{n.ref_id}")
        fe = ET.Element(
            D + "ForEachEnumerator",
            _dts(refId=f"{n.ref_id}\\{guid}", CreationName=creation, DTSID=guid, ObjectName=guid),
        )
        ET.SubElement(fe, D + "ObjectData").append(data)
        return fe

    def _mappings(self, n: _Node, variables: list[str]) -> ET.Element:
        vm = ET.Element(D + "ForEachVariableMappings")
        for i, var in enumerate(variables):
            g = self.pkg.ids.guid(f"map:{self.pkg.name}:{n.ref_id}:{i}")
            ET.SubElement(
                vm,
                D + "ForEachVariableMapping",
                _dts(
                    CreationName="",
                    DTSID=g,
                    ObjectName=g,
                    ValueIndex=str(i),
                    VariableName=self.var_name(var),
                ),
            )
        return vm

    def foreach(self, n: _Node, t: ForeachTask, path: str) -> None:
        n.creation, n.container = "STOCK:FOREACHLOOP", True
        ov, notes, status = t.over, [], "exact"
        if ov.files is not None:
            pattern = PurePosixPath(ov.files.replace("\\", "/"))
            folder_t, spec_t = str(pattern.parent), pattern.name
            props = ET.Element("ForEachFileEnumeratorProperties")
            fe = self._enumerator(n, "Microsoft.ForEachFileEnumerator", props)
            folder_lit, folder_ex = self.template(folder_t)
            spec_lit, spec_ex = self.template(spec_t)
            for k, v in (
                ("Folder", windows_path(folder_lit or ".", self.root)),
                ("FileSpec", spec_lit or "*.*"),
                ("FileNameRetrievalType", "0"),
                ("Recurse", "1" if "**" in ov.files else "0"),
            ):
                ET.SubElement(props, "FEFEProperty", {k: v})
            for prop, ex in (("Directory", folder_ex), ("FileSpec", spec_ex)):
                if ex:
                    ET.SubElement(fe, D + "PropertyExpression", _dts(Name=prop)).text = ex
            if ov.connection:
                status = "approximate"
                notes.append(f"files on {ov.connection}: SSIS walks local folders only")
            n.extra = [fe, self._mappings(n, [t.as_])]
            label = "Foreach Loop (File enumerator)"
        elif ov.items is not None or ov.range is not None:
            values = ov.items if ov.items is not None else _range(ov.range or [])
            rows = [list(v.values()) if isinstance(v, dict) else [v] for v in values]
            items = ET.Element("FEIEItems")
            for r in rows:
                it = ET.SubElement(items, "FEIEItem")
                for v in r:
                    if not isinstance(v, bool | int | float | str):
                        raise NotMappable("items must be text, numbers or true/false")
                    if isinstance(v, str) and TEMPLATE_RE.search(v):
                        raise NotMappable("items with {name} placeholders")
                    ET.SubElement(
                        it,
                        "FEIEItemValue",
                        {"Type": ITEM_TYPES[type(v)], "Value": _literal_text(v)},
                    )
            fe = self._enumerator(n, "Microsoft.ForEachItemEnumerator", items)
            if values and isinstance(values[0], dict):
                cols = list(values[0])
                variables = [t.columns[c] for c in cols if c in t.columns]
                if len(variables) != len(cols):
                    raise NotMappable("every item column needs a var under columns:")
            else:
                variables = [t.as_]
            n.extra = [fe, self._mappings(n, variables)]
            status = "approximate"
            notes.append("check the item enumerator's column types in the designer")
            label = "Foreach Loop (Item enumerator)"
        else:
            raise NotMappable(f"foreach over {ov.kind}: fill a variable and use an ADO enumerator")
        n.children, n.constraints = self.tasks(t.tasks, n.ref_id, path + "/")
        self.item(path, f"foreach {ov.kind}", label, status, "; ".join(notes))

    def if_task(self, n: _Node, t: IfTask, path: str) -> None:
        n.container = True
        cond = self.expr(t.condition)
        check = _Node("Condition", SEQUENCE, f"{n.ref_id}\\Condition", container=True)
        check.description = f"Branches on: {t.condition}"
        n.children = [check]
        for label, kids, ex in (("Then", t.then, cond), ("Else", t.else_, f"!({cond})")):
            if not kids:
                continue
            b = _Node(label, SEQUENCE, f"{n.ref_id}\\{label}", container=True)
            b.children, b.constraints = self.tasks(kids, b.ref_id, f"{path}/{label.lower()}/")
            n.children.append(b)
            n.constraints.append(_Con(check, b, "success", ex))
        self.item(
            path,
            "if",
            "Sequence Container + constraint expressions",
            "approximate",
            "Then / Else containers run on the condition and its negation",
        )

    def job(self, n: _Node, t: JobTask, path: str) -> None:
        n.creation = "Microsoft.ExecutePackageTask"
        target = self.job_packages(t, self.dir)
        status, note = "exact", ""
        if target is None:
            target = f"{PurePosixPath(t.job).stem}.dtsx"
            status, note = "approximate", f"{t.job} is not part of this export"
            self.warnings.append(f"{self.flow.flow}/{path}: job {t.job} is not part of this export")
        if t.vars:
            status = "approximate"
            note = "; ".join(x for x in (note, "job vars are project parameters in SSIS") if x)
        ep = ET.Element("ExecutePackageTask")
        ET.SubElement(ep, "UseProjectReference").text = "True"
        ET.SubElement(ep, "PackageName").text = target
        n.data = ep
        self.item(path, "job", f"Execute Package Task -> {target}", status, note)

    def sql(self, n: _Node, t: SqlTask, path: str) -> None:
        n.creation = "Microsoft.ExecuteSQLTask"
        status, notes = "exact", []
        result = {
            "none": "ResultSetType_None",
            "scalar": "ResultSetType_SingleRow",
            "row": "ResultSetType_SingleRow",
            "rows": "ResultSetType_Rowset",
            "row_count": "ResultSetType_None",
        }[t.result]
        data = ET.Element(
            SQL + "SqlTaskData",
            {
                SQL + "Connection": self.connection(t.connection, "OLEDB"),
                SQL + "SqlStatementSource": t.query,
                SQL + "ResultType": result,
                **({SQL + "TimeOut": str(int(t.timeout))} if t.timeout else {}),
            },
        )
        if t.result_var and t.result in ("scalar", "rows"):
            ET.SubElement(
                data,
                SQL + "ResultBinding",
                {SQL + "ResultName": "0", SQL + "DtsVariableName": self.var_name(t.result_var)},
            )
            if t.result == "rows":
                dtype, value, _ = self.pkg.typed_vars.get(t.result_var, ("13", "", None))
                if dtype != "13":
                    self.pkg.typed_vars[t.result_var] = ("13", "", None)
        elif t.result in ("row", "row_count"):
            status = "approximate"
            notes.append(f"result {t.result} is not exported; bind the columns in the designer")
        for i, p in enumerate(t.params):
            m = re.fullmatch(r"\{([A-Za-z_]\w*)\}", str(p))
            if not m:
                status = "approximate"
                notes.append(f"parameter {i} ({p!r}) is not a single variable")
                continue
            typ = self.var_types.get(m.group(1)) or (
                self.flow.params[m.group(1)].type if m.group(1) in self.flow.params else "str"
            )
            ET.SubElement(
                data,
                SQL + "ParameterBinding",
                {
                    SQL + "ParameterName": str(i),
                    SQL + "DtsVariableName": self.var_name(m.group(1)),
                    SQL + "ParameterDirection": "Input",
                    SQL + "DataType": SQL_PARAM_TYPES.get(typ, "130"),
                    SQL + "ParameterSize": "-1",
                },
            )
        n.data = data
        self.item(path, "sql", "Execute SQL Task", status, "; ".join(notes))

    def process(self, n: _Node, t: ProcessTask, path: str) -> None:
        n.creation = "Microsoft.ExecuteProcess"
        status, notes = "exact", []
        args = " ".join(_quote_arg(a) for a in t.args)
        attrs = {
            "Executable": self.text_prop(n, "Executable", t.command),
            "Arguments": self.text_prop(n, "Arguments", args),
            "WorkingDirectory": self.text_prop(n, "WorkingDirectory", t.cwd or ""),
            "SuccessValue": str(t.success_codes[0] if t.success_codes else 0),
            "FailTaskIfReturnCodeIsNotSuccessValue": "True",
        }
        if t.stdout_var:
            attrs["StandardOutputVariable"] = self.var_name(t.stdout_var)
        if t.timeout:
            attrs["TimeOut"] = str(int(t.timeout))
        if len(t.success_codes) > 1:
            status = "approximate"
            notes.append("only the first success code is exported")
        if t.env:
            status = "approximate"
            notes.append("env is not exported")
        if t.exit_code_var:
            status = "approximate"
            notes.append("exit_code_var: set ExecValueVariable in the designer")
        n.data = ET.Element("ExecuteProcessData", {k: v for k, v in attrs.items() if v != ""})
        self.item(path, "process", "Execute Process Task", status, "; ".join(notes))

    def mail(self, n: _Node, t: MailTask, path: str) -> None:
        n.creation = "Microsoft.SendMailTask"
        status, notes = "exact", ["set From on the task"]

        def addresses(v: list[str] | str | None) -> str:
            return ";".join(v) if isinstance(v, list) else (v or "")

        attrs = {
            "SMTPServer": self.connection(t.connection, "SMTP"),
            "From": "",
            "To": self.text_prop(n, "ToLine", addresses(t.to)),
            "CC": self.text_prop(n, "CCLine", addresses(t.cc)),
            "BCC": self.text_prop(n, "BCCLine", addresses(t.bcc)),
            "Subject": self.text_prop(n, "Subject", t.subject),
            "Priority": "Normal",
        }
        body = re.fullmatch(r"\{([A-Za-z_]\w*)\}", t.body or "")
        if body:
            attrs["MessageSourceType"] = "Variable"
            attrs["MessageSource"] = self.var_name(body.group(1))
        else:
            attrs["MessageSourceType"] = "DirectInput"
            attrs["MessageSource"] = self.text_prop(n, "MessageSource", t.body)
        if t.attach:
            attrs["FileAttachments"] = self.text_prop(n, "FileAttachments", "|".join(t.attach))
        if t.html:
            status = "approximate"
            notes.append("SSIS sends plain text")
        if t.attach_connection:
            status = "approximate"
            notes.append("attachments must be local files")
        n.data = ET.Element(MAIL + "SendMailTaskData", {MAIL + k: v for k, v in attrs.items()})
        self.item(path, "mail", "Send Mail Task", status, "; ".join(notes))

    def file(self, n: _Node, t: FileTask, path: str) -> None:
        n.creation = "Microsoft.FileSystemTask"
        if t.action not in FILE_OPS:
            raise NotMappable(f"file action {t.action}")
        status, notes = "exact", []
        op = FILE_OPS[t.action]
        if t.action == "delete" and t.path.endswith("/*"):
            op = "DeleteDirectoryContent"
        elif t.action == "delete" and t.path.endswith("/"):
            op = "DeleteDirectory"
        elif t.action in ("copy", "move") and t.path.endswith("/"):
            op = "CopyDirectory" if t.action == "copy" else "MoveDirectory"
        data = {"TaskOperationType": op}
        src = t.path.removesuffix("/*") if op == "DeleteDirectoryContent" else t.path
        for key, value, usage in (
            ("Source", src, 3 if op == "CreateDirectory" else 2 if src.endswith("/") else 0),
            ("Destination", t.to, 2 if (t.to or "").endswith("/") else 1),
        ):
            if not value:
                continue
            if "*" in value or "?" in value:
                status = "approximate"
                notes.append(f"{value}: the File System task takes one file, not a pattern")
            var = re.fullmatch(r"\{([A-Za-z_]\w*)\}", value)
            lit, ex = self.template(value)
            if var:
                data[f"Task{key}Path"] = self.var_name(var.group(1))
                data[f"TaskIs{key}Variable"] = "True"
            elif ex:
                vname = f"{object_name(t.name, 'task').replace(' ', '_')}_{key.lower()}"
                self.pkg.typed_vars[vname] = ("8", "", ex)
                data[f"Task{key}Path"] = f"User::{vname}"
                data[f"TaskIs{key}Variable"] = "True"
            else:
                cm = self.pkg.file_connection(windows_path(lit, self.root), usage)
                data[f"Task{key}Path"] = cm.dtsid
        if t.if_exists == "overwrite":
            data["TaskOverwriteDestFile"] = "True"
        elif t.if_exists == "skip":
            status = "approximate"
            notes.append("if_exists: skip is not exported (SSIS fails)")
        if t.connection or t.to_connection:
            status = "approximate"
            notes.append("remote locations: the File System task works on local paths")
        n.data = ET.Element("FileSystemData", data)
        self.item(path, f"file {t.action}", "File System Task", status, "; ".join(notes))

    def set_task(self, n: _Node, t: SetTask, path: str) -> None:
        n.creation = "Microsoft.ExpressionTask"
        if t.expression is not None:
            rhs = self.expr(t.expression)
        elif isinstance(t.value, str):
            lit, ex = self.template(t.value)
            rhs = ex or ssis_string(lit)
        else:
            rhs = _literal(t.value)
        n.data = ET.Element("ExpressionTask", {"Expression": f"{self.ref(t.var)} = {rhs}"})
        self.item(path, "set", "Expression Task", "exact")


def _walk(flow: Flow) -> list[tuple[str, TaskBase]]:
    from d365tool.jobs.flow_models import HANDLERS, walk

    out = walk(flow.tasks)
    for h in HANDLERS:
        out += walk(getattr(flow, h), f"{h}/")
    return out


def _range(r: list[int]) -> list[int]:
    a, b, *rest = r
    step = rest[0] if rest else (1 if b >= a else -1)
    values = list(range(a, b + (1 if step > 0 else -1), step))
    if len(values) > 1000:
        raise NotMappable("range of more than 1000 items")
    return values


def _literal(v: Any) -> str:
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, int | float):
        return repr(v)
    if v is None:
        return "NULL(DT_WSTR, 1)"
    return ssis_string(str(v))


def _literal_text(v: Any) -> str:
    if isinstance(v, bool):
        return "True" if v else "False"
    return str(v)


def _quote_arg(a: str) -> str:
    return f'"{a}"' if (not a or re.search(r"\s", a)) else a


def _var_value(typ: str, default: Any) -> tuple[str, str]:
    """(DataType, value text) of a package variable."""
    if typ in ("list", "any") or (typ not in VAR_TYPES and not isinstance(default, str)):
        return "13", ""
    if typ in ("date", "datetime"):
        when = default if isinstance(default, datetime | date) else None
        if isinstance(default, str):
            try:
                when = datetime.fromisoformat(default)
            except ValueError:
                when = None
        when = when or datetime(2000, 1, 1)
        if not isinstance(when, datetime):
            when = datetime(when.year, when.month, when.day)
        return "7", when.strftime("%m/%d/%Y %I:%M:%S %p")
    if default is None:
        default = {"int": 0, "float": 0.0, "bool": False}.get(typ, "")
    if typ == "bool":
        return "11", "True" if default else "False"
    return VAR_TYPES.get(typ, "8"), str(default)


def export_flow(
    flow: Flow,
    flow_dir: Path | None,
    ids: Ids,
    job_packages: Callable[[JobTask, Path | None], str | None],
    file_root: str,
    package_name: str | None = None,
) -> FlowExport:
    """Build the package for one flow. `job_packages` names the package (file name) that
    runs a job task's job, or None when the job is not part of the export."""
    pkg = FlowPackage(package_name or flow.flow, ids)
    ex = _Exporter(flow, flow_dir, pkg, job_packages, file_root)
    ex.build()
    params = {k: ("" if s.default is None else s.default) for k, s in flow.params.items()}
    return FlowExport(pkg, ex.items, ex.warnings, params)
