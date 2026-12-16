"""Convert an SSIS package's control flow into a flow file (`flow:`).

Containers become sequence / for / foreach tasks, Data Flow tasks become `job` tasks that
run the imported job files, and the common tasks (Execute SQL, Execute Process, Send Mail,
File System, Execute Package, Expression) map to their flow equivalents. Precedence
constraints become `after:` lists and event handlers `on_error` / `on_finish`. Whatever
has no equivalent keeps its place as a placeholder (or a failing script stub) with a
`todo:` entry, so the flow validates and the gaps are listed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Any

import yaml

from d365tool.importers.ssis.convert import local_path, slug, typed_value
from d365tool.importers.ssis.expressions import Untranslatable, tokenize
from d365tool.importers.ssis.inventory import (
    ConnectionManager,
    Executable,
    Package,
    Precedence,
    Project,
)
from d365tool.jobs.flow_expr import FlowExpressionError, compile_check
from d365tool.jobs.flow_models import SYSTEM_VARS, VAR_NAME_RE, Flow
from d365tool.jobs.io import _Dumper
from d365tool.jobs.models import Origin, Todo

VAR_REF_RE = re.compile(r"@\[([^\]]+)\]|@([A-Za-z_]\w*)")
ASSIGN_RE = re.compile(r"^\s*(@\[[^\]]+\]|@[A-Za-z_]\w*)\s*=(?!=)\s*(.+?)\s*$", re.S)
SYSTEM_MAP = {
    "packagename": "flow_name",
    "errordescription": "error_message",
    "sourcename": "error_task",
}
VALUE_ON = {"success": "success", "failure": "failure", "completion": "completion"}
# SSIS variable DataType codes (VARIANT) and project parameter codes (System.TypeCode).
_VAR_TYPES = {
    **dict.fromkeys(("2", "3", "16", "17", "18", "19", "20", "21", "22", "23"), "int"),
    **dict.fromkeys(("4", "5", "6", "14"), "float"),
    "11": "bool",
    "7": "datetime",
    "8": "str",
    "13": "any",
}
_TYPECODE_TYPES = {
    "3": "bool",
    **dict.fromkeys(("5", "6", "7", "8", "9", "10", "11", "12"), "int"),
    **dict.fromkeys(("13", "14", "15"), "float"),
    "16": "datetime",
    "18": "str",
}
FILE_ACTIONS = {
    "copyfile": "copy",
    "movefile": "move",
    "renamefile": "rename",
    "deletefile": "delete",
    "createdirectory": "mkdir",
    "deletedirectory": "delete",
    "deletedirectorycontent": "delete",
    "copydirectory": "copy",
    "movedirectory": "move",
}
HANDLER_EVENTS = {"onerror": "on_error", "ontaskfailed": "on_error", "onpostexecute": "on_finish"}
FLOW_SUFFIX = ".flow.yaml"


@dataclass
class ChildPackage:
    """What an Execute Package Task can point at: the child's flow and its single job."""

    flow_file: str
    job_file: str | None = None


@dataclass
class TaskRow:
    path: str
    ssis_type: str
    converted_as: str


@dataclass
class ControlFlowConversion:
    flow: Flow
    rows: list[TaskRow] = field(default_factory=list)
    connections: dict[str, str] = field(default_factory=dict)  # data connection -> SSIS name
    notes: list[str] = field(default_factory=list)


def task_label(ex: Executable) -> str:
    if ex.data_flow is not None:
        return "Data Flow Task"
    t = ex.type.lower()
    for key, label in (
        ("sequence", "Sequence Container"),
        ("foreachloop", "Foreach Loop Container"),
        ("forloop", "For Loop Container"),
        ("executesql", "Execute SQL Task"),
        ("executeprocess", "Execute Process Task"),
        ("sendmail", "Send Mail Task"),
        ("filesystem", "File System Task"),
        ("executepackage", "Execute Package Task"),
        ("scripttask", "Script Task"),
        ("expressiontask", "Expression Task"),
        ("dataprofiling", "Data Profiling Task"),
    ):
        if key in t:
            return label
    return ex.type.rsplit(".", 1)[-1] or "task"


def split_args(text: str) -> list[str]:
    """Command-line arguments the way Windows splits them (double quotes group)."""
    return [
        m.group(1) if m.group(1) is not None else m.group(2)
        for m in re.finditer(r'"([^"]*)"|(\S+)', text or "")
    ]


def esc(text: str) -> str:
    """Literal text inside a `{name}` template."""
    return text.replace("{", "{{").replace("}", "}}")


class _Names:
    """SSIS variable / parameter references -> flow param and var names."""

    def __init__(self) -> None:
        self.by_ref: dict[tuple[str, str], str] = {}
        self.used: set[str] = set(SYSTEM_VARS)

    def add(self, ns: str, name: str) -> str:
        key = (ns.lstrip("$").lower(), name.lower())
        if key in self.by_ref:
            return self.by_ref[key]
        base = name if VAR_NAME_RE.match(name) else slug(name, "_")
        if base in SYSTEM_VARS:
            base = f"ssis_{base}"
        out, i = base, 2
        while out in self.used:
            out, i = f"{base}_{i}", i + 1
        self.used.add(out)
        self.by_ref[key] = out
        return out

    def resolve(self, ref: str | None) -> str | None:
        if not ref:
            return None
        ref = ref.strip()
        if ref.startswith("@"):
            ref = ref[1:]
        ref = ref.strip("[]")
        ns, sep, name = ref.partition("::")
        if not sep:
            ns, name = "User", ns
        ns = ns.lstrip("$").lower()
        if ns == "system":
            return SYSTEM_MAP.get(name.lower())
        if ns == "user":
            return self.by_ref.get(("user", name.lower()))
        return self.by_ref.get((ns, name.lower())) or self.by_ref.get(
            ("project" if ns == "package" else "package", name.lower())
        )


