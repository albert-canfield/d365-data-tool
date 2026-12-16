"""Convert one SSIS data flow into a YAML job.

Each component output becomes a relation: a table name plus the columns it carries, keyed
by SSIS lineage id so expressions resolve exactly. Synchronous outputs extend their input
relation (new column names are made unique as "<Component>.<name>", the convention SSIS
itself uses); asynchronous outputs (lookups, sorts, joins, aggregates) select their own
columns. Conditional-split outputs are a pending filter that becomes a destination `when:`
or a WHERE clause on the next step.
"""

from __future__ import annotations

import contextvars
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Any

import yaml

from d365tool.importers.ssis import kinds
from d365tool.importers.ssis.expressions import (
    ANY,
    BOOL,
    DATE,
    GUID,
    NUM,
    Untranslatable,
    kind_of,
    quote_ident,
    sql_string,
    translate,
)
from d365tool.importers.ssis.inventory import Column, Component, Executable, Package, Port
from d365tool.importers.ssis.scripts import analyse
from d365tool.jobs.expressions import compile_expression
from d365tool.jobs.models import (
    ColumnMap,
    CsvSource,
    DataverseDestination,
    DataverseSource,
    DestinationOutput,
    Errors,
    FileDestination,
    Job,
    KeyFilter,
    Match,
    Options,
    Origin,
    Step,
    Todo,
    XlsxSource,
)
from d365tool.write.spec import MAX_BATCH_SIZE, MAX_CONCURRENCY

q = quote_ident


def slug(text: str, sep: str = "_") -> str:
    s = re.sub(r"[^A-Za-z0-9]+", sep, text).strip(sep).lower()
    if not s or s[0].isdigit():
        s = f"t{sep}{s}"
    return s


_files_folder: contextvars.ContextVar[str] = contextvars.ContextVar(
    "ssis_files_folder", default="."
)


@contextmanager
def files_folder(rel: str) -> Iterator[None]:
    """Inside the block, package paths are re-rooted in `rel` (the project's files folder,
    relative to the folder the job files are written to; '.' is that folder itself)."""
    token = _files_folder.set(rel.rstrip("/") or ".")
    try:
        yield
    finally:
        _files_folder.reset(token)


def local_folder() -> str:
    """Where hard-coded package folders go, relative to the job file."""
    return _files_folder.get()


def local_path(path: str | None) -> str | None:
    """A Windows path from the package, re-rooted in the files folder (next to the job file
    when that is '.')."""
    if not path:
        return None
    pre = _files_folder.get()
    name = PureWindowsPath(path).name
    return f"./{name}" if pre == "." else f"{pre}/{name}"


def clean_text(s: str) -> str:
    """Normalise line endings and trailing spaces (keeps YAML block style possible)."""
    lines = s.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip("\n")


@dataclass
class Rel:
    table: str
    cols: dict[str, str] = field(default_factory=dict)  # lineage -> column name
    kinds: dict[str, str] = field(default_factory=dict)  # lineage -> value kind
    when: str | None = None
    label: str = ""
    sort: list[str] = field(default_factory=list)  # lineage ids of the sort keys

    def copy(self, **kw: Any) -> Rel:
        r = Rel(self.table, dict(self.cols), dict(self.kinds), self.when, self.label, self.sort)
        for k, v in kw.items():
            setattr(r, k, v)
        return r

    def add(self, lineage: str, name: str, kind: str, owner: str) -> str:
        taken = {n.lower() for n in self.cols.values()}
        final = name
        if final.lower() in taken:
            final = f"{owner}.{name}"
        i = 2
        while final.lower() in taken:
            final = f"{owner}.{name} ({i})"
            i += 1
        self.cols[lineage] = final
        self.kinds[lineage] = kind
        return final


@dataclass
class ComponentResult:
    name: str
    kind: str
    status: str  # converted | partial | todo | skipped
    detail: str = ""


@dataclass
class MappingRow:
    destination: str
    target: str
    field: str
    source: str
    how: str


@dataclass
class FlowConversion:
    job: Job
    components: list[ComponentResult]
    mappings: list[MappingRow]
    scripts: dict[str, str]  # relative file name -> source code
    connections: list[str]
    features: list[str]


class FlowConverter:
    def __init__(self, pkg: Package, ex: Executable, job_name: str, script_dir: str):
        assert ex.data_flow is not None
        self.pkg = pkg
        self.ex = ex
        self.df = ex.data_flow
        self.job_name = job_name
        self.script_dir = script_dir
        self.rels: dict[str, Rel] = {}
        self.upstream = {end: start for start, end in self.df.paths}
        self.consumers: dict[str, list[tuple[Component, Port]]] = {}
        self.port_comp: dict[str, Component] = {}
        self.input_lineage: dict[str, str] = {}
        self.sources: dict[str, Any] = {}
        self.steps: list[Step] = []
        self.destinations: list[Any] = []
        self.todos: list[Todo] = []
        self.results: list[ComponentResult] = []
        self.mappings: list[MappingRow] = []
        self.scripts: dict[str, str] = {}
        self.names: set[str] = set()
        self.vars: set[str] = set()
        self.connections: set[str] = set()
        self.features: set[str] = set()
        self._materialized: dict[int, Rel] = {}
        for c in self.df.components:
            for p in c.inputs + c.outputs:
                self.port_comp[p.ref_id] = c
            for p in c.inputs:
                for col in p.columns:
                    self.input_lineage[col.ref_id] = col.lineage_id
        for c in self.df.components:
            for p in c.inputs:
                start = self.upstream.get(p.ref_id)
                if start:
                    self.consumers.setdefault(start, []).append((c, p))

    # Helpers

    def unique(self, base: str) -> str:
        name, i = base, 2
        while name.lower() in self.names:
            name = f"{base}_{i}"
            i += 1
        self.names.add(name.lower())
        return name

    def order(self) -> list[Component]:
        deps: dict[str, set[str]] = {c.ref_id: set() for c in self.df.components}
        by_slug = {slug(c.name): c.ref_id for c in self.df.components}
        for c in self.df.components:
            for p in c.inputs:
                start = self.upstream.get(p.ref_id)
                if start and start in self.port_comp:
                    deps[c.ref_id].add(self.port_comp[start].ref_id)
            marker = sql_marker(c)
            if marker:
                for t in marker["reads"]:
                    if t in by_slug and by_slug[t] != c.ref_id:
                        deps[c.ref_id].add(by_slug[t])
        done: list[Component] = []
        seen: set[str] = set()
        by_ref = {c.ref_id: c for c in self.df.components}

        def visit(ref: str, trail: set[str]) -> None:
            if ref in seen or ref in trail:
                return
            for d in sorted(deps[ref]):
                visit(d, trail | {ref})
            seen.add(ref)
            done.append(by_ref[ref])

        for c in sorted(self.df.components, key=lambda c: c.name.lower()):
            visit(c.ref_id, set())
        return done

    def main_input(self, c: Component) -> Port | None:
        return c.inputs[0] if c.inputs else None

    def main_outputs(self, c: Component) -> list[Port]:
        return [o for o in c.outputs if not o.is_error]

    def error_output(self, c: Component) -> Port | None:
        return next((o for o in c.outputs if o.is_error), None)

    def connected(self, port: Port) -> bool:
        return bool(self.consumers.get(port.ref_id))

    def input_rel(self, port: Port | None) -> Rel | None:
        if port is None:
            return None
        start = self.upstream.get(port.ref_id)
        return self.rels.get(start) if start else None

    def lineage_of(self, ref: str) -> str:
        ref = ref.strip()
        if ref.startswith("#{") and ref.endswith("}"):
            ref = ref[2:-1]
        return self.input_lineage.get(ref, ref)

    def resolver(self, rel: Rel) -> Callable[[str, bool], tuple[str, str]]:
        def resolve(ref: str, by_lineage: bool) -> tuple[str, str]:
            if by_lineage:
                lin = self.lineage_of(ref)
                if lin in rel.cols:
                    return q(rel.cols[lin]), rel.kinds.get(lin, ANY)
                tail = re.search(r"\.Columns\[([^\]]*)\]$", ref)
                if tail:
                    return resolve(tail.group(1), False)
                raise Untranslatable(f"column {ref} is not available here")
            for lin, name in rel.cols.items():
                if name == ref:
                    return q(name), rel.kinds.get(lin, ANY)
            for lin, name in rel.cols.items():
                if name.lower() == ref.lower():
                    return q(name), rel.kinds.get(lin, ANY)
            raise Untranslatable(f"column [{ref}] is not available here")

        return resolve

    def expr(self, props: dict[str, str], rel: Rel) -> tuple[str, str]:
        src = props.get("Expression") or props.get("FriendlyExpression") or ""
        sql, kind = translate(src, self.resolver(rel))
        self.vars.update(re.findall(r":([A-Za-z_]\w*)", sql))
        return sql, kind

    @staticmethod
    def friendly(props: dict[str, str]) -> str:
        return props.get("FriendlyExpression") or props.get("Expression") or ""

    def job_expr(self, props: dict[str, str], rel: Rel) -> tuple[str, str] | None:
        """(expression text, kind) when the job expression language reads the SSIS
        expression exactly as the importer translates it; None otherwise."""
        text = props.get("FriendlyExpression") or ""
        if not text or rel.when:
            return None
        try:
            theirs, kind = self.expr(props, rel)
            kinds = {rel.cols[lin]: k for lin, k in rel.kinds.items() if lin in rel.cols}
            ours, _ = compile_expression(text, list(rel.cols.values()), None, kinds)
        except Untranslatable:
            return None
        return (text, kind) if ours == theirs else None

    @staticmethod
    def from_sql(c: Component) -> bool:
        return (c.description or "").rstrip().endswith(FROM_SQL)

    def add_transform(self, name: str, transform: dict[str, Any], c: Component) -> None:
        self.steps.append(
            Step.model_validate({"name": name, "transform": transform, "description": c.name})
        )
        self.feature("transform")

    def where(self, rel: Rel) -> str:
        if not rel.when:
            return ""
        comment = f"-- rows from {rel.label}\n" if rel.label else ""
        return f"\n{comment}WHERE {rel.when}"

    def materialize(self, rel: Rel) -> Rel:
        """A table holding exactly the relation's rows (applies a pending filter)."""
        if not rel.when:
            return rel
        key = id(rel)
        if key not in self._materialized:
            name = self.unique(slug(rel.label or rel.table))
            self.steps.append(Step(name=name, sql=f"SELECT *\nFROM {rel.table}{self.where(rel)}"))
            self._materialized[key] = rel.copy(table=name, when=None, label="")
        return self._materialized[key]

    def todo(self, c: Component, kind: str, reason: str, original: str | None = None) -> None:
        self.todos.append(
            Todo(component=c.name, kind=kind, reason=reason, original=original or None)
        )

    def result(self, c: Component, status: str, detail: str = "") -> None:
        self.results.append(ComponentResult(c.name, kinds.kind(c), status, detail))

    def feature(self, name: str) -> None:
        self.features.add(name)

    # Conversion

    def run(self) -> FlowConversion:
        handlers: dict[str, Callable[[Component], None]] = {
            "dataverse_source": self.dataverse_source,
            "flat_file_source": self.flat_file_source,
            "excel_source": self.excel_source,
            "derived_column": self.derived_column,
            "conditional_split": self.conditional_split,
            "multicast": self.multicast,
            "sort": self.sort,
            "merge_join": self.merge_join,
            "aggregate": self.aggregate,
            "union_all": self.union_all,
            "data_conversion": self.data_conversion,
            "row_count": self.row_count,
            "pivot": self.pivot,
            "unpivot": self.unpivot,
            "service_lookup": self.service_lookup,
            "dataverse_destination": self.dataverse_destination,
            "flat_file_destination": self.file_destination,
            "excel_destination": self.file_destination,
            "script": self.script,
            "lookup": self.std_lookup,
            "copy_column": self.copy_column,
            "character_map": self.character_map,
            "audit": self.audit,
            "fuzzy_lookup": self.fuzzy_lookup,
            "fuzzy_grouping": self.fuzzy_grouping,
            "scd": self.scd,
            "row_sampling": self.sampling,
            "percentage_sampling": self.sampling,
            "oledb_source": self.external_source,
            "ado_source": self.external_source,
            "oledb_destination": self.external_destination,
            "ado_destination": self.external_destination,
            "kingswaysoft_json": self.captured,
            "kingswaysoft_http": self.captured,
            "kingswaysoft_other": self.captured,
        }
        for c in self.order():
            k = kinds.kind(c)
            self.feature(k)
            for ref in c.connections.values():
                cm = self.pkg.connection(ref)
                if cm and cm.creation_name.upper() not in ("FILE", "FLATFILE"):
                    self.connections.add(cm.name)
            if c.inputs and all(self.input_rel(p) is None for p in c.inputs):
                self.result(c, "skipped", "input not connected")
                continue
            handler = handlers.get(k)
            try:
                if handler is None:
                    self.placeholder(
                        c, f"{kinds.LABELS.get(k, k)} ({c.type_name}) is not converted"
                    )
                else:
                    handler(c)
            except Untranslatable as e:
                self.placeholder(c, str(e))
        job = Job(
            job=self.job_name,
            description=self.ex.description if self.ex.description != "Data Flow Task" else None,
            profile="<set me>",
            enabled=not self.ex.disabled,
            origin=Origin(package=self.pkg.path.name, executable=self.ex.name),
            vars=self.job_vars(),
            sources=self.sources,
            steps=self.steps,
            destinations=self.destinations,
            todo=self.todos,
        )
        return FlowConversion(
            job,
            self.results,
            self.mappings,
            self.scripts,
            sorted(self.connections),
            sorted(self.features),
        )

    def job_vars(self) -> dict[str, Any]:
        """Values of the variables and parameters the converted SQL uses (`:name`)."""
        found: dict[str, Any] = {}
        for v in self.pkg.variables:
            if v.name in self.vars and v.name not in found:
                found[v.name] = typed_value(v.value, v.data_type, "vartype")
                if v.expression:
                    self.todos.append(
                        Todo(
                            component=f"{v.namespace}::{v.name}",
                            kind="variable_expression",
                            reason=f"variable {v.name} is computed by an expression; "
                            "the job uses its design-time value",
                            original=v.expression,
                        )
                    )
        for scope, params, codes in (
            ("Package", self.pkg.parameters, "vartype"),
            ("Project", self.pkg.project_parameters, "typecode"),
        ):
            for prm in params:
                if prm.name in self.vars and prm.name not in found:
                    if prm.sensitive:
                        found[prm.name] = ""
                        self.todos.append(
                            Todo(
                                component=f"${scope}::{prm.name}",
                                kind="sensitive_parameter",
                                reason="sensitive parameter: its value is not imported",
                            )
                        )
                    else:
                        found[prm.name] = typed_value(prm.value, prm.data_type, codes)
        for name in sorted(self.vars - set(found)):
            found[name] = ""
        return found

    def placeholder(self, c: Component, reason: str, original: str | None = None) -> None:
        """Keep the job's table graph intact around a component we cannot convert."""
        self.todo(c, kinds.kind(c), reason, original)
        up = self.input_rel(self.main_input(c))
        for out in self.main_outputs(c):
            name = self.unique(slug(c.name if len(self.main_outputs(c)) == 1 else out.name))
            if up is not None and out.sync_input:
                rel = up.copy(table=name, when=None, label="")
                new = [
                    (col, rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name))
                    for col in out.columns
                ]
                extra = "".join(f",\n       NULL AS {q(n)}" for _, n in new)
                sql = f"SELECT *{extra}\nFROM {up.table}{self.where(up)}"
            else:
                rel = Rel(name)
                cols = [
                    rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
                    for col in out.columns
                ]
                select = ",\n       ".join(f"NULL AS {q(n)}" for n in cols) or "NULL AS todo"
                frm = f"\nFROM {up.table}{self.where(up)}" if up is not None else "\nWHERE 0"
                sql = f"SELECT {select}{frm}"
            self.steps.append(
                Step(name=name, sql=sql, description=c.name, todo=[f"placeholder: {reason}"])
            )
            self.rels[out.ref_id] = rel
        self.result(c, "todo", reason)

    # Sources

    def _output_rel(self, table: str, out: Port, owner: str) -> Rel:
        rel = Rel(table)
        for col in out.columns:
            rel.add(col.lineage_id, col.name, kind_of(col.data_type), owner)
            if col.sort_key:
                rel.sort.append(col.lineage_id)
        return rel

    def dataverse_source(self, c: Component) -> None:
        p = c.properties
        out = self.main_outputs(c)[0]
        name = self.unique(slug(c.name))
        fetch = clean_text(p.get("FetchXML") or "")
        detail = ""
        if p.get("SourceType", "1") != "1" or not fetch:
            entity = p.get("SourceEntity") or ""
            if not entity:
                raise Untranslatable(f"Dataverse source type {p.get('SourceType')} not supported")
            attrs = "".join(
                f'\n    <attribute name="{col.external or col.name}" />' for col in out.columns
            )
            fetch = f'<fetch>\n  <entity name="{entity}">{attrs}\n  </entity>\n</fetch>'
            detail = f"entity source {entity} rewritten as FetchXML"
        else:
            try:
                root = ET.fromstring(fetch)
                ent = root.find("entity")
                detail = f"FetchXML on {ent.get('name') if ent is not None else '?'}"
            except ET.ParseError:
                self.todo(c, "dataverse_source", "FetchXML does not parse", fetch)
        if (p.get("MaxRowsReturned") or "0") not in ("", "0"):
            detail += f"; KingswaySoft row cap {p['MaxRowsReturned']} (not carried over)"
        self.sources[name] = DataverseSource(
            type="dataverse",
            description=c.name,
            fetchxml=fetch,
            columns=[col.name for col in out.columns],
        )
        self.rels[out.ref_id] = self._output_rel(name, out, c.name)
        self.feature("fetchxml")
        self.result(c, "converted", detail)

    def _file_path(self, c: Component, prop: str) -> tuple[str | None, str | None]:
        raw = c.properties.get(prop)
        if not raw:
            for ref in c.connections.values():
                cm = self.pkg.connection(ref)
                if cm and cm.path:
                    raw = cm.path
                    break
        return local_path(raw), raw

    @staticmethod
    def _delimiter(v: str | None) -> str:
        v = (v or ",").strip()
        low = v.lower()
        if low.startswith("tab") or v == "{t}":
            return "\t"
        if low.startswith("semicolon"):
            return ";"
        if low.startswith("vertical bar") or low.startswith("pipe"):
            return "|"
        if low.startswith("comma"):
            return ","
        return v[:1] or ","

    def flat_file_source(self, c: Component) -> None:
        p = c.properties
        out = self.main_outputs(c)[0]
        name = self.unique(slug(c.name))
        path, raw = self._file_path(c, "SourceFilePath")
        if p.get("Variable"):
            self.todo(c, "flat_file_source", f"file path comes from variable {p['Variable']}")
        qual = p.get("TextQualifier") or ""
        self.sources[name] = CsvSource(
            type="csv",
            path=path or "./input.csv",
            description=f"{c.name} (SSIS path: {raw})" if raw else c.name,
            delimiter=self._delimiter(p.get("ColumnDelimiter")),
            header=(p.get("FirstRowHasHeader", "true").lower() == "true"),
            quote=_quote(qual),
            encoding=kinds.CODEPAGES.get(p.get("CodePage", ""), "utf-8"),
            skip_rows=int(p.get("SkipFirstNRows") or 0),
            empty_as_null=(p.get("NullifyEmptyStrings", "false").lower() == "true"),
            trim=(p.get("TrimPadding", "false").lower() == "true"),
            skip_empty_rows=(p.get("SkipEmptyRows", "true").lower() == "true"),
            columns=[col.name for col in out.columns],
        )
        self.rels[out.ref_id] = self._output_rel(name, out, c.name)
        self.result(c, "converted", f"CSV {path}")

    def excel_source(self, c: Component) -> None:
        out = self.main_outputs(c)[0]
        name = self.unique(slug(c.name))
        path, raw = self._file_path(c, "SourceFilePath")
        self.sources[name] = XlsxSource(
            type="xlsx",
            path=path or "./input.xlsx",
            description=f"{c.name} (SSIS path: {raw})" if raw else c.name,
            sheet=c.properties.get("WorkSheetName") or None,
            header_row=max(int(c.properties.get("ColumnNameRow") or 1), 1),
            columns=[col.name for col in out.columns],
        )
        self.rels[out.ref_id] = self._output_rel(name, out, c.name)
        self.result(c, "converted", f"Excel {path}")

    # Transformations

    def derived_column(self, c: Component) -> None:
        up = self.input_rel(self.main_input(c))
        assert up is not None
        if self._derived_transform(c, up):
            return
        name = self.unique(slug(c.name))
        rel = up.copy(table=name, when=None, label="")
        status, notes = "converted", []
        replaced: dict[str, str] = {}
        inp = self.main_input(c)
        for col in inp.columns if inp else []:
            if "Expression" in col.properties or "FriendlyExpression" in col.properties:
                try:
                    sql, _ = self.expr(col.properties, up)
                except Untranslatable as e:
                    sql, status = "NULL", "partial"
                    notes.append(f"{col.name}: {e}")
                    self.todo(c, "expression", f"{col.name}: {e}", self.friendly(col.properties))
                replaced[col.lineage_id] = sql
        new: list[tuple[str, str]] = []
        for out in self.main_outputs(c):
            for col in out.columns:
                if (
                    "Expression" not in col.properties
                    and "FriendlyExpression" not in col.properties
                ):
                    continue
                try:
                    sql, kind = self.expr(col.properties, up)
                except Untranslatable as e:
                    sql, kind, status = "NULL", ANY, "partial"
                    notes.append(f"{col.name}: {e}")
                    self.todo(c, "expression", f"{col.name}: {e}", self.friendly(col.properties))
                declared = kind_of(col.data_type)
                new.append(
                    (
                        sql,
                        rel.add(
                            col.lineage_id, col.name, declared if declared != ANY else kind, c.name
                        ),
                    )
                )
        if replaced:
            items = [
                f"{inline(replaced[lin], 7)} AS {q(n)}" if lin in replaced else q(n)
                for lin, n in up.cols.items()
            ]
        else:
            items = ["*"]
        items += [f"{inline(sql, 7)} AS {q(n)}" for sql, n in new]
        sql = "SELECT " + ",\n       ".join(items) + f"\nFROM {up.table}{self.where(up)}"
        self.steps.append(Step(name=name, sql=sql, description=c.name))
        for out in self.main_outputs(c):
            self.rels[out.ref_id] = rel
        self.result(c, status, "; ".join(notes) or f"{len(new) + len(replaced)} expression(s)")

    def _derived_transform(self, c: Component, up: Rel) -> bool:
        if self.from_sql(c):
            return False
        if up.when:
            return False
        columns: dict[str, str] = {}
        inp = self.main_input(c)
        for col in inp.columns if inp else []:
            if "Expression" in col.properties or "FriendlyExpression" in col.properties:
                got = self.job_expr(col.properties, up)
                if got is None or col.lineage_id not in up.cols:
                    return False
                columns[up.cols[col.lineage_id]] = got[0]
        taken = {n.lower() for n in up.cols.values()}
        new: list[tuple[Column, str]] = []
        for out in self.main_outputs(c):
            for col in out.columns:
                if (
                    "Expression" not in col.properties
                    and "FriendlyExpression" not in col.properties
                ):
                    continue
                got = self.job_expr(col.properties, up)
                if got is None or col.name.lower() in taken:
                    return False
                taken.add(col.name.lower())
                columns[col.name] = got[0]
                declared = kind_of(col.data_type)
                new.append((col, declared if declared != ANY else got[1]))
        if not columns:
            return False
        name = self.unique(slug(c.name))
        rel = up.copy(table=name, when=None, label="")
        for col, kind in new:
            rel.add(col.lineage_id, col.name, kind, c.name)
        self.add_transform(
            name, {"type": "derived_column", "input": up.table, "columns": columns}, c
        )
        for out in self.main_outputs(c):
            self.rels[out.ref_id] = rel
        self.result(c, "converted", f"derived column transform ({len(columns)} expression(s))")
        return True

    def _split_transform(self, c: Component, up: Rel) -> bool:
        if self.from_sql(c):
            return False
        outs = self.main_outputs(c)
        if up.when or any(o.name == c.name for o in outs):
            return False
        # A split read through one output is a filter: it stays a `when:` / WHERE.
        if sum(1 for o in outs if self.connected(o)) < 2:
            return False
        conditional = sorted(
            (o for o in outs if o.properties.get("IsDefaultOut") != "true"),
            key=lambda o: int(o.properties.get("EvaluationOrder") or 0),
        )
        default = next((o for o in outs if o.properties.get("IsDefaultOut") == "true"), None)
        items, used = [], set()
        for o in conditional:
            got = self.job_expr(o.properties, up)
            oname = slug(o.name)
            if got is None or oname in used:
                return False
            used.add(oname)
            items.append((o, oname, got[0]))
        if not items:
            return False
        dname = "default"
        if default is not None and default.name != "Conditional Split Default Output":
            dname = slug(default.name)
        if dname in used:
            return False
        name = self.unique(slug(c.name))
        tables = [f"{name}__{n}" for _, n, _ in items] + [f"{name}__{dname}"]
        if any(t.lower() in self.names for t in tables):
            return False
        self.names.update(t.lower() for t in tables)
        t: dict[str, Any] = {
            "type": "conditional_split",
            "input": up.table,
            "outputs": [{"name": n, "condition": cond} for _, n, cond in items],
        }
        if dname != "default":
            t["default_output"] = dname
        self.add_transform(name, t, c)
        for o, n, _ in items:
            self.rels[o.ref_id] = up.copy(table=f"{name}__{n}", when=None, label="")
        if default is not None:
            self.rels[default.ref_id] = up.copy(table=f"{name}__{dname}", when=None, label="")
        err = self.error_output(c)
        if err and self.connected(err):
            self.todo(
                c, "error_output", "rows that fail a condition were redirected; not converted"
            )
        self.result(c, "converted", f"conditional split transform ({len(items)} condition(s))")
        return True

    def conditional_split(self, c: Component) -> None:
        up = self.input_rel(self.main_input(c))
        assert up is not None
        if self._split_transform(c, up):
            return
        outs = self.main_outputs(c)
        conditional = sorted(
            (o for o in outs if o.properties.get("IsDefaultOut") != "true"),
            key=lambda o: int(o.properties.get("EvaluationOrder") or 0),
        )
        prior: list[str] = []
        status, notes = "converted", []
        for o in conditional:
            try:
                cond, _ = self.expr(o.properties, up)
            except Untranslatable as e:
                cond, status = "0", "partial"
                notes.append(f"{o.name}: {e}")
                self.todo(c, "condition", f"output {o.name}: {e}", self.friendly(o.properties))
            rel = self._split_rel(up, c, o, [cond, *(_not(p) for p in prior)])
            # An output named like its component is a named table (`d365 ssis export`).
            self.rels[o.ref_id] = self.materialize(rel) if o.name == c.name else rel
            prior.append(cond)
        for o in outs:
            if o.properties.get("IsDefaultOut") == "true":
                self.rels[o.ref_id] = self._split_rel(up, c, o, [_not(p) for p in prior])
        err = self.error_output(c)
        if err and self.connected(err):
            self.todo(
                c, "error_output", "rows that fail a condition were redirected; not converted"
            )
        self.result(c, status, "; ".join(notes) or f"{len(conditional)} condition(s)")

    def _split_rel(self, up: Rel, c: Component, o: Port, parts: list[str]) -> Rel:
        if up.when:
            parts = [up.when, *parts]
        if len(parts) > 1:
            parts = [f"({p})" if top_level_or(p) else p for p in parts]
        when = "\n  AND ".join(parts) if parts else None
        label = c.name if o.name == c.name else f"{c.name} -> {o.name}"
        return up.copy(when=when, label=label)

    def multicast(self, c: Component) -> None:
        up = self.input_rel(self.main_input(c))
        assert up is not None
        outs = self.main_outputs(c)
        for o in outs:
            self.rels[o.ref_id] = up
        used = sum(1 for o in outs if self.connected(o))
        self.result(c, "converted", f"{used} consumer(s) read the same table")

    def _async_select(
        self, up: Rel, out: Port, source_of: Callable[[Column], str | None]
    ) -> tuple[list[str], Rel, str]:
        name = self.unique(slug(self.port_comp[out.ref_id].name))
        rel = Rel(name)
        items: list[str] = []
        for col in out.columns:
            lin = source_of(col)
            n = rel.add(
                col.lineage_id, col.name, kind_of(col.data_type), self.port_comp[out.ref_id].name
            )
            if lin and lin in up.cols:
                src = up.cols[lin]
                items.append(q(src) if src == n else f"{q(src)} AS {q(n)}")
                rel.kinds[col.lineage_id] = up.kinds.get(lin, rel.kinds[col.lineage_id])
            else:
                items.append(f"NULL AS {q(n)}")
        return items, rel, name

    def _sort_transform(self, c: Component, inp: Port, up: Rel, out: Port) -> bool:
        if self.from_sql(c):
            return False
        if up.when:
            return False
        src_of = {
            col.lineage_id: self.lineage_of(col.properties.get("SortColumnId", ""))
            for col in out.columns
        }
        if sorted(src_of.values()) != sorted(up.cols) or any(
            up.cols.get(lin) != col.name for col in out.columns for lin in [src_of[col.lineage_id]]
        ):
            return False
        keys = []
        for col in inp.columns:
            pos = int(col.properties.get("NewSortKeyPosition") or 0)
            if pos:
                if (
                    int(col.properties.get("NewComparisonFlags") or 0)
                    or col.lineage_id not in up.cols
                ):
                    return False
                keys.append((abs(pos), pos < 0, up.cols[col.lineage_id]))
        if not keys:
            return False
        keys.sort()
        name = self.unique(slug(c.name))
        t: dict[str, Any] = {
            "type": "sort",
            "input": up.table,
            "by": [n + (" desc" if desc else "") for _, desc, n in keys],
        }
        if c.properties.get("EliminateDuplicates") == "true":
            t["remove_duplicates"] = True
        self.add_transform(name, t, c)
        rel = Rel(name)
        for col in out.columns:
            rel.add(col.lineage_id, col.name, up.kinds.get(src_of[col.lineage_id], ANY), c.name)
        by_name = {n: lin for lin, n in rel.cols.items()}
        rel.sort = [by_name[n] for _, _, n in keys]
        self.rels[out.ref_id] = rel
        self.result(c, "converted", f"sort transform ({len(keys)} key(s))")
        return True

    def sort(self, c: Component) -> None:
        inp = self.main_input(c)
        up = self.input_rel(inp)
        assert up is not None and inp is not None
        out = self.main_outputs(c)[0]
        if self._sort_transform(c, inp, up, out):
            return
        items, rel, name = self._async_select(
            up, out, lambda col: self.lineage_of(col.properties.get("SortColumnId", ""))
        )
        keys = []
        for col in inp.columns:
            pos = int(col.properties.get("NewSortKeyPosition") or 0)
            if pos:
                keys.append((abs(pos), pos < 0, col))
        keys.sort(key=lambda k: k[0])
        order = []
        for _, desc, col in keys:
            n = up.cols.get(col.lineage_id, col.name)
            flags = int(col.properties.get("NewComparisonFlags") or 0)
            order.append(
                q(n) + (" COLLATE NOCASE" if flags & 1 else "") + (" DESC" if desc else "")
            )
        distinct = "DISTINCT " if c.properties.get("EliminateDuplicates") == "true" else ""
        sql = f"SELECT {distinct}" + ",\n       ".join(items) + f"\nFROM {up.table}{self.where(up)}"
        if order:
            sql += "\nORDER BY " + ", ".join(order)
        self.steps.append(Step(name=name, sql=sql, description=c.name))
        out_by_src = {
            self.lineage_of(col.properties.get("SortColumnId", "")): col.lineage_id
            for col in out.columns
        }
        rel.sort = [out_by_src[k[2].lineage_id] for k in keys if k[2].lineage_id in out_by_src]
        self.rels[out.ref_id] = rel
        self.result(
            c, "converted", f"ORDER BY {len(order)} key(s)" + (", DISTINCT" if distinct else "")
        )

    def merge_join(self, c: Component) -> None:
        if len(c.inputs) != 2:
            raise Untranslatable("merge join needs two inputs")
        left_port = next((p for p in c.inputs if "left" in p.name.lower()), c.inputs[0])
        right_port = next((p for p in c.inputs if p is not left_port), c.inputs[1])
        lrel, rrel = self.input_rel(left_port), self.input_rel(right_port)
        if lrel is None or rrel is None:
            raise Untranslatable("merge join input not connected")
        lrel, rrel = self.materialize(lrel), self.materialize(rrel)
        n = int(c.properties.get("NumKeyColumns") or 0)
        if len(lrel.sort) < n or len(rrel.sort) < n:
            raise Untranslatable("merge join inputs are not sorted on the join keys")
        join = kinds.JOIN.get(c.properties.get("JoinType", "2"), "INNER")
        if self._merge_transform(c, left_port, right_port, lrel, rrel, n, join):
            return
        eq = "IS" if c.properties.get("TreatNullsAsEqual", "true") == "true" else "="
        on = "\n  AND ".join(
            f"l.{q(lrel.cols[a])} {eq} r.{q(rrel.cols[b])}"
            for a, b in zip(lrel.sort[:n], rrel.sort[:n], strict=True)
        )
        side = {left_port.ref_id: ("l", lrel), right_port.ref_id: ("r", rrel)}
        col_port = {col.ref_id: p.ref_id for p in (left_port, right_port) for col in p.columns}
        out = self.main_outputs(c)[0]
        name = self.unique(slug(c.name))
        rel = Rel(name)
        items = []
        for col in out.columns:
            ref = col.properties.get("InputColumnID", "").strip()
            ref = ref[2:-1] if ref.startswith("#{") else ref
            nm = rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
            if ref in col_port:
                alias, srel = side[col_port[ref]]
                src = srel.cols.get(self.input_lineage.get(ref, ""))
                if src:
                    items.append(f"{alias}.{q(src)}" + ("" if src == nm else f" AS {q(nm)}"))
                    continue
            items.append(f"NULL AS {q(nm)}")
        for col in sorted((x for x in out.columns if x.sort_key), key=lambda x: abs(x.sort_key)):
            if col.lineage_id not in rel.sort:
                rel.sort.append(col.lineage_id)
        sql = (
            "SELECT "
            + ",\n       ".join(items)
            + f"\nFROM {lrel.table} l\n{join} JOIN {rrel.table} r\n  ON {on}"
        )
        self.steps.append(Step(name=name, sql=sql, description=c.name))
        self.rels[out.ref_id] = rel
        self.result(c, "converted", f"{join} JOIN on {n} key(s)")

    def _merge_transform(
        self, c: Component, lp: Port, rp: Port, lrel: Rel, rrel: Rel, n: int, join: str
    ) -> bool:
        if self.from_sql(c):
            return False
        side = {col.ref_id: ("l", lrel) for col in lp.columns}
        side |= {col.ref_id: ("r", rrel) for col in rp.columns}
        out = self.main_outputs(c)[0]
        left, right, seen = [], [], set()
        rel = Rel("")
        for col in out.columns:
            ref = col.properties.get("InputColumnID", "").strip()
            ref = ref[2:-1] if ref.startswith("#{") else ref
            if ref not in side:
                return False
            which, srel = side[ref]
            src = srel.cols.get(self.input_lineage.get(ref, ""))
            if src is None or src != col.name or col.name.lower() in seen:
                return False
            seen.add(col.name.lower())
            (left if which == "l" else right).append(col.name)
        if [x.lower() for x in left] + [x.lower() for x in right] != [
            x.lower() for x in (left + right)
        ]:
            return False
        name = self.unique(slug(c.name))
        t: dict[str, Any] = {
            "type": "merge_join",
            "left": lrel.table,
            "right": rrel.table,
            "join": {"FULL OUTER": "full", "LEFT": "left"}.get(join, "inner"),
            "keys": {
                lrel.cols[a]: rrel.cols[b]
                for a, b in zip(lrel.sort[:n], rrel.sort[:n], strict=True)
            },
            "left_columns": left,
            "right_columns": right,
        }
        if c.properties.get("TreatNullsAsEqual", "true") == "true":
            t["nulls_equal"] = True
        self.add_transform(name, t, c)
        rel = Rel(name)
        for col in out.columns:
            rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
        for col in sorted((x for x in out.columns if x.sort_key), key=lambda x: abs(x.sort_key)):
            rel.sort.append(col.lineage_id)
        self.rels[out.ref_id] = rel
        self.result(c, "converted", f"merge join transform ({t['join']}, {n} key(s))")
        return True

    def _aggregate_transform(self, c: Component, up: Rel, out: Port) -> bool:
        if self.from_sql(c):
            return False
        if up.when:
            return False
        group, aggs, names = [], [], set()
        for col in out.columns:
            agg = kinds.AGGREGATE.get(col.properties.get("AggregationType", "0"), "group_by")
            lin = self.lineage_of(col.properties.get("AggregationColumnId", ""))
            src = up.cols.get(lin)
            if col.name.lower() in names:
                return False
            names.add(col.name.lower())
            if agg == "group_by":
                if src is None or src != col.name:
                    return False
                group.append(src)
            elif agg == "count_all":
                aggs.append({"name": col.name, "function": "count_all"})
            elif src is None:
                return False
            else:
                aggs.append({"name": col.name, "function": agg, "column": src})
        if (
            group
            and aggs
            and out.columns
            and kinds.AGGREGATE.get(out.columns[0].properties.get("AggregationType", "0"))
            != "group_by"
        ):
            return False  # group-by columns must come first, as the transform outputs them
        name = self.unique(slug(c.name))
        t: dict[str, Any] = {"type": "aggregate", "input": up.table}
        if group:
            t["group_by"] = group
        if aggs:
            t["aggregations"] = aggs
        self.add_transform(name, t, c)
        rel = Rel(name)
        for col in out.columns:
            lin = self.lineage_of(col.properties.get("AggregationColumnId", ""))
            rel.add(col.lineage_id, col.name, up.kinds.get(lin, kind_of(col.data_type)), c.name)
        self.rels[out.ref_id] = rel
        self.result(c, "converted", "aggregate transform")
        return True

    def aggregate(self, c: Component) -> None:
        up = self.input_rel(self.main_input(c))
        assert up is not None
        outs = self.main_outputs(c)
        if len(outs) == 1 and self._aggregate_transform(c, up, outs[0]):
            return
        for out in outs:
            base = slug(c.name if len(outs) == 1 else f"{c.name} {out.name}")
            name = self.unique(base)
            rel = Rel(name)
            items, group = [], []
            for col in out.columns:
                agg = kinds.AGGREGATE.get(col.properties.get("AggregationType", "0"), "group_by")
                lin = self.lineage_of(col.properties.get("AggregationColumnId", ""))
                nm = rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
                src = q(up.cols[lin]) if lin in up.cols else None
                if agg == "count_all":
                    e = "count(*)"
                elif src is None:
                    raise Untranslatable(f"aggregate column {col.name} has no source column")
                elif agg == "group_by":
                    e = src
                    group.append(src)
                elif agg == "count_distinct":
                    e = f"count(DISTINCT {src})"
                else:
                    e = f"{agg}({src})"
                items.append(e if e == q(nm) else f"{e} AS {q(nm)}")
            sql = "SELECT " + ",\n       ".join(items) + f"\nFROM {up.table}{self.where(up)}"
            if group:
                sql += "\nGROUP BY " + ", ".join(group)
            self.steps.append(Step(name=name, sql=sql, description=c.name))
            self.rels[out.ref_id] = rel
        self.result(c, "converted", "GROUP BY")

    def _union_transform(self, c: Component, out: Port) -> bool:
        if self.from_sql(c):
            return False
        ins, mapping = [], {}
        names = [col.name for col in out.columns]
        if len({n.lower() for n in names}) != len(names):
            return False
        for p in c.inputs:
            up = self.input_rel(p)
            if up is None:
                continue
            if up.when:
                return False
            by_out = {
                self.lineage_of(col.properties.get("OutputColumnLineageID", "")): col.lineage_id
                for col in p.columns
            }
            low = {n.lower() for n in up.cols.values()}
            m = {}
            for col in out.columns:
                lin = by_out.get(col.lineage_id)
                src = up.cols.get(lin) if lin else None
                if src is None:
                    if col.name.lower() in low:
                        return False  # the transform would read the same-named column
                elif src.lower() != col.name.lower() or src != col.name:
                    m[col.name] = src
            if up.table in ins:
                return False
            ins.append(up.table)
            if m:
                mapping[up.table] = m
        if len(ins) < 2:
            return False
        name = self.unique(slug(c.name))
        t: dict[str, Any] = {"type": "union_all", "inputs": ins, "columns": names}
        if mapping:
            t["mapping"] = mapping
        self.add_transform(name, t, c)
        rel = Rel(name)
        for col in out.columns:
            rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
        self.rels[out.ref_id] = rel
        self.result(c, "converted", f"union all transform of {len(ins)} input(s)")
        return True

    def union_all(self, c: Component) -> None:
        out = self.main_outputs(c)[0]
        if self._union_transform(c, out):
            return
        name = self.unique(slug(c.name))
        rel = Rel(name)
        names = [
            rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name) for col in out.columns
        ]
        selects = []
        for p in c.inputs:
            up = self.input_rel(p)
            if up is None:
                continue
            by_out = {
                self.lineage_of(col.properties.get("OutputColumnLineageID", "")): col.lineage_id
                for col in p.columns
            }
            items = []
            for col, nm in zip(out.columns, names, strict=True):
                lin = by_out.get(col.lineage_id)
                items.append(
                    f"{q(up.cols[lin])} AS {q(nm)}" if lin in up.cols else f"NULL AS {q(nm)}"
                )
            selects.append("SELECT " + ", ".join(items) + f"\nFROM {up.table}{self.where(up)}")
        self.steps.append(Step(name=name, sql="\nUNION ALL\n".join(selects), description=c.name))
        self.rels[out.ref_id] = rel
        self.result(c, "converted", f"UNION ALL of {len(selects)} input(s)")

    def data_conversion(self, c: Component) -> None:
        from d365tool.importers.ssis.expressions import cast_sql

        up = self.input_rel(self.main_input(c))
        assert up is not None
        if self._conversion_transform(c, up):
            return
        name = self.unique(slug(c.name))
        rel = up.copy(table=name, when=None, label="")
        items = ["*"]
        for out in self.main_outputs(c):
            for col in out.columns:
                lin = self.lineage_of(col.properties.get("SourceInputColumnLineageID", ""))
                if lin not in up.cols:
                    raise Untranslatable(f"conversion source for {col.name} not found")
                dt = "DT_" + (col.data_type or "wstr").upper()
                sql, _ = cast_sql(
                    dt, [col.length or 0, col.scale or 0], q(up.cols[lin]), up.kinds.get(lin, ANY)
                )
                nm = rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
                items.append(f"{sql} AS {q(nm)}")
        sql = "SELECT " + ",\n       ".join(items) + f"\nFROM {up.table}{self.where(up)}"
        self.steps.append(Step(name=name, sql=sql, description=c.name))
        for out in self.main_outputs(c):
            self.rels[out.ref_id] = rel
        self.result(c, "converted", "casts")

    def _conversion_transform(self, c: Component, up: Rel) -> bool:
        if self.from_sql(c):
            return False
        if up.when:
            return False
        convs, taken = [], {n.lower() for n in up.cols.values()}
        for out in self.main_outputs(c):
            for col in out.columns:
                lin = self.lineage_of(col.properties.get("SourceInputColumnLineageID", ""))
                to = CONVERT_TO.get((col.data_type or "wstr").lower())
                if lin not in up.cols or to is None or col.name.lower() in taken:
                    return False
                taken.add(col.name.lower())
                cv: dict[str, Any] = {"column": up.cols[lin], "to": to, "name": col.name}
                if to == "decimal":
                    cv["scale"] = 4 if (col.data_type or "").lower() == "cy" else col.scale or 0
                convs.append(cv)
        if not convs:
            return False
        name = self.unique(slug(c.name))
        self.add_transform(
            name, {"type": "data_conversion", "input": up.table, "conversions": convs}, c
        )
        rel = up.copy(table=name, when=None, label="")
        for out in self.main_outputs(c):
            for col in out.columns:
                rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
        for out in self.main_outputs(c):
            self.rels[out.ref_id] = rel
        self.result(c, "converted", f"data conversion transform ({len(convs)} column(s))")
        return True

    def row_count(self, c: Component) -> None:
        up = self.input_rel(self.main_input(c))
        assert up is not None
        var = c.properties.get("VariableName", "")
        short = var.split("::")[-1].strip("[]@ ")
        if not up.when and NAME.match(short) and not self.from_sql(c):
            name = self.unique(slug(c.name))
            self.add_transform(name, {"type": "row_count", "input": up.table, "variable": short}, c)
            self.vars.add(short)
            rel = up.copy(table=name, when=None, label="")
            for out in self.main_outputs(c):
                self.rels[out.ref_id] = rel
            self.result(c, "converted", f"row count into :{short}")
            return
        for out in self.main_outputs(c):
            self.rels[out.ref_id] = up
        self.todo(
            c, "row_count", f"row count was stored in variable {var}; the run record has counts"
        )
        self.result(c, "partial", "pass-through; variable not set")

    def pivot(self, c: Component) -> None:
        """SSIS Pivot: input PivotUsage 1 = row key, 2 = pivot column, 3 = value column;
        each output column carries its SourceColumn and, for pivoted ones, PivotKeyValue."""
        inp = self.main_input(c)
        up = self.input_rel(inp)
        assert up is not None and inp is not None
        if up.when:
            up = self.materialize(up)
        usage: dict[str, list[str]] = {}
        for col in inp.columns:
            u = col.properties.get("PivotUsage", "0")
            if col.lineage_id in up.cols:
                usage.setdefault(u, []).append(col.lineage_id)
        if len(usage.get("2", [])) != 1 or len(usage.get("3", [])) != 1:
            raise Untranslatable("pivot needs one pivot key column and one pivot value column")
        out = self.main_outputs(c)[0]
        keys, values, names = [], [], {}
        rel = Rel("")
        for col in out.columns:
            src = self.lineage_of(col.properties.get("SourceColumn", ""))
            value = col.properties.get("PivotKeyValue")
            if value is not None and src == usage["3"][0]:
                values.append(value)
                if col.name != value:
                    names[value] = col.name
            elif src in usage.get("1", []) and up.cols[src] == col.name:
                keys.append(col.name)
            else:
                raise Untranslatable(f"pivot output {col.name} is not a key or a pivoted value")
        name = self.unique(slug(c.name))
        t: dict[str, Any] = {
            "type": "pivot",
            "input": up.table,
            "keys": keys,
            "pivot_column": up.cols[usage["2"][0]],
            "value_column": up.cols[usage["3"][0]],
            "values": values,
        }
        if names:
            t["names"] = names
        self.add_transform(name, t, c)
        rel = Rel(name)
        for col in out.columns:
            rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
        self.rels[out.ref_id] = rel
        self.result(c, "converted", f"pivot transform ({len(values)} value(s))")

    def unpivot(self, c: Component) -> None:
        """SSIS Unpivot: input columns with DestinationColumn (and PivotKeyValue) become
        rows; the output column with PivotKey = true holds the names."""
        inp = self.main_input(c)
        up = self.input_rel(inp)
        assert up is not None and inp is not None
        if up.when:
            up = self.materialize(up)
        out = self.main_outputs(c)[0]
        by_lin = {col.lineage_id: col for col in out.columns}
        name_col = next(
            (col for col in out.columns if col.properties.get("PivotKey") == "true"), None
        )
        if name_col is None:
            raise Untranslatable("unpivot has no pivot key output column")
        cols, labels, dests = [], {}, set()
        for col in inp.columns:
            dest = col.properties.get("DestinationColumn")
            if not dest or col.lineage_id not in up.cols:
                continue
            dests.add(self.lineage_of(dest))
            src = up.cols[col.lineage_id]
            cols.append(src)
            label = col.properties.get("PivotKeyValue")
            if label and label != src:
                labels[src] = label
        if len(dests) != 1 or not cols:
            raise Untranslatable("unpivot must write one value column")
        value_col = by_lin.get(next(iter(dests)))
        if value_col is None:
            raise Untranslatable("unpivot value column not found")
        keep = [col.name for col in out.columns if col is not name_col and col is not value_col]
        low = {n.lower(): n for n in up.cols.values()}
        if any(k.lower() not in low for k in keep):
            raise Untranslatable("unpivot pass-through columns are not in the input")
        name = self.unique(slug(c.name))
        t: dict[str, Any] = {
            "type": "unpivot",
            "input": up.table,
            "columns": cols,
            "keep": [low[k.lower()] for k in keep],
            "name_column": name_col.name,
            "value_column": value_col.name,
        }
        if labels:
            t["labels"] = labels
        self.add_transform(name, t, c)
        rel = Rel(name)
        for col in [*(x for x in out.columns if x.name in keep), name_col, value_col]:
            rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
        self.rels[out.ref_id] = rel
        self.result(c, "converted", f"unpivot transform ({len(cols)} column(s))")

    def service_lookup(self, c: Component) -> None:
        p = c.properties
        inp = self.main_input(c)
        raw_up = self.input_rel(inp)
        assert raw_up is not None and inp is not None
        up = self.materialize(raw_up)
        entity = p.get("TargetObject") or ""
        if (p.get("Query") or "").strip():
            raise Untranslatable("lookup uses a custom query")
        try:
            conditions = json.loads(p.get("Conditions") or "[]")
        except json.JSONDecodeError as e:
            raise Untranslatable(f"lookup conditions are not readable ({e})") from e
        out = self.main_outputs(c)[0]
        by_input_name = {col.name.lower(): col for col in inp.columns}
        ons, fields, key_filter, key_is_guid = [], [], None, False
        for cond in conditions:
            field_name = cond.get("field_name") or ""
            op = kinds.LOOKUP_OPERATORS.get((cond.get("operator") or "").lower())
            value = cond.get("value") or {}
            col_name = value.get("input_column_name")
            if not field_name or op is None or not col_name:
                raise Untranslatable(f"lookup condition not supported: {json.dumps(cond)}")
            icol = by_input_name.get(col_name.lower())
            lin = icol.lineage_id if icol else None
            if lin not in up.cols:
                raise Untranslatable(f"lookup input column {col_name} not found")
            left, right = f"r.{q(field_name)}", f"u.{q(up.cols[lin])}"
            is_guid = cond.get("data_type") == "DT_GUID" or up.kinds.get(lin) == GUID
            if is_guid:
                left, right = f"lower({left})", f"lower({right})"
            ons.append(f"{left} {op} {right}")
            fields.append(field_name)
            if op == "=" and (key_filter is None or (is_guid and not key_is_guid)):
                key_filter = KeyFilter(attribute=field_name, from_=up.table, column=up.cols[lin])
                key_is_guid = is_guid
        if not ons:
            raise Untranslatable("lookup has no conditions")
        passthrough = {}
        for col in inp.columns:
            target = col.properties.get("AsyncDefaultOutputColumnId")
            if target:
                ref = target.strip()[2:-1] if target.strip().startswith("#{") else target.strip()
                passthrough[ref] = col.lineage_id
        results = [col for col in out.columns if col.external]
        attrs = list(dict.fromkeys(fields + [col.external for col in results if col.external]))
        data = self.unique(slug(c.name) + "_data")
        fetch = (
            f'<fetch>\n  <entity name="{entity}">'
            + "".join(f'\n    <attribute name="{a}" />' for a in attrs)
            + "\n  </entity>\n</fetch>"
        )
        self.sources[data] = DataverseSource(
            type="dataverse",
            description=f"{c.name}: {entity} rows for the lookup",
            fetchxml=fetch,
            key_filter=key_filter,
            columns=attrs,
        )
        name = self.unique(slug(c.name))
        match_test = f"r.{q(fields[0])} IS NOT NULL"
        if out.sync_input:
            rel = up.copy(table=name, when=None, label="")
            items = ["u.*"]
            new_cols = [col for col in out.columns]
        else:
            rel = Rel(name)
            items = []
            new_cols = []
            for col in out.columns:
                lin = passthrough.get(col.ref_id) or passthrough.get(col.lineage_id)
                if lin and lin in up.cols:
                    nm = rel.add(
                        col.lineage_id, col.name, up.kinds.get(lin, kind_of(col.data_type)), c.name
                    )
                    src = up.cols[lin]
                    items.append(f"u.{q(src)}" + ("" if src == nm else f" AS {q(nm)}"))
                else:
                    new_cols.append(col)
        for col in new_cols:
            nm = rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
            if col.external:
                items.append(f"r.{q(col.external)} AS {q(nm)}")
            elif col.name.endswith("_MatchFound"):
                items.append(f"({match_test}) AS {q(nm)}")
                rel.kinds[col.lineage_id] = BOOL
            else:
                items.append(f"NULL AS {q(nm)}")
        sql = (
            "SELECT "
            + ",\n       ".join(items)
            + f"\nFROM {up.table} u\nLEFT JOIN {data} r\n  ON "
            + "\n  AND ".join(ons)
        )
        todo = []
        if (p.get("MaxReturnedMatches") or "0") not in ("0", ""):
            todo.append(f"KingswaySoft kept at most {p['MaxReturnedMatches']} match(es) per row")
        if p.get("EnableDefaultValues") == "true":
            todo.append("KingswaySoft filled default values when no match was found")
        if p.get("RaiseErrorOnDuplicates") == "true":
            todo.append("KingswaySoft raised an error on duplicate matches")
        self.steps.append(Step(name=name, sql=sql, description=c.name, todo=todo))
        for o in self.main_outputs(c):
            self.rels[o.ref_id] = rel
        err = self.error_output(c)
        if err and self.connected(err):
            self.todo(c, "error_output", "lookup error rows were redirected; not converted")
        self.feature("lookup_join")
        self.result(
            c,
            "partial" if todo else "converted",
            f"LEFT JOIN {entity} on {', '.join(fields)} ({len(results)} field(s))",
        )

    def std_lookup(self, c: Component) -> None:
        """SSIS Lookup against a relational table: kept as a placeholder with its query."""
        p = c.properties
        inp = self.main_input(c)
        joins = [
            f"{col.name} = {col.properties['JoinToReferenceColumn']}"
            for col in (inp.columns if inp else [])
            if col.properties.get("JoinToReferenceColumn")
        ]
        copies = [
            f"{col.name} <- {col.properties['CopyFromReferenceColumn']}"
            for out in self.main_outputs(c)
            for col in out.columns
            if col.properties.get("CopyFromReferenceColumn")
        ]
        conn = self._connection_names(c)
        reason = (
            f"Lookup on {conn or 'a relational connection'}: join {', '.join(joins) or '?'}; "
            f"returns {', '.join(copies) or 'nothing'}"
        )
        if p.get("NoMatchBehavior") == "1":
            reason += "; rows without a match go to the no-match output"
        self.placeholder(c, reason, p.get("SqlCommand") or p.get("SqlCommandParam") or None)

    def _connection_names(self, c: Component) -> str:
        names = []
        for ref in c.connections.values():
            cm = self.pkg.connection(ref)
            names.append(cm.name if cm else ref)
        return ", ".join(n for n in names if n)

    def copy_column(self, c: Component) -> None:
        up = self.input_rel(self.main_input(c))
        assert up is not None
        name = self.unique(slug(c.name))
        rel = up.copy(table=name, when=None, label="")
        items = ["*"]
        for out in self.main_outputs(c):
            for col in out.columns:
                lin = self.lineage_of(col.properties.get("copyColumnId", ""))
                if lin not in up.cols:
                    raise Untranslatable(f"copy source for {col.name} not found")
                nm = rel.add(col.lineage_id, col.name, up.kinds.get(lin, ANY), c.name)
                items.append(f"{q(up.cols[lin])} AS {q(nm)}")
        sql = "SELECT " + ",\n       ".join(items) + f"\nFROM {up.table}{self.where(up)}"
        self.steps.append(Step(name=name, sql=sql, description=c.name))
        for out in self.main_outputs(c):
            self.rels[out.ref_id] = rel
        self.result(c, "converted", f"{len(items) - 1} copied column(s)")

    def character_map(self, c: Component) -> None:
        up = self.input_rel(self.main_input(c))
        inp = self.main_input(c)
        assert up is not None and inp is not None
        name = self.unique(slug(c.name))
        rel = up.copy(table=name, when=None, label="")
        status, notes = "converted", []

        def mapped(flags: str, src: str, label: str) -> str:
            f = int(flags or 0)
            known = sum(CHAR_MAP_FUNCS) | 256 | 512 | LINGUISTIC
            if f == 0 or f & ~known or (f & 256 and f & 512):
                notes.append(f"{label}: MapFlags {f}")
                self.todo(c, "character_map", f"{label}: character map flags {f} not converted")
                return src
            # Case first: SQLite's lower() / upper() only change ASCII letters.
            expr = f"lower({src})" if f & 256 else f"upper({src})" if f & 512 else src
            for bit, fn in CHAR_MAP_FUNCS.items():
                if f & bit:
                    expr = f"{fn}({expr})"
            return expr

        replaced: dict[str, str] = {}
        for col in inp.columns:
            if "MapFlags" in col.properties and col.properties.get("InputColumnLineageId") is None:
                if col.lineage_id in up.cols:
                    replaced[col.lineage_id] = mapped(
                        col.properties["MapFlags"], q(up.cols[col.lineage_id]), col.name
                    )
        new: list[tuple[str, str]] = []
        for out in self.main_outputs(c):
            for col in out.columns:
                lin = self.lineage_of(col.properties.get("InputColumnLineageId", ""))
                if lin not in up.cols:
                    continue
                expr = mapped(col.properties.get("MapFlags", "0"), q(up.cols[lin]), col.name)
                new.append((expr, rel.add(col.lineage_id, col.name, STR_KIND, c.name)))
        items = (
            [
                f"{replaced[lin]} AS {q(n)}" if lin in replaced else q(n)
                for lin, n in up.cols.items()
            ]
            if replaced
            else ["*"]
        )
        items += [f"{e} AS {q(n)}" for e, n in new]
        sql = "SELECT " + ",\n       ".join(items) + f"\nFROM {up.table}{self.where(up)}"
        self.steps.append(Step(name=name, sql=sql, description=c.name))
        for out in self.main_outputs(c):
            self.rels[out.ref_id] = rel
        if notes:
            status = "partial"
        self.result(c, status, "; ".join(notes) or "character mapping")

    def audit(self, c: Component) -> None:
        """SSIS Audit: output columns with a LineageItem become audit_columns."""
        inp = self.main_input(c)
        up = self.input_rel(inp)
        assert up is not None
        if up.when:
            up = self.materialize(up)
        name = self.unique(slug(c.name))
        rel = up.copy(table=name, when=None, label="")
        cols: dict[str, str] = {}
        missing = []
        taken = {n.lower() for n in up.cols.values()}
        for out in self.main_outputs(c):
            for col in out.columns:
                code = col.properties.get("LineageItem", "")
                item = kinds.AUDIT_ITEMS.get(code)
                if item is None or col.name.lower() in taken:
                    missing.append(f"{col.name} ({kinds.AUDIT_LABELS.get(code, code or '?')})")
                    continue
                taken.add(col.name.lower())
                cols[col.name] = item
                rel.add(
                    col.lineage_id, col.name, DATE if item == "run_started" else STR_KIND, c.name
                )
        if not cols:
            raise Untranslatable("no audit column has an equivalent")
        self.add_transform(name, {"type": "audit_columns", "input": up.table, "columns": cols}, c)
        for out in self.main_outputs(c):
            self.rels[out.ref_id] = rel
        if missing:
            self.todo(c, "audit", "no equivalent for: " + ", ".join(missing))
            self.result(c, "partial", "audit_columns; not converted: " + ", ".join(missing))
        else:
            self.result(c, "converted", f"audit_columns transform ({len(cols)} column(s))")

    def sampling(self, c: Component) -> None:
        """Row / Percentage Sampling: the selected output becomes a sample transform."""
        up = self.input_rel(self.main_input(c))
        assert up is not None
        if up.when:
            up = self.materialize(up)
        p = c.properties
        pct = kinds.kind(c) == "percentage_sampling"
        try:
            amount = float(p.get("SamplingValue") or (10 if pct else 100))
        except ValueError:
            raise Untranslatable(
                f"sampling value {p.get('SamplingValue')!r} is not a number"
            ) from None
        name = self.unique(slug(c.name))
        t: dict[str, Any] = {"type": "sample", "input": up.table, "random": True}
        t["percent" if pct else "rows"] = amount if pct else int(amount)
        seed = p.get("SamplingSeed")
        if seed and seed.lstrip("-").isdigit():
            t["seed"] = int(seed)
        self.add_transform(name, t, c)
        notes = []
        outs = self.main_outputs(c)
        for out in outs:
            if "unselected" in out.name.lower():
                if self.connected(out):
                    notes.append("the unselected rows output is not converted")
                    self.todo(c, "sampling", f"{out.name}: the unselected rows are not converted")
                continue
            self.rels[out.ref_id] = up.copy(table=name, when=None, label="")
        if not seed:
            notes.append("SSIS picks other rows every run; this sample is repeatable (seed 0)")
        partial = any("unselected" in n for n in notes)
        self.result(
            c, "partial" if partial else "converted", "; ".join(notes) or "sample transform"
        )

    def _fuzzy_options(self, p: dict[str, str], t: dict[str, Any], default: float) -> None:
        try:
            th = float(p.get("MinSimilarity") or default)
        except ValueError:
            th = default
        if th != default:
            t["threshold"] = th

    def recovered_native(
        self, c: Component, marker: dict[str, Any], outputs: dict[str, str]
    ) -> None:
        """A native component written by `d365 ssis export` with the step's YAML in its
        description: the step comes back unchanged, each output feeding its table."""
        inp = self.main_input(c)
        up = self.input_rel(inp)
        body = marker["yaml"]
        name = self.unique(marker["name"])
        step = Step.model_validate(
            {**body, "name": name, "description": marker["description"], "todo": marker["todo"]}
        )
        self.names.update(o.lower() for o in step.outputs())
        self.steps.append(step)
        self.feature("transform")
        for out in self.main_outputs(c):
            suffix = outputs.get(out.name.lower())
            table = f"{name}__{suffix}" if suffix else name
            if out.sync_input and up is not None:
                rel = up.copy(table=table, when=None, label="")
            else:
                rel = Rel(table)
            for col in out.columns:
                rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
            self.rels[out.ref_id] = rel
        self.result(c, "converted", f"{step.kind} transform kept in the component")

    def _marker(self, c: Component, typ: str) -> dict[str, Any] | None:
        m = sql_marker(c)
        if m is None or "yaml" not in m:
            return None
        t = (m["yaml"].get("transform") or {}).get("type")
        return m if t == typ else None

    def fuzzy_lookup(self, c: Component) -> None:
        """SSIS Fuzzy Lookup against a reference table of a relational connection: the
        reference becomes a placeholder step to fill, matched with a fuzzy_lookup step.
        _Similarity, _Confidence and _Similarity_<column> become the score, confidence and
        per-column similarity columns."""
        marker = self._marker(c, "fuzzy_lookup")
        if marker is not None:
            return self.recovered_native(c, marker, {})
        p = c.properties
        inp = self.main_input(c)
        up = self.input_rel(inp)
        assert up is not None and inp is not None
        if up.when:
            up = self.materialize(up)
        match: dict[str, str] = {}
        block: dict[str, str] = {}
        for col in inp.columns:
            ref_col = col.properties.get("JoinToReferenceColumn")
            if not ref_col or col.lineage_id not in up.cols:
                continue
            target = block if col.properties.get("JoinType") == kinds.EXACT else match
            target[up.cols[col.lineage_id]] = ref_col
        if not match:
            raise Untranslatable("fuzzy lookup has no fuzzy join column")
        name = self.unique(slug(c.name))
        copy: dict[str, str] = {}
        rel = Rel(name)
        notes = []
        score = None
        confidence = None
        sim_prefix = None
        by_name = {n.lower(): (lin, n) for lin, n in up.cols.items()}
        in_names = {
            col.name.lower(): up.cols[col.lineage_id]
            for col in inp.columns
            if col.lineage_id in up.cols
        }
        matched = {a.lower() for a in match}
        for out in self.main_outputs(c):
            for col in out.columns:
                src_ref = col.properties.get("CopyFromReferenceColumn")
                src_lin = self.lineage_of(col.properties.get("SourceInputColumnLineageID", ""))
                low = col.name.lower()
                tail = in_names.get(low[len(SIMILARITY) :], low[len(SIMILARITY) :])
                if src_ref:
                    copy[col.name] = src_ref
                    rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
                elif low == "_similarity":
                    score = col.name
                    rel.add(col.lineage_id, col.name, NUM, c.name)
                elif low == "_confidence":
                    confidence = col.name
                    rel.add(col.lineage_id, col.name, NUM, c.name)
                elif low.startswith(SIMILARITY) and tail.lower() in matched:
                    sim_prefix = col.name[: len(SIMILARITY)]
                    rel.add(col.lineage_id, sim_prefix + tail, NUM, c.name)
                elif src_lin in up.cols:
                    rel.cols[col.lineage_id] = up.cols[src_lin]
                    rel.kinds[col.lineage_id] = up.kinds.get(src_lin, ANY)
                elif col.name.lower() in by_name:
                    lin, n = by_name[col.name.lower()]
                    rel.cols[col.lineage_id] = n
                    rel.kinds[col.lineage_id] = up.kinds.get(lin, ANY)
                else:
                    notes.append(f"{col.name} is not produced")
        for lin, n in up.cols.items():
            if n not in rel.cols.values():
                rel.cols[lin] = n
                rel.kinds[lin] = up.kinds.get(lin, ANY)
        ref_table = p.get("ReferenceTableName") or "reference"
        ref_name = self.unique(slug(ref_table.replace("[", "").replace("]", "")) or "reference")
        ref_cols = list(dict.fromkeys([*match.values(), *block.values(), *copy.values()]))
        conn = self._connection_names(c)
        select = ",\n       ".join(f"NULL AS {q(n)}" for n in ref_cols)
        reason = (
            f"Fuzzy Lookup reference table {ref_table} on {conn or 'a relational connection'}: "
            "load it here (a source or a SQL step)"
        )
        self.steps.append(
            Step(
                name=ref_name,
                sql=f"SELECT {select}\nWHERE 0",
                description=f"{c.name}: reference table",
                todo=[f"placeholder: {reason}"],
            )
        )
        self.todo(c, "fuzzy_lookup", reason)
        t: dict[str, Any] = {
            "type": "fuzzy_lookup",
            "input": up.table,
            "reference": ref_name,
            "match": match,
            "columns": copy or {n: n for n in match.values()},
        }
        if block:
            t["block"] = block
        self._fuzzy_options(p, t, 0.8)
        try:
            top = int(p.get("MaxOutputMatchesPerInput") or 1)
        except ValueError:
            top = 1
        if top > 1:
            t["top"] = top
        if score:
            t["score_column"] = score
        if confidence:
            t["confidence_column"] = confidence
        if sim_prefix:
            t["similarity_prefix"] = sim_prefix
        self.add_transform(name, t, c)
        for out in self.main_outputs(c):
            self.rels[out.ref_id] = rel
        detail = f"fuzzy_lookup against placeholder {ref_name}"
        self.result(c, "partial", "; ".join([detail, *notes]))

    def fuzzy_grouping(self, c: Component) -> None:
        """SSIS Fuzzy Grouping: _key_in, _key_out, _score and <column>_clean map to the
        fuzzy_group transform's row number, group id, score and canonical values;
        _Similarity_<column> to the per-column similarity."""
        marker = self._marker(c, "fuzzy_group")
        if marker is not None:
            return self.recovered_native(c, marker, {})
        p = c.properties
        inp = self.main_input(c)
        up = self.input_rel(inp)
        assert up is not None and inp is not None
        if up.when:
            up = self.materialize(up)
        fuzzy, exact = [], []
        for col in inp.columns:
            if col.lineage_id not in up.cols or col.properties.get("ToBeCleaned") != "true":
                continue
            (exact if col.properties.get("ExactFuzzy") == kinds.EXACT else fuzzy).append(
                up.cols[col.lineage_id]
            )
        if not fuzzy:
            raise Untranslatable("fuzzy grouping has no fuzzy column")
        name = self.unique(slug(c.name))
        t: dict[str, Any] = {"type": "fuzzy_group", "input": up.table, "columns": fuzzy}
        if exact:
            t["block"] = exact
        self._fuzzy_options(p, t, 0.85)
        rel = up.copy(table=name, when=None, label="")
        notes = []
        fl = {f.lower() for f in fuzzy}
        taken = {n.lower() for n in up.cols.values()}
        for out in self.main_outputs(c):
            for col in out.columns:
                low = col.name.lower()
                if low in taken and col.lineage_id not in rel.cols:
                    lin = next(x for x, n in up.cols.items() if n.lower() == low)
                    rel.cols[col.lineage_id] = up.cols[lin]
                    rel.kinds[col.lineage_id] = up.kinds.get(lin, ANY)
                    continue
                role = {
                    "_key_in": "row_column",
                    "_key_out": "group_column",
                    "_score": "score_column",
                }
                if low in role:
                    t[role[low]] = col.name
                    rel.add(col.lineage_id, col.name, NUM, c.name)
                elif low.endswith("_clean") and low[: -len("_clean")] in fl:
                    t["clean_suffix"] = col.name[len(col.name) - len("_clean") :]
                    rel.add(col.lineage_id, col.name, STR_KIND, c.name)
                elif low.startswith(SIMILARITY) and low[len(SIMILARITY) :] in fl:
                    t["similarity_prefix"] = col.name[: len(SIMILARITY)]
                    rel.add(col.lineage_id, col.name, NUM, c.name)
                elif col.lineage_id not in rel.cols:
                    notes.append(f"{col.name} is not produced")
        self.add_transform(name, t, c)
        for out in self.main_outputs(c):
            self.rels[out.ref_id] = rel
        if notes:
            self.todo(c, "fuzzy_grouping", "; ".join(notes))
        self.result(
            c, "partial" if notes else "converted", "; ".join(["fuzzy_group transform", *notes])
        )

    def scd(self, c: Component) -> None:
        """SSIS Slowly Changing Dimension: the dimension (read through its OLE DB connection)
        becomes a placeholder step to fill; key, fixed, changing and historical input columns
        become the scd step's keys and change types, the current-row condition its current
        flag or end date column, and each SSIS output the matching scd output."""
        marker = self._marker(c, "scd")
        if marker is not None:
            return self.recovered_native(c, marker, kinds.SCD_OUTPUTS)
        p = c.properties
        inp = self.main_input(c)
        up = self.input_rel(inp)
        assert up is not None and inp is not None
        if up.when:
            up = self.materialize(up)
        keys: list[str] = []
        cols: dict[str, str] = {}
        for col in inp.columns:
            name = up.cols.get(col.lineage_id)
            if not name:
                continue
            role = kinds.SCD_COLUMN_TYPES.get(col.properties.get("ColumnType", "0"), "other")
            if role == "key":
                keys.append(name)
            elif role in ("fixed", "changing", "historical"):
                cols[name] = role
        if not keys:
            raise Untranslatable("slowly changing dimension has no business key column")
        if not cols:
            raise Untranslatable("slowly changing dimension has no attribute column")
        notes: list[str] = []
        t: dict[str, Any] = {"type": "scd", "input": up.table, "keys": keys, "columns": cols}
        where = (p.get("CurrentRowWhere") or "").strip()
        m = re.match(r"^\[?([^\]\s]+)\]?\s+IS\s+NULL$", where, re.IGNORECASE)
        m2 = re.match(r"^\[?([^\]\s]+)\]?\s*=\s*(N?'([^']*)'|-?\d+)$", where, re.IGNORECASE)
        if m:
            t["end_column"] = m.group(1)
        elif m2:
            t["current_column"] = m2.group(1)
            raw = m2.group(3) if m2.group(3) is not None else m2.group(2)
            t["current_value"] = int(raw) if re.fullmatch(r"-?\d+", raw) else raw
            if not re.fullmatch(r"-?\d+", raw):
                t["expired_value"] = "Expired" if raw.lower() == "current" else ""
                notes.append(f"check expired_value for the flag {m2.group(1)}")
        elif "historical" in cols.values():
            raise Untranslatable(
                f"slowly changing dimension current-row condition not understood: {where!r}"
            )
        if p.get("FailOnFixedAttributeChange", "true").lower() == "false":
            t["fixed_change"] = "error"
        if p.get("UpdateChangingAttributeHistory", "false").lower() == "true":
            t["update_all_history"] = True
        if p.get("EnableInferredMember", "false").lower() == "true":
            t["inferred_member"] = True
            if p.get("InferredMemberIndicator"):
                t["inferred_column"] = p["InferredMemberIndicator"]
        name = self.unique(slug(c.name))
        sql = p.get("SqlCommand") or ""
        conn = self._connection_names(c)
        dim_cols = list(
            dict.fromkeys(
                [
                    *keys,
                    *cols,
                    *(
                        t[k]
                        for k in ("current_column", "end_column", "inferred_column")
                        if t.get(k)
                    ),
                ]
            )
        )
        tm = re.search(r"\bFROM\s+([\[\]\w.]+)", sql, re.IGNORECASE)
        dim_table = tm.group(1) if tm else "dimension"
        dim_name = self.unique(slug(dim_table.replace("[", "").replace("]", "")) or "dimension")
        reason = (
            f"Slowly Changing Dimension table {dim_table} on {conn or 'a relational connection'}"
            ": load its rows here (a source or a SQL step)"
        )
        select = ",\n       ".join(f"NULL AS {q(n)}" for n in dim_cols)
        self.steps.append(
            Step(
                name=dim_name,
                sql=f"SELECT {select}\nWHERE 0",
                description=f"{c.name}: dimension table" + (f" ({sql.strip()})" if sql else ""),
                todo=[f"placeholder: {reason}"],
            )
        )
        self.todo(c, "scd", reason)
        t["dimension"] = dim_name
        self.add_transform(name, t, c)
        for out in self.main_outputs(c):
            suffix = kinds.SCD_OUTPUTS.get(out.name.lower())
            if suffix is None:
                notes.append(f"output {out.name} is not converted")
                continue
            self.rels[out.ref_id] = up.copy(table=f"{name}__{suffix}", when=None, label="")
        self.result(
            c, "partial", "; ".join([f"scd transform against placeholder {dim_name}", *notes])
        )

    def _target(self, c: Component) -> tuple[str, str | None]:
        p = c.properties
        mode = p.get("AccessMode", "")
        sql = p.get("SqlCommand") or p.get("SqlCommandVariable") or None
        table = p.get("OpenRowset") or p.get("TableOrViewName") or p.get("OpenRowsetVariable")
        if sql and mode in ("", "2", "3"):
            return "SQL command", sql
        return f"table {table or '?'}", None

    def external_source(self, c: Component) -> None:
        what, sql = self._target(c)
        conn = self._connection_names(c) or "a relational connection"
        self.placeholder(
            c,
            f"{kinds.LABELS.get(kinds.kind(c))} reads {what} on {conn}; no job source type "
            "for it yet (load the rows to a CSV or query Dataverse instead)",
            sql,
        )

    def external_destination(self, c: Component) -> None:
        what, sql = self._target(c)
        conn = self._connection_names(c) or "a relational connection"
        inp = self.main_input(c)
        cols = [
            f"{col.name} -> {col.external}" for col in (inp.columns if inp else []) if col.external
        ]
        self.todo(
            c,
            kinds.kind(c),
            f"{kinds.LABELS.get(kinds.kind(c))} writes {what} on {conn}; columns: "
            + (", ".join(cols) or "none mapped"),
            sql,
        )
        self.result(c, "todo", f"writes {what}")

    def captured(self, c: Component) -> None:
        settings = {
            k: (v if len(v) <= 2000 else v[:2000] + "...")
            for k, v in c.properties.items()
            if k != "UserComponentTypeName" and v not in ("", None)
        }
        self.placeholder(
            c,
            f"{c.short_type} ({kinds.LABELS.get(kinds.kind(c))}) is not converted; "
            "its settings are kept in `original`",
            json.dumps(settings, indent=1, sort_keys=True),
        )

    # Destinations

    def _disposition(self, port: Port | None) -> str:
        d = (port.error_disposition if port else None) or "FailComponent"
        return {"RedirectRow": "redirect", "IgnoreFailure": "ignore"}.get(d, "fail")

    def dataverse_destination(self, c: Component) -> None:
        p = c.properties
        inp = self.main_input(c)
        up = self.input_rel(inp)
        assert up is not None and inp is not None
        entity = (p.get("DestinationEntity") or "").lower()
        action_code = p.get("ActionType") or ""
        action = kinds.ACTION.get(action_code)
        todo: list[str] = []
        notes: list[str] = []
        if action is None:
            other = kinds.ACTION_OTHER.get(action_code, f"action {action_code}")
            todo.append(f"KingswaySoft action '{other}' has no job equivalent yet")
            action = "update"
        columns: dict[str, str | ColumnMap] = {}
        for col in inp.columns:
            attr = col.external
            if not attr:
                continue
            src = up.cols.get(col.lineage_id)
            if src is None:
                todo.append(f"{attr}: source column {col.name} is not available")
                continue
            columns[attr] = src
            self.mappings.append(MappingRow(c.name, entity, attr, src, "column"))
        crit = kinds.MATCH.get(p.get("RecordMatchingCriteria") or "0", "none")
        keys = [
            k.strip().lower()
            for k in re.split(r"[,;]", p.get("RecordMatchingKeyFields") or "")
            if k.strip()
        ]
        match = Match()
        if action != "create":
            if crit == "primary_key":
                match = Match(primary_key=f"{entity}id")
                if f"{entity}id" not in columns:
                    notes.append(f"matches on the primary key, but {entity}id is not mapped")
            elif crit == "alternate_key":
                match = Match(
                    alternate_key=keys[0] if len(keys) == 1 else keys or None,
                    key_name=p.get("AlternateKey") or None,
                )
            elif crit == "fields":
                match = Match(fields=keys[0] if len(keys) == 1 else keys)
            elif crit == "duplicates":
                todo.append("matched with duplicate-detection rules; choose fields or a key")
        multiple = p.get("HandlingOfMultipleMatches") or "0"
        if (
            action in ("update", "upsert")
            and crit in ("fields", "alternate_key")
            and multiple != "0"
        ):
            notes.append(f"KingswaySoft HandlingOfMultipleMatches={multiple}")
        bypass = []
        logic = (p.get("BypassBusinessLogicExecution") or "").lower()
        if "customsync" in logic:
            bypass.append("custom_sync")
        if "customasync" in logic:
            bypass.append("custom_async")
        if p.get("SuppressCallbackRegistrationExpanderJob") == "true":
            bypass.append("power_automate")
        if bypass:
            self.feature("bypass")
        if (p.get("BypassBusinessLogicExecutionStepIds") or "").strip():
            todo.append("bypasses specific plug-in steps by id")
        threads = int(p.get("ConcurrentWritingThreadsInTotal") or 0)
        options = Options(
            batch_size=min(max(int(p.get("BatchSize") or 100), 1), MAX_BATCH_SIZE),
            concurrency=min(threads, MAX_CONCURRENCY) if threads else "auto",
            ignore_unchanged=p.get("IgnoreUnchangedFields") == "true",
            ignore_nulls=p.get("IgnoreNullValuedFields") == "true",
            bypass=bypass,
            disable_plugins=p.get("TentativelyDisableRelevantPlugins") == "true",
            disable_workflows=p.get("TentativelyDisableRelevantWorkflows") == "true",
            disable_auditing=p.get("TentativelyDisableEntityAuditing") == "true",
            duplicate_detection=p.get("EnableSystemDuplicateDetection") == "true",
            strip_invalid_chars=p.get("RemoveInvalidCharacters") == "true",
        )
        for prop, text in (
            ("RemoveUnresolvableReferences", "drops lookup values whose record does not exist"),
            ("SendDateTimeInUtcFormat", "sends date/times as UTC"),
        ):
            if p.get(prop) == "true":
                notes.append(f"KingswaySoft {text} ({prop})")
        if (p.get("OptimizationOnSourceDuplicates") or "0") != "0":
            notes.append(
                f"KingswaySoft OptimizationOnSourceDuplicates={p['OptimizationOnSourceDuplicates']}"
            )
        errors = Errors(mode=self._disposition(inp))  # type: ignore[arg-type]
        out = next((o for o in self.main_outputs(c)), None)
        err = self.error_output(c)
        name = None
        output = None
        if (out and self.connected(out)) or (err and self.connected(err)):
            name = self.unique(slug(c.name))
        if out and self.connected(out):
            rel = up.copy(table=name, when=None, label="")
            rid = isnew = None
            for col in out.columns:
                nm = rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
                if col.data_type == "guid" and rid is None:
                    rid = nm
                elif col.data_type == "bool" and isnew is None:
                    isnew = nm
            output = DestinationOutput(record_id=rid or "_record_id", is_new=isnew or "_is_new")
            self.rels[out.ref_id] = rel
            self.feature("destination_output")
        if err and self.connected(err):
            if errors.mode != "redirect":
                notes.append("error output is connected but rows were not set to redirect")
            errors = Errors(mode="redirect")
            erel = up.copy(table=f"{name}_errors", when=None, label="")
            for col in err.columns:
                erel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
            self.rels[err.ref_id] = erel
            self.feature("error_redirect")
        if errors.mode == "ignore":
            self.feature("error_ignore")
        if options.disable_plugins or options.disable_workflows or options.disable_auditing:
            self.feature("disable_logic")
        self.feature(f"action_{action}")
        how = next(
            (k for k in ("primary_key", "alternate_key", "fields") if getattr(match, k)), "none"
        )
        self.feature(f"match_{how}")
        self.destinations.append(
            DataverseDestination(
                name=name,
                description=c.name,
                entity=entity,
                from_=up.table,
                when=up.when,
                action=action,  # type: ignore[arg-type]
                match=match,
                columns=columns,
                options=options,
                errors=errors,
                output=output,
                notes=notes,
                todo=todo,
            )
        )
        status = "partial" if todo else "converted"
        self.result(c, status, f"{action} {entity} ({len(columns)} column(s))")

    def file_destination(self, c: Component) -> None:
        p = c.properties
        inp = self.main_input(c)
        up = self.input_rel(inp)
        assert up is not None and inp is not None
        is_excel = kinds.kind(c) == "excel_destination"
        path, raw = self._file_path(c, "DestinationFilePath")
        columns: dict[str, str] = {}
        todo: list[str] = []
        for col in inp.columns:
            header = col.external or col.name
            src = up.cols.get(col.lineage_id)
            if src is None:
                todo.append(f"{header}: source column {col.name} is not available")
                continue
            columns[header] = src
            self.mappings.append(MappingRow(c.name, path or "", header, src, "column"))
        notes = [f"SSIS path: {raw}"] if raw else []
        if is_excel:
            mode = "append" if p.get("WriteMode") == "1" else "overwrite"
            dest = FileDestination(
                type="xlsx",
                description=c.name,
                from_=up.table,
                when=up.when,
                path=path or "./output.xlsx",
                sheet=p.get("WorkSheetName") or None,
                mode=mode,  # type: ignore[arg-type]
                skip_if_empty=p.get("SkipWritingOnNoRows") == "true",
                columns=columns,
                notes=notes,
                todo=todo,
            )
        else:
            enc = (
                "utf-8-sig"
                if p.get("UseBomEncoding") == "true"
                else kinds.CODEPAGES.get(p.get("CodePage", ""), "utf-8")
            )
            dest = FileDestination(
                type="csv",
                description=c.name,
                from_=up.table,
                when=up.when,
                path=path or "./output.csv",
                mode="append" if p.get("AppendToFile") == "true" else "overwrite",
                header=p.get("FirstRowHasHeader", "true") == "true",
                delimiter=self._delimiter(p.get("ColumnDelimiter")),
                encoding=enc,
                skip_if_empty=p.get("SkipWriteOnNoRows") == "true",
                columns=columns,
                notes=notes,
                todo=todo,
            )
        self.destinations.append(dest)
        self.result(c, "partial" if todo else "converted", f"{dest.type} {dest.path}")

    def recovered_step(self, c: Component, marker: dict[str, Any]) -> None:
        """A Script Component placeholder written by `d365 ssis export`: its SQL is the step."""
        inp = self.main_input(c)
        up = self.input_rel(inp)
        reads = marker["reads"]
        if up is not None and reads:
            up = self.materialize(up)
            if up.table.lower() != reads[0].lower() and reads[0].lower() not in self.names:
                self.names.add(reads[0].lower())
                self.steps.append(Step(name=reads[0], sql=f"SELECT *\nFROM {up.table}"))
        name = self.unique(marker["name"])
        body = marker.get("yaml")
        if body is not None:
            step = Step.model_validate(
                {
                    **body,
                    "name": name,
                    "description": marker["description"],
                    "todo": marker["todo"],
                }
            )
            self.names.update(o.lower() for o in step.outputs())
            self.steps.append(step)
            self.feature("transform" if step.transform else "python_script")
            if step.script is not None:
                self.vars.update(step.script.var_types)
            if step.script is not None and step.script.file:
                info = analyse(c)
                if info.main:
                    self.scripts[step.script.file] = info.files[info.main]
        else:
            self.steps.append(
                Step(
                    name=name,
                    sql=marker["sql"],
                    description=marker["description"],
                    todo=marker["todo"],
                )
            )
        for out in self.main_outputs(c):
            rel = Rel(name)
            for col in out.columns:
                rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
            self.rels[out.ref_id] = rel
        self.feature("sql_step")
        self.result(c, "converted", "SQL step kept in the placeholder")

    def script(self, c: Component) -> None:
        marker = sql_marker(c)
        if marker is not None:
            return self.recovered_step(c, marker)
        info = analyse(c)
        if info.recovered and info.main and info.language in ("C#", "VB"):
            return self.runnable_script(c, info)
        self.script_placeholder(c, info)

    def runnable_script(self, c: Component, info: Any) -> None:
        """A Script Component with its source: a C# / VB.NET script step run as-is."""
        language = "vb" if info.language == "VB" else "csharp"
        ext = ".vb" if language == "vb" else ".cs"
        rel_file = f"{self.script_dir}/{self.job_name}__{slug(c.name, '-')}{ext}"
        self.scripts[rel_file] = info.files[info.main]
        inp = self.main_input(c)
        up = self.input_rel(inp)
        outs = self.main_outputs(c)
        sync = [o for o in outs if o.sync_input]
        main = sync[0] if sync else (outs[0] if outs else None)
        extra = [o for o in outs if o is not main and not o.sync_input]
        todo: list[str] = []
        if len(sync) > 1:
            todo.append(
                f"{len(sync)} synchronous outputs (exclusion groups): only {main.name} is kept"
                if main
                else "several synchronous outputs"
            )
        types: dict[str, str] = {}
        inputs: list[str] = []
        renamed: dict[str, str] = {}  # lineage -> script input name
        if up is not None and inp is not None:
            name_in = self.unique(slug(c.name) + "_input")
            used = {self.input_lineage.get(col.ref_id, col.lineage_id): col for col in inp.columns}
            items = []
            if main is not None and main.sync_input:
                taken = {col.name.lower() for col in inp.columns}
                for lin, src in up.cols.items():
                    col = used.get(lin)
                    if col is not None:
                        renamed[lin] = col.name
                        items.append(q(src) if src == col.name else f"{q(src)} AS {q(col.name)}")
                    elif src.lower() not in taken:
                        items.append(q(src))
            else:
                for col in inp.columns:
                    src = up.cols.get(col.lineage_id)
                    if src:
                        items.append(q(src) if src == col.name else f"{q(src)} AS {q(col.name)}")
            for col in inp.columns:
                types[col.name] = script_type(col.data_type)
            self.steps.append(
                Step(
                    name=name_in,
                    sql="SELECT "
                    + ",\n       ".join(items or ["*"])
                    + f"\nFROM {up.table}{self.where(up)}",
                    description=f"{c.name}: the rows and column names the script receives",
                )
            )
            inputs = [name_in]
        name = self.unique(slug(c.name))
        columns: list[str] = []
        if main is not None:
            for col in main.columns:
                types.setdefault(col.name, script_type(col.data_type))
            if main.sync_input and inp is not None:
                columns = []
            else:
                columns = [col.name for col in main.columns]
        extra_outputs = {}
        for o in extra:
            extra_outputs[o.name] = [col.name for col in o.columns]
            for col in o.columns:
                types.setdefault(col.name, script_type(col.data_type))
        if main is not None and main.sync_input and inp is not None and main.columns:
            # New columns of a synchronous output: listed after the input's.
            first = self.steps[-1]
            base = _select_names(first.sql or "") or [col.name for col in inp.columns]
            columns = base + [col.name for col in main.columns if col.name not in base]
        variables = [v.split("::")[-1] for v in info.read_only_vars + info.read_write_vars]
        var_types = {}
        for v in variables:
            self.vars.add(v)
            pv = next((x for x in self.pkg.variables if x.name == v), None)
            if pv is not None and pv.data_type in VAR_SCRIPT_TYPES:
                var_types[v] = VAR_SCRIPT_TYPES[pv.data_type]
        connections = {}
        for conn_name, ref in c.connections.items():
            cm = self.pkg.connection(ref)
            if cm is not None and cm.path:
                connections[conn_name] = local_path(cm.path) or cm.path
            elif cm is not None:
                todo.append(f"connection {conn_name} ({cm.creation_name}): set its value")
                connections[conn_name] = ""
        from d365tool.scripts.paths import suggest_map

        path_map = suggest_map(info.file_paths, local_folder())
        from d365tool.scripts.csharp import unsupported_apis

        code = "\n".join(info.files.values())
        for api in unsupported_apis(code):
            todo.append(f"uses {api}: not available on this platform; rewrite that part")
        others = [n for n in info.files if n != info.main]
        if others:
            todo.append(
                "only the main source file is imported; also in the project: " + ", ".join(others)
            )
        refs = _script_references(c)
        if refs:
            todo.append("references assemblies that are not part of .NET: " + ", ".join(refs))
        output = "none" if main is None else ("sync" if main.sync_input and inp else "async")
        spec: dict[str, Any] = {
            "language": language,
            "file": rel_file,
            "inputs": inputs,
            "columns": columns,
            "output": output,
        }
        if inp is not None and inp.name != "Input 0":
            spec["input_name"] = inp.name
        if main is not None and main.name != "Output 0":
            spec["output_name"] = main.name
        if extra_outputs:
            spec["extra_outputs"] = extra_outputs
        spec["column_types"] = {k: v for k, v in types.items() if v != "string"}
        if var_types:
            spec["var_types"] = var_types
        if path_map:
            spec["path_map"] = path_map
        if connections:
            spec["connections"] = connections
        step = Step.model_validate(
            {"name": name, "script": spec, "description": c.name, "todo": todo}
        )
        self.steps.append(step)
        if main is not None:
            if main.sync_input and up is not None:
                rel = up.copy(table=name, when=None, label="")
                for lin, new in renamed.items():
                    rel.cols[lin] = new
                for col in main.columns:
                    rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
            else:
                rel = Rel(name)
                for col in main.columns:
                    rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
            self.rels[main.ref_id] = rel
        for o in extra:
            rel = Rel(f"{name}__{_out_slug(o.name)}")
            for col in o.columns:
                rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
            self.rels[o.ref_id] = rel
        if todo:
            self.todos.append(
                Todo(component=c.name, kind="script", reason="; ".join(todo), file=rel_file)
            )
        self.feature("script")
        self.feature("csharp_script")
        self.result(
            c,
            "partial" if todo else "converted",
            f"{info.language} script step ({info.lines} lines, runs with the .NET script host)",
        )

    def script_placeholder(self, c: Component, info: Any) -> None:
        """A Script Component without usable source: a placeholder and a TODO."""
        inp = self.main_input(c)
        up = self.input_rel(inp)
        rel_file = None
        if info.recovered and info.main:
            ext = ".vb" if info.main.lower().endswith(".vb") else ".cs"
            rel_file = f"{self.script_dir}/{self.job_name}__{slug(c.name, '-')}{ext}"
            self.scripts[rel_file] = info.files[info.main]
        if up is not None and inp is not None:
            name = self.unique(slug(c.name) + "_input")
            items = []
            for col in inp.columns:
                src = up.cols.get(col.lineage_id)
                if src:
                    items.append(q(src) if src == col.name else f"{q(src)} AS {q(col.name)}")
            sql = (
                "SELECT " + ",\n       ".join(items or ["*"]) + f"\nFROM {up.table}{self.where(up)}"
            )
            self.steps.append(
                Step(
                    name=name,
                    sql=sql,
                    description=f"{c.name}: the rows and column names the script received",
                    todo=["the script relied on the input row order (see the source's ORDER BY)"],
                )
            )
        outs = [o for o in self.main_outputs(c) if o.columns]
        self.todos.append(
            Todo(component=c.name, kind="script", reason=info.summary(), file=rel_file)
        )
        if outs:
            for out in outs:
                name = self.unique(slug(c.name if len(outs) == 1 else out.name))
                rel = Rel(name)
                cols = [
                    rel.add(col.lineage_id, col.name, kind_of(col.data_type), c.name)
                    for col in out.columns
                ]
                self.steps.append(
                    Step(
                        name=name,
                        sql="SELECT " + ", ".join(f"NULL AS {q(n)}" for n in cols) + "\nWHERE 0",
                        description=c.name,
                        todo=["placeholder for the script component's output"],
                    )
                )
                self.rels[out.ref_id] = rel
        self.feature("script")
        self.result(c, "todo", info.summary())