class ControlFlowConverter:
    def __init__(
        self,
        pkg: Package,
        project: Project,
        job_files: dict[str, str],
        children: dict[str, ChildPackage],
        flow_name: str,
    ):
        self.pkg = pkg
        self.project = project
        self.job_files = job_files
        self.children = children
        self.flow_name = flow_name
        self.names = _Names()
        self.params: dict[str, dict[str, Any]] = {}
        self.vars: dict[str, dict[str, Any]] = {}
        self.flow_todo: list[Todo] = []
        self.rows: list[TaskRow] = []
        self.connections: dict[str, str] = {}
        self.notes: list[str] = []
        self.sql_by_var: dict[str, Executable] = {}

    # Variables and parameters

    def declare(self) -> None:
        for scope, params, codes in (
            ("Project", self.pkg.project_parameters, "typecode"),
            ("Package", self.pkg.parameters, "vartype"),
        ):
            for prm in params:
                name = self.names.add(scope, prm.name)
                typ = (_TYPECODE_TYPES if codes == "typecode" else _VAR_TYPES).get(
                    prm.data_type or "", "str"
                )
                spec: dict[str, Any] = {"type": typ}
                if prm.sensitive:
                    spec["required"] = True
                    self.flow_todo.append(
                        Todo(
                            component=f"${scope}::{prm.name}",
                            kind="sensitive_parameter",
                            reason="sensitive parameter: its value is not imported; set it per "
                            "environment",
                        )
                    )
                else:
                    spec["default"] = self._default(prm.value, prm.data_type, codes, typ)
                spec["description"] = f"SSIS ${scope}::{prm.name}"
                self.params[name] = spec
        variables = list(self.pkg.variables)
        for e in self.pkg.executables():
            variables += e.variables
        for v in variables:
            if v.namespace.lower() == "system":
                continue
            name = self.names.add(v.namespace, v.name)
            if name in self.vars:
                continue
            typ = _VAR_TYPES.get(v.data_type or "", "str")
            spec = {"type": typ, "default": self._default(v.value, v.data_type, "vartype", typ)}
            spec["description"] = f"SSIS {v.namespace}::{v.name}"
            self.vars[name] = spec
            if v.expression:
                self.flow_todo.append(
                    Todo(
                        component=f"{v.namespace}::{v.name}",
                        kind="variable_expression",
                        reason=f"variable {v.name} is computed by an expression in SSIS; the "
                        "flow starts it with its design-time value (add a set task)",
                        original=v.expression,
                    )
                )

    @staticmethod
    def _default(value: str | None, data_type: str | None, codes: str, typ: str) -> Any:
        if typ in ("any", "date", "datetime"):
            return None
        if value is None:
            return None
        return typed_value(value, data_type, codes)

    def all_names(self) -> set[str]:
        return set(self.params) | set(self.vars) | set(SYSTEM_VARS)

    # Expressions

    def expr(self, text: str | None) -> str | None:
        """An SSIS expression in the flow expression language, or None."""
        if not text or not text.strip():
            return None
        try:
            toks = tokenize(text)
        except Untranslatable:
            return None
        out = text
        for t in reversed(toks):
            if t.kind in ("lin", "col"):
                return None
            if t.kind != "var":
                continue
            m = VAR_REF_RE.match(text, t.pos)
            name = self.names.resolve(t.text)
            if m is None or name is None:
                return None
            out = out[: m.start()] + "@" + name + out[m.end() :]
        out = " ".join(out.split())
        try:
            compile_check(out, self.all_names())
        except FlowExpressionError:
            return None
        return out

    def assignment(self, text: str | None) -> tuple[str, str] | None:
        """(var, expression) of an SSIS assignment `@[User::x] = expr`, or None."""
        m = ASSIGN_RE.match(text or "")
        if not m:
            return None
        var = self.names.resolve(m.group(1))
        value = self.expr(m.group(2))
        if var is None or var not in self.vars or value is None:
            return None
        return var, value

    def template(self, text: str | None) -> str | None:
        """A string-building SSIS expression ("a" + @[User::x]) as a `{name}` template."""
        if not text or not text.strip():
            return None
        try:
            toks = tokenize(text)
        except Untranslatable:
            return None
        parts: list[str] = []
        i, want = 0, True
        while i < len(toks):
            t = toks[i]
            if want:
                while (
                    t.kind == "op"
                    and t.text == "("
                    and i + 1 < len(toks)
                    and toks[i + 1].kind == "ident"
                    and toks[i + 1].text.upper().startswith("DT_")
                ):
                    j = next((k for k in range(i, len(toks)) if toks[k].text == ")"), None)
                    if j is None or j + 1 >= len(toks):
                        return None
                    i = j + 1
                    t = toks[i]
                if t.kind == "str":
                    parts.append(esc(t.text))
                elif t.kind == "var":
                    name = self.names.resolve(t.text)
                    if name is None:
                        return None
                    parts.append("{" + name + "}")
                else:
                    return None
                want = False
            elif t.kind == "op" and t.text == "+":
                want = True
            else:
                return None
            i += 1
        return None if want else "".join(parts)

    def var_template(self, ref: str | None) -> str | None:
        name = self.names.resolve(ref)
        return "{" + name + "}" if name else None

    # Connections

    def conn(self, cm: ConnectionManager | None) -> str | None:
        if cm is None:
            return None
        name = slug(cm.name, "_")
        self.connections[name] = f"{cm.name} ({cm.creation_name})"
        return name

    def file_path(self, ref: str | None, is_var: bool) -> str | None:
        if not ref:
            return None
        if is_var:
            return self.var_template(ref)
        cm = self.pkg.connection(ref)
        if cm is None:
            return esc(ref)
        path = esc(local_path(cm.path) or f"./{cm.name}")
        if cm.file_usage in ("2", "3") and not path.endswith("/"):
            path += "/"
        return path

    # Tasks

    def convert(self) -> ControlFlowConversion:
        self.declare()
        for e in self.pkg.executables():
            if "executesql" in e.type.lower() and e.task_data.get("ResultType", "").endswith(
                "Rowset"
            ):
                for tag, a in e.task_items:
                    if tag == "ResultBinding":
                        self.sql_by_var[(a.get("DtsVariableName") or "").lower()] = e
        root = self.pkg.root
        data: dict[str, Any] = {
            "flow": self.flow_name,
            "description": f"Control flow of the SSIS package {self.pkg.path.name}",
        }
        tasks = self.tasks(root, "") if root else []
        handlers = self.handlers(root, "") if root else {}
        data["params"] = self.params
        data["vars"] = self.vars
        data["tasks"] = tasks
        data.update(handlers)
        data["origin"] = Origin(
            tool="ssis", project=self.project.name, package=self.pkg.path.name
        ).model_dump()
        data["todo"] = [t.model_dump(exclude_none=True) for t in self.flow_todo]
        flow = Flow.model_validate(data)
        return ControlFlowConversion(flow, self.rows, self.connections, self.notes)

    def tasks(
        self, parent: Executable, path: str, used: set[str] | None = None
    ) -> list[dict[str, Any]]:
        kids = list(parent.children)
        used = set() if used is None else used
        names: dict[str, str] = {}
        for c in kids:
            base = slug(c.name, "_")[:90]
            name, i = base, 2
            while name in used:
                name, i = f"{base}_{i}", i + 1
            used.add(name)
            names[c.ref_id] = name
        preds: dict[str, list[Precedence]] = {}
        for pc in parent.precedence:
            if pc.from_ref in names and pc.to_ref in names:
                preds.setdefault(pc.to_ref, []).append(pc)
        out: list[dict[str, Any]] = []
        prev: str | None = None
        for c in _topo(kids, preds):
            name = names[c.ref_id]
            where = f"{path}{name}"
            todo: list[Todo] = []
            d = self.task(c, where, todo)
            d = {"name": name, **d}
            if c.disabled:
                d["enabled"] = False
            if (
                c.description
                and c.description not in (task_label(c), c.type)
                and ("description" not in d)
            ):
                d["description"] = c.description
            if c.description.startswith("TODO"):
                todo.append(Todo(component=c.name, kind="annotation", reason=c.description))
            self.precedence(d, c, preds.get(c.ref_id, []), names, prev, todo)
            for h, items in self.handlers(c, where + "/").items():
                if h == "_":
                    todo += items
                else:
                    d[h] = items
            if todo:
                d["todo"] = [*d.get("todo", []), *(t.model_dump(exclude_none=True) for t in todo)]
            out.append(d)
            prev = name
        return out

    def precedence(
        self,
        d: dict[str, Any],
        ex: Executable,
        pcs: list[Precedence],
        names: dict[str, str],
        prev: str | None,
        todo: list[Todo],
    ) -> None:
        if not pcs:
            if prev is not None:
                d["after"] = []
            return
        any_mode = any(not pc.logical_and for pc in pcs)
        cons: list[dict[str, Any]] = []
        for pc in pcs:
            frm = names[pc.from_ref]
            on = VALUE_ON.get(pc.value, "success")
            when = None
            if pc.eval_op in ("1", "3", "4") and pc.expression:
                when = self.expr(pc.expression)
                if when is None:
                    todo.append(
                        Todo(
                            component=ex.name,
                            kind="precedence",
                            reason=f"the constraint from {frm} has an expression that was not "
                            "converted; it runs without the condition",
                            original=pc.expression,
                        )
                    )
            if pc.eval_op == "1":
                cons.append({"task": frm, "on": "completion", "when": when})
            elif pc.eval_op == "4" and when:
                if any_mode or len(pcs) == 1:
                    cons.append({"task": frm, "on": on})
                    cons.append({"task": frm, "on": "completion", "when": when})
                    any_mode = True
                else:
                    cons.append({"task": frm, "on": "completion", "when": when})
                    todo.append(
                        Todo(
                            component=ex.name,
                            kind="precedence",
                            reason=f"SSIS also ran this when {frm} ended with {on} "
                            "(expression OR constraint); only the expression is kept",
                            original=pc.expression,
                        )
                    )
            else:
                cons.append({"task": frm, "on": on, "when": when})
        cons = [{k: v for k, v in c.items() if v is not None} for c in cons]
        if not any_mode and cons == [{"task": prev, "on": "success"}]:
            return
        d["after"] = cons
        if any_mode:
            d["after_mode"] = "any"

    def handlers(self, ex: Executable, path: str) -> dict[str, Any]:
        """Handler lists for an executable; key "_" holds todos for unconverted events."""
        out: dict[str, Any] = {}
        todos: list[Todo] = []
        used: dict[str, set[str]] = {}
        for h in ex.event_handlers:
            event = h.name
            target = HANDLER_EVENTS.get(event.lower())
            if target is None:
                todos.append(
                    Todo(
                        component=f"{ex.name or self.pkg.name}.{event}",
                        kind="event_handler",
                        reason=f"SSIS {event} handler is not converted (tasks: "
                        + ", ".join(c.name for c in h.children)
                        + ")",
                    )
                )
                continue
            lst = out.setdefault(target, [])
            items = self.tasks(h, f"{path}{target}/", used.setdefault(target, set()))
            if lst and items and "after" not in items[0]:
                items[0]["after"] = []
            lst += items
            if event.lower() == "onpostexecute":
                todos.append(
                    Todo(
                        component=f"{ex.name or self.pkg.name}.{event}",
                        kind="event_handler",
                        reason="SSIS OnPostExecute also fires after every task inside; here "
                        "on_finish runs once, when this task ends",
                    )
                )
            elif event.lower() == "onerror":
                self.notes.append(
                    f"{ex.name or self.pkg.name}: OnError handler -> on_error (SSIS fires it "
                    "for each error event, including errors of tasks inside; on_error runs once "
                    "when the task fails)"
                )
        if todos:
            if ex is self.pkg.root:
                self.flow_todo += todos
            else:
                out["_"] = todos
        return out

    def task(self, ex: Executable, where: str, todo: list[Todo]) -> dict[str, Any]:
        t = ex.type.lower()
        label = task_label(ex)

        def row(as_: str) -> None:
            self.rows.append(TaskRow(where, label, as_))

        if ex.data_flow is not None:
            job = self.job_files.get(ex.ref_id)
            if job:
                row(f"job {job}")
                return {"type": "job", "job": job}
            return self.placeholder(ex, where, todo, "the data flow was not imported as a job")
        if "dataprofiling" in t:
            job = self.job_files.get(ex.ref_id)
            if job:
                row(f"job {job}")
                return {"type": "job", "job": job}
            return self.placeholder(ex, where, todo, "the profile requests were not converted")
        if ex.short_type == "sequence":
            row("sequence")
            return {"type": "sequence", "tasks": self.tasks(ex, where + "/")}
        if ex.short_type == "forloop":
            row("for")
            return self.for_loop(ex, where, todo)
        if ex.short_type == "foreachloop":
            row("foreach")
            return self.foreach(ex, where, todo)
        if "executesql" in t:
            d = self.sql(ex, todo)
            row(d["type"] if d["type"] == "sql" else "sql (+ set)")
            return d
        if "executeprocess" in t:
            row("process")
            return self.process(ex, todo)
        if "sendmail" in t:
            row("mail")
            return self.mail(ex, todo)
        if "filesystem" in t:
            d = self.file(ex, where, todo)
            if d["type"] == "file":
                row(f"file ({d['action']})")
            return d
        if "executepackage" in t:
            d = self.execute_package(ex, where, todo)
            if d["type"] != "wait":
                row(d["type"])
            return d
        if "expressiontask" in t:
            got = self.assignment(ex.task_data.get("Expression"))
            if got:
                row("set")
                return {"type": "set", "var": got[0], "expression": got[1]}
            return self.placeholder(
                ex, where, todo, "the expression was not converted", ex.task_data.get("Expression")
            )
        if "scripttask" in t:
            d = self.script(ex, todo)
            row(f"script ({d['language']})" if d.get("language") else "script (stub)")
            return d
        return self.placeholder(ex, where, todo, f"{label} has no flow equivalent")

    def placeholder(
        self,
        ex: Executable,
        where: str,
        todo: list[Todo],
        reason: str,
        original: str | None = None,
    ) -> dict[str, Any]:
        label = task_label(ex)
        self.rows.append(TaskRow(where, label, "placeholder (todo)"))
        todo.append(Todo(component=ex.name, kind="task", reason=reason, original=original))
        return {
            "type": "wait",
            "seconds": 0,
            "description": f"Placeholder for the SSIS {label} '{ex.name}': does nothing",
        }

    def for_loop(self, ex: Executable, where: str, todo: list[Todo]) -> dict[str, Any]:
        a = {**ex.attributes, **ex.property_expressions}
        d: dict[str, Any] = {"type": "for"}
        for key, target in (("InitExpression", "init"), ("AssignExpression", "increment")):
            text = a.get(key)
            if not text or not text.strip():
                continue
            got = self.assignment(text)
            if got:
                d[target] = {got[0]: got[1]}
            else:
                todo.append(
                    Todo(
                        component=ex.name,
                        kind="forloop",
                        reason=f"{key} was not converted",
                        original=text,
                    )
                )
        cond = self.expr(a.get("EvalExpression"))
        if cond is None:
            cond = "false"
            todo.append(
                Todo(
                    component=ex.name,
                    kind="forloop",
                    reason="EvalExpression was not converted; the loop never runs until the "
                    "condition is written",
                    original=a.get("EvalExpression") or None,
                )
            )
        d["condition"] = cond
        d["tasks"] = self.tasks(ex, where + "/")
        return d

    def foreach(self, ex: Executable, where: str, todo: list[Todo]) -> dict[str, Any]:
        td = ex.task_data
        enum = td.get("Enumerator", "").lower()
        mapped = {
            int(k[9:-1]): v
            for k, v in td.items()
            if k.startswith("Variable[") and k[9:-1].isdigit()
        }
        first = self.names.resolve(mapped.get(0)) if mapped else None
        d: dict[str, Any] = {"type": "foreach"}

        def gap(reason: str, original: str | None = None) -> None:
            todo.append(
                Todo(component=ex.name, kind="foreachloop", reason=reason, original=original)
            )

        if "file" in enum:
            pe = ex.property_expressions
            folder = self.template(pe.get("Enumerator.Directory")) or esc(
                local_path(td.get("Folder")) or "."
            )
            spec = self.template(pe.get("Enumerator.FileSpec")) or esc(td.get("FileSpec") or "*")
            for k in ("Enumerator.Directory", "Enumerator.FileSpec"):
                if k in pe and not self.template(pe[k]):
                    gap(f"{k[11:]} is set by an expression that was not converted", pe[k])
            d["over"] = {"files": f"{folder.rstrip('/')}/{spec}"}
            d["as"] = first or "file"
            if (td.get("Recurse") or "").lower() == "true":
                gap("SSIS also walked sub-folders (Recurse); extend the pattern if needed")
            if td.get("FileNameRetrievalType") in ("1", "2"):
                gap("SSIS passed only the file name; the loop variable holds the full path")
            if td.get("Folder"):
                self.notes.append(f"{ex.name}: folder {td['Folder']} -> {folder}")
        elif "item" in enum:
            rows = [a for tag, a in ex.task_items if tag == "FEIEItem"]
            values = [
                [_item_value(v) for _, v in sorted(r.items(), key=lambda kv: int(kv[0]))]
                for r in rows
            ]
            if values and all(len(v) == 1 for v in values):
                d["over"] = {"items": [v[0] for v in values]}
                d["as"] = first or "item"
            else:
                width = max((len(v) for v in values), default=0)
                d["over"] = {"items": [{f"col{i}": x for i, x in enumerate(v)} for v in values]}
                d["as"] = "item"
                d["columns"] = {
                    f"col{i}": n
                    for i in range(width)
                    if (n := self.names.resolve(mapped.get(i))) is not None
                }
        elif "ado" in enum:
            source = self.sql_by_var.get((td.get("VarName") or "").lower())
            cm = self.pkg.connection(source.task_data.get("Connection", "")) if source else None
            query = source.task_data.get("SqlStatementSource") if source else None
            if source is not None and cm is not None and query:
                d["over"] = {"query": query, "connection": self.conn(cm)}
                d["as"] = "row"
                cols = _select_columns(query)
                if cols:
                    d["columns"] = {
                        cols[i]: n
                        for i, ref in mapped.items()
                        if i < len(cols) and (n := self.names.resolve(ref)) is not None
                    }
                else:
                    gap("map the query's columns to vars under columns:", query)
                gap(
                    f"SSIS walked the rows that '{source.name}' stored in {td.get('VarName')}; "
                    "the loop runs that query itself"
                )
            else:
                d["over"] = {"items": []}
                d["as"] = first or "item"
                gap(f"ADO enumerator over {td.get('VarName') or '?'}: list the items to walk")
        else:
            d["over"] = {"items": []}
            d["as"] = first or "item"
            gap(
                f"enumerator {td.get('Enumerator') or '?'} has no flow equivalent; fill over:",
                "; ".join(f"{k}={v}" for k, v in td.items()) or None,
            )
        d["tasks"] = self.tasks(ex, where + "/")
        return d

    def sql(self, ex: Executable, todo: list[Todo]) -> dict[str, Any]:
        td = ex.task_data
        cm = self.pkg.connection(td.get("Connection", ""))
        conn = self.conn(cm)
        if conn is None:
            conn = "database"
            todo.append(
                Todo(
                    component=ex.name,
                    kind="execute_sql",
                    reason=f"connection {td.get('Connection') or '?'} not found; set connection:",
                )
            )

        def gap(reason: str, original: str | None = None) -> None:
            todo.append(
                Todo(component=ex.name, kind="execute_sql", reason=reason, original=original)
            )

        kind = td.get("SqlStatementSourceType", "DirectInput")
        query = td.get("SqlStatementSource", "")
        if kind == "Variable":
            gap(f"the SQL comes from variable {query}; paste it here", query)
            query = f"-- TODO: SQL from variable {query}"
        elif kind == "FileConnection":
            src = self.pkg.connection(query)
            gap(f"the SQL comes from file {src.path if src else query}; paste it here")
            query = "-- TODO: SQL from a file"
        if "SqlStatementSource" in ex.property_expressions:
            gap(
                "SSIS builds the SQL with an expression; use params for the variable parts",
                ex.property_expressions["SqlStatementSource"],
            )
        if not query.strip():
            query = "-- TODO: no SQL statement"
        d: dict[str, Any] = {"type": "sql", "connection": conn, "query": query}
        params = sorted(
            (a for tag, a in ex.task_items if tag == "ParameterBinding"),
            key=lambda a: (
                int(a["ParameterName"]) if (a.get("ParameterName") or "").isdigit() else 999
            ),
        )
        values = []
        for a in params:
            ref = self.var_template(a.get("DtsVariableName"))
            direction = (a.get("ParameterDirection") or "Input").lower()
            if direction != "input" or ref is None:
                gap(
                    f"parameter {a.get('ParameterName')} ({direction}) bound to "
                    f"{a.get('DtsVariableName')} is not converted"
                )
                continue
            values.append(ref)
            if not (a.get("ParameterName") or "").isdigit():
                gap(
                    f"named parameter {a.get('ParameterName')}: write ? (or %s) placeholders "
                    "in the order of params"
                )
        if values:
            d["params"] = values
        timeout = _int(td.get("TimeOut"))
        if timeout:
            d["timeout"] = timeout
        rtype = td.get("ResultType", "ResultSetType_None")
        bindings = [a for tag, a in ex.task_items if tag == "ResultBinding"]
        targets = [
            (a.get("ResultName") or "", self.names.resolve(a.get("DtsVariableName")))
            for a in bindings
        ]
        if any(v not in self.vars for _, v in targets):
            gap(
                "result bound to something that is not a variable: "
                + ", ".join(a.get("DtsVariableName") or "?" for a in bindings)
            )
            targets = []
        if rtype.endswith("SingleRow") and targets:
            if len(targets) == 1:
                d["result"], d["result_var"] = "scalar", targets[0][1]
            elif all(re.fullmatch(r"[A-Za-z_]\w*", n) for n, _ in targets):
                row_var = self.names.add("User", f"{slug(ex.name, '_')}_row")
                self.vars[row_var] = {"type": "any", "description": f"row of {ex.name}"}
                d["result"], d["result_var"] = "row", row_var
                sets = [
                    {
                        "name": f"set_{slug(v or n, '_')}",
                        "type": "set",
                        "var": v,
                        "value": "{" + f"{row_var}.{n}" + "}",
                    }
                    for n, v in targets
                ]
                return {"type": "sequence", "tasks": [{"name": "query", **d}, *sets]}
            else:
                gap(
                    "single-row result bound by column position: "
                    + ", ".join(f"{n} -> {v}" for n, v in targets),
                )
        elif rtype.endswith("Rowset") and targets:
            if targets[0][1]:
                d["result"], d["result_var"] = "rows", targets[0][1]
                if self.vars.get(targets[0][1], {}).get("type") == "any":
                    self.vars[targets[0][1]]["type"] = "list"
                    self.vars[targets[0][1]]["default"] = []
        elif rtype.endswith("XML"):
            gap("XML result set is not converted")
        return d

    def process(self, ex: Executable, todo: list[Todo]) -> dict[str, Any]:
        td = ex.task_data
        pe = ex.property_expressions

        def gap(reason: str, original: str | None = None) -> None:
            todo.append(
                Todo(component=ex.name, kind="execute_process", reason=reason, original=original)
            )

        command = self.template(pe.get("Executable")) or esc(td.get("Executable") or "")
        if not command:
            command = "TODO"
            gap("no program is set")
        d: dict[str, Any] = {"type": "process", "command": command}
        args_text = self.template(pe.get("Arguments"))
        if args_text is None:
            args_text = esc(td.get("Arguments") or "")
        args = split_args(args_text)
        if args:
            d["args"] = args
        cwd = self.template(pe.get("WorkingDirectory")) or esc(td.get("WorkingDirectory") or "")
        if cwd:
            d["cwd"] = cwd
        for k in ("Executable", "Arguments", "WorkingDirectory"):
            if k in pe and self.template(pe[k]) is None:
                gap(f"{k} is set by an expression that was not converted", pe[k])
        if "\\" in command or re.match(r"^[A-Za-z]:", command):
            gap(
                f"Windows program path {td.get('Executable')}: point command at the program "
                "on this machine"
            )
        success = _int(td.get("SuccessValue"))
        if success:
            d["success_codes"] = [success]
        if (td.get("FailTaskIfReturnCodeIsNotSuccessValue") or "True").lower() == "false":
            gap("SSIS ignored the exit code; list the accepted codes in success_codes")
        for key, target in (
            ("StandardOutputVariable", "stdout_var"),
            ("ExecValueVariable", "exit_code_var"),
        ):
            if td.get(key):
                name = self.names.resolve(td[key])
                if name in self.vars:
                    d[target] = name
                else:
                    gap(f"{key} {td[key]} is not converted")
        for key in ("StandardErrorVariable", "StandardInputVariable"):
            if td.get(key):
                gap(f"{key} {td[key]} is not converted")
        timeout = _int(td.get("TimeOut"))
        if timeout:
            d["timeout"] = timeout
        return d

    def mail(self, ex: Executable, todo: list[Todo]) -> dict[str, Any]:
        td = ex.task_data
        pe = ex.property_expressions

        def gap(reason: str, original: str | None = None) -> None:
            todo.append(Todo(component=ex.name, kind="send_mail", reason=reason, original=original))

        def text(attr: str, prop: str) -> str:
            if prop in pe:
                got = self.template(pe[prop])
                if got is not None:
                    return got
                gap(f"{prop} is set by an expression that was not converted", pe[prop])
            return esc(td.get(attr) or "")

        def addresses(attr: str, prop: str) -> list[str] | str | None:
            raw = text(attr, prop)
            parts = [p.strip() for p in re.split(r"[;,]", raw) if p.strip()]
            if not parts:
                return None
            return parts[0] if len(parts) == 1 else parts

        cm = self.pkg.connection(td.get("SMTPServer", ""))
        conn = self.conn(cm)
        if conn is None:
            conn = "smtp"
            gap(f"SMTP connection {td.get('SMTPServer') or '?'} not found; set connection:")
        d: dict[str, Any] = {"type": "mail", "connection": conn}
        to = addresses("To", "ToLine")
        if to is None:
            gap("no recipient")
        d["to"] = to or ""
        for attr, prop, key in (("CC", "CCLine", "cc"), ("BCC", "BCCLine", "bcc")):
            v = addresses(attr, prop)
            if v:
                d[key] = v
        d["subject"] = text("Subject", "Subject")
        source = td.get("MessageSourceType", "DirectInput")
        if source == "Variable":
            d["body"] = self.var_template(td.get("MessageSource")) or ""
            if not d["body"]:
                gap(f"body variable {td.get('MessageSource')} not found")
        elif source == "FileConnection":
            gap(f"the body comes from file {td.get('MessageSource')}; paste it here")
            d["body"] = ""
        else:
            d["body"] = text("MessageSource", "MessageSource")
        attach = text("FileAttachments", "FileAttachments")
        if attach:
            d["attach"] = [p.strip() for p in attach.split("|") if p.strip()]
        if td.get("From"):
            d["description"] = f"From: {td['From']} (set the sender on the smtp connection)"
        return d

    def file(self, ex: Executable, where: str, todo: list[Todo]) -> dict[str, Any]:
        fs = ex.file_system or {}
        op = (fs.get("TaskOperationType") or "").lower()
        action = FILE_ACTIONS.get(op)
        if action is None:
            return self.placeholder(
                ex,
                where,
                todo,
                f"File System operation {fs.get('TaskOperationType')} is not converted",
            )
        is_true = lambda k: (fs.get(k) or "").lower() == "true"  # noqa: E731
        path = self.file_path(fs.get("TaskSourcePath"), is_true("TaskIsSourceVariable"))
        to = self.file_path(fs.get("TaskDestinationPath"), is_true("TaskIsDestinationVariable"))
        if op == "createdirectory":
            path, to = path or to, None
        if not path:
            return self.placeholder(ex, where, todo, "the File System task has no source path")
        if op == "deletedirectorycontent":
            path = path.rstrip("/") + "/*"
        d: dict[str, Any] = {"type": "file", "action": action, "path": path}
        if action in ("copy", "move", "rename"):
            if not to:
                to = "./TODO/"
                todo.append(Todo(component=ex.name, kind="file_system", reason="no destination"))
            if op.endswith("directory") and not to.endswith("/"):
                to += "/"
            d["to"] = to
            if is_true("TaskOverwriteDestFile"):
                d["if_exists"] = "overwrite"
        return d

    def execute_package(self, ex: Executable, where: str, todo: list[Todo]) -> dict[str, Any]:
        td = ex.task_data
        ref = td.get("PackageName") or ""
        if not ref and td.get("Connection"):
            cm = self.pkg.connection(td["Connection"])
            ref = (cm.path if cm else None) or td["Connection"]
        child = self.children.get(PureWindowsPath(ref).name.lower()) if ref else None
        assigned: dict[str, str] = {}
        for tag, a in ex.task_items:
            if tag != "ParameterAssignment":
                continue
            pname = (a.get("ParameterName") or "").split("::")[-1].strip("[]")
            value = self.var_template(a.get("BindedVariableOrParameterName"))
            if pname and value:
                assigned[pname] = value
            else:
                todo.append(
                    Todo(
                        component=ex.name,
                        kind="execute_package",
                        reason=f"parameter {a.get('ParameterName')} is not converted",
                        original=a.get("BindedVariableOrParameterName"),
                    )
                )
        if child is None:
            return self.placeholder(
                ex,
                where,
                todo,
                f"runs package {ref or '?'}, which is not part of this import; import it and "
                "point a job task (or a process task running its flow) at it",
            )
        if child.job_file:
            d: dict[str, Any] = {"type": "job", "job": child.job_file}
            if assigned:
                d["vars"] = assigned
            return d
        args = ["flow", "run", child.flow_file, "--yes"]
        for k, v in assigned.items():
            args += ["--var", f"{k}={v}"]
        todo.append(
            Todo(
                component=ex.name,
                kind="execute_package",
                reason=f"runs the child package's flow {child.flow_file} as a separate run",
            )
        )
        return {"type": "process", "command": "d365", "args": args}

    def script(self, ex: Executable, todo: list[Todo]) -> dict[str, Any]:
        td = ex.task_data
        reads = [n for r in _var_list(td.get("ReadOnlyVariables")) if (n := self.names.resolve(r))]
        writes = [
            n for r in _var_list(td.get("ReadWriteVariables")) if (n := self.names.resolve(r))
        ]
        lang = td.get("Language") or td.get("ScriptLanguage") or "C#"
        source = td.get("ScriptCode")
        low = lang.lower()
        language = "vb" if "basic" in low or low.startswith("vb") else "csharp"
        if source and source.strip():
            from d365tool.scripts.csharp import unsupported_apis

            d: dict[str, Any] = {"type": "script", "language": language, "code": source}
            paths = sorted(set(re.findall(r'@?"([A-Za-z]:\\{1,2}[^"]*)"', source)))
            folders = {}
            for p in paths:
                folder = str(PureWindowsPath(p.replace("\\\\", "\\")).parent)
                if folder not in (".", "\\"):
                    folders[folder.rstrip("\\") + "\\"] = "."
            if folders:
                d["path_map"] = folders
            problems = unsupported_apis(source)
            if problems:
                todo.append(
                    Todo(
                        component=ex.name,
                        kind="script_task",
                        reason="Script Task uses " + ", ".join(problems) + ": rewrite that part",
                    )
                )
            del reads, writes
            return d
        code = "\n".join(
            [
                "def process(rows, ctx):",
                f"    # SSIS Script Task {ex.name!r} ({lang}); its code was not in the package.",
                f"    # Reads: {', '.join(reads) or '-'}; changes: {', '.join(writes) or '-'}.",
                "    # Return a dict of the vars to change.",
                f"    raise NotImplementedError({('port the SSIS Script Task ' + ex.name)!r})",
                "",
            ]
        )
        todo.append(
            Todo(
                component=ex.name,
                kind="script_task",
                reason="Script Task without source code: write its logic (the stub fails)",
            )
        )
        return {"type": "script", "code": code}