SCRIPT_TYPES = {
    **dict.fromkeys(("wstr", "str", "text", "ntext"), "string"),
    "i4": "int",
    **dict.fromkeys(("i2", "i1", "ui1"), "short"),
    "ui2": "int",
    **dict.fromkeys(("i8", "ui4", "ui8"), "long"),
    **dict.fromkeys(("numeric", "decimal", "cy"), "decimal"),
    "r8": "double",
    "r4": "single",
    "bool": "bool",
    **dict.fromkeys(
        ("dbdate", "dbtimestamp", "dbtimestamp2", "date", "filetime", "dbtimestampoffset"),
        "datetime",
    ),
    "guid": "guid",
    **dict.fromkeys(("bytes", "image"), "bytes"),
}
SCRIPT_TYPES["ui1"] = "byte"
VAR_SCRIPT_TYPES = {
    "2": "short",
    "3": "int",
    "4": "single",
    "5": "double",
    "6": "decimal",
    "7": "datetime",
    "8": "string",
    "11": "bool",
    "13": "object",
    "14": "decimal",
    "16": "short",
    "17": "byte",
    "18": "int",
    "19": "long",
    "20": "long",
    "21": "long",
}


# Character Map MapFlags bits with a function (lower 256 / upper 512 are SQLite's own).
CHAR_MAP_FUNCS = {
    2048: "byte_reverse",
    1048576: "to_hiragana",
    2097152: "to_katakana",
    4194304: "to_half_width",
    8388608: "to_full_width",
}
LINGUISTIC = 16777216  # linguistic casing: Python's case mapping already is


def script_type(data_type: str | None) -> str:
    return SCRIPT_TYPES.get((data_type or "").lower(), "string")


def _out_slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower() or "output"


def _select_names(sql: str) -> list[str] | None:
    """The column names of `SELECT a, b AS c FROM ...` (None for anything else)."""
    head = sql.split("\nFROM ", 1)[0]
    if not head.startswith("SELECT ") or "*" in head:
        return None
    names = []
    for item in head[len("SELECT ") :].split(",\n"):
        m = re.search(r'"((?:[^"]|"")+)"\s*$', item.strip())
        if not m:
            return None
        names.append(m.group(1).replace('""', '"'))
    return names


_STANDARD_REFS = (
    "system",
    "microsoft.sqlserver",
    "microsoft.csharp",
    "mscorlib",
    "microsoft.visualbasic",
    "accessibility",
)


def _script_references(c: Component) -> list[str]:
    """Assemblies a Script Component's project references beyond .NET and SSIS."""
    src = c.array_properties.get("SourceCode", [])
    out: list[str] = []
    for i in range(0, len(src) - 2, 3):
        if src[i].lower().endswith((".csproj", ".vbproj")):
            for ref in re.findall(r'<Reference\s+Include="([^",]+)', src[i + 2]):
                low = ref.lower()
                if low.startswith(
                    ("system", "microsoft.sqlserver", "microsoft.csharp", "mscorlib")
                ):
                    continue
                if low.startswith(("microsoft.visualbasic", "accessibility")):
                    continue
                if ref not in out:
                    out.append(ref)
    return out