def _int(v: str | None) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except ValueError:
        return None


def _var_list(text: str | None) -> list[str]:
    return [p.strip() for p in (text or "").split(",") if p.strip()]


def _item_value(v: str) -> Any:
    typ, _, value = v.partition(":")
    return typed_value(value, typ, "typecode")


def _select_columns(sql: str) -> list[str] | None:
    import sqlglot
    from sqlglot import exp

    try:
        tree = sqlglot.parse_one(sql, read="tsql")
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(tree, exp.Select) or any(isinstance(e, exp.Star) for e in tree.expressions):
        return None
    names = [e.alias_or_name for e in tree.expressions]
    return names if all(names) else None


def _topo(kids: list[Executable], preds: dict[str, list[Precedence]]) -> list[Executable]:
    """Children in an order where every task follows its predecessors (stable)."""
    done: list[Executable] = []
    seen: set[str] = set()
    by = {c.ref_id: c for c in kids}

    def visit(c: Executable, stack: set[str]) -> None:
        if c.ref_id in seen or c.ref_id in stack:
            return
        stack.add(c.ref_id)
        for pc in preds.get(c.ref_id, []):
            visit(by[pc.from_ref], stack)
        stack.discard(c.ref_id)
        seen.add(c.ref_id)
        done.append(c)

    for c in kids:
        visit(c, set())
    return done