STR_KIND = "str"
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
CONVERT_TO = {
    **dict.fromkeys(("wstr", "str", "text", "ntext", "guid"), "text"),
    **dict.fromkeys(("i1", "i2", "i4", "i8", "ui1", "ui2", "ui4", "ui8"), "integer"),
    **dict.fromkeys(("r4", "r8"), "real"),
    **dict.fromkeys(("numeric", "decimal", "cy"), "decimal"),
    "bool": "boolean",
    "dbdate": "date",
    **dict.fromkeys(("dbtimestamp", "dbtimestamp2", "date", "filetime"), "datetime"),
    **dict.fromkeys(("dbtime", "dbtime2"), "time"),
}
SQL_MARKER = "SQL step"
YAML_FORMAT = "Format: yaml"
SIMILARITY = "_similarity_"
# `d365 ssis export` marks components made from SQL steps; they import as SQL again.
FROM_SQL = "(from a SQL step)"
SQL_SEPARATOR = "\n---\n"


def sql_marker(c: Component) -> dict[str, Any] | None:
    """The step a `d365 ssis export` placeholder carries in its description, if any."""
    desc = (c.description or "").replace("\r\n", "\n")
    if not desc.startswith(SQL_MARKER + " ") or SQL_SEPARATOR not in desc:
        return None
    head, sql = desc.split(SQL_SEPARATOR, 1)
    if c.array_properties.get("SourceCode") and YAML_FORMAT not in head:
        return None
    lines = head.split("\n")
    m = re.match(rf"{SQL_MARKER} ([A-Za-z_][A-Za-z0-9_]*):", lines[0])
    if not m or not sql.strip():
        return None
    out: dict[str, Any] = {
        "name": m.group(1),
        "sql": sql,
        "description": None,
        "todo": [],
        "reads": [],
    }
    for line in lines[1:]:
        if line == YAML_FORMAT:
            try:
                body = yaml.safe_load(sql)
            except yaml.YAMLError:
                return None
            if not isinstance(body, dict):
                return None
            out["yaml"] = {k: v for k, v in body.items() if k in ("transform", "script")}
        elif line.startswith("Description: "):
            out["description"] = line[len("Description: ") :]
        elif line.startswith("TODO: "):
            out["todo"].append(line[len("TODO: ") :])
        elif line.startswith("Reads: "):
            out["reads"] = [t.strip().lower() for t in line[len("Reads: ") :].split(",")]
    if not out["reads"] and "yaml" not in out:
        try:
            from d365tool.jobs.models import sql_tables

            tables = sorted(sql_tables(sql))
            out["reads"] = tables[:1] if len(tables) == 1 else []
        except Exception:  # noqa: BLE001
            out["reads"] = []
    return out


def _quote(qual: str) -> str | None:
    low = qual.lower()
    if "double" in low or qual == '"':
        return '"'
    if "single" in low or qual == "'":
        return "'"
    return None if qual else '"'


_TYPECODE = {"3": bool, **dict.fromkeys(("5", "6", "7", "8", "9", "10", "11", "12"), int)}
_TYPECODE |= dict.fromkeys(("13", "14", "15"), float)
_VARTYPE = {
    "11": bool,
    **dict.fromkeys(("2", "3", "16", "17", "18", "19", "20", "21", "22", "23"), int),
}
_VARTYPE |= dict.fromkeys(("4", "5", "6", "14"), float)


def typed_value(value: str | None, data_type: str | None, codes: str) -> Any:
    """A parameter or variable value as bool / int / float / str by its SSIS data type."""
    if value is None:
        return ""
    t = (_TYPECODE if codes == "typecode" else _VARTYPE).get(data_type or "")
    try:
        if t is bool:
            return value.strip().lower() in ("true", "1", "-1")
        if t is int:
            return int(value)
        if t is float:
            return float(value)
    except ValueError:
        return value
    return value


def _not(cond: str) -> str:
    return f"NOT coalesce({cond}, 0)"


def top_level_or(sql: str) -> bool:
    """True when `sql` has an OR outside parentheses, quotes and CASE blocks."""
    depth, i, n = 0, 0, len(sql)
    upper = sql.upper()
    while i < n:
        ch = sql[i]
        if ch in "'\"":
            j = sql.find(ch, i + 1)
            i = n if j < 0 else j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and upper.startswith("CASE", i) and _word_at(upper, i, 4):
            depth += 1
        elif depth > 0 and upper.startswith("END", i) and _word_at(upper, i, 3):
            depth -= 1
        elif depth == 0 and upper.startswith("OR", i) and _word_at(upper, i, 2):
            return True
        i += 1
    return False


def _word_at(s: str, i: int, length: int) -> bool:
    before = s[i - 1] if i else " "
    after = s[i + length] if i + length < len(s) else " "
    return not (before.isalnum() or before == "_") and not (after.isalnum() or after == "_")


def inline(sql: str, indent: int) -> str:
    """Indent the continuation lines of a multi-line expression."""
    return sql.replace("\n", "\n" + " " * indent)


def convert_flow(
    pkg: Package, ex: Executable, job_name: str, script_dir: str = "scripts"
) -> FlowConversion:
    return FlowConverter(pkg, ex, job_name, script_dir).run()


__all__ = [
    "ComponentResult",
    "FlowConversion",
    "MappingRow",
    "convert_flow",
    "files_folder",
    "local_folder",
    "local_path",
    "slug",
    "sql_string",
]