_FIRST = ("flow", "name", "type", "description", "enabled", "after", "after_mode")
_LAST = ("tasks", "then", "else", "on_error", "on_success", "on_finish", "origin", "todo")


def _ordered(v: Any) -> Any:
    """Mappings in reading order: name and type first, nested tasks and todos last."""
    if isinstance(v, list):
        return [_ordered(x) for x in v]
    if isinstance(v, dict):
        keys = [k for k in _FIRST if k in v]
        keys += [k for k in v if k not in _FIRST and k not in _LAST]
        keys += [k for k in _LAST if k in v]
        return {k: _ordered(v[k]) for k in keys}
    return v


def dump_flow(flow: Flow, header: str | None = None) -> str:
    data = _ordered(flow.model_dump(mode="json", by_alias=True, exclude_defaults=True))
    body = yaml.dump(
        data,
        Dumper=_Dumper,
        sort_keys=False,
        allow_unicode=True,
        width=4096,
        default_flow_style=False,
    )
    if not header:
        return body
    return "\n".join(f"# {line}".rstrip() for line in header.splitlines()) + "\n\n" + body


def convert_control_flow(
    pkg: Package,
    project: Project,
    job_files: dict[str, str],
    children: dict[str, ChildPackage],
    flow_name: str,
) -> ControlFlowConversion:
    """The package's control flow as a flow. `job_files`: data flow ref id -> job file
    (relative to the flow file); `children`: package file name (lower) -> its outputs."""
    return ControlFlowConverter(pkg, project, job_files, children, flow_name).convert()
