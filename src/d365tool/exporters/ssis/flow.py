"""Build one SSIS data flow from one YAML job.

Every job table (source, step, named destination output) becomes a stream: an SSIS
output plus the columns visible on it. Steps are matched against the SQL shapes SSIS has
a component for; anything else becomes a Script Component placeholder that carries the
step's SQL (the importer reads it back unchanged).
"""

from __future__ import annotations

import copy
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import sqlglot
from sqlglot import exp

from d365tool.exporters.ssis import components as C
from d365tool.exporters.ssis.dtsx import (
    Component,
    DataFlow,
    ExtCol,
    InCol,
    OutCol,
    Package,
    Port,
    prop,
)
from d365tool.exporters.ssis.expressions import (
    KIND_TYPES,
    ColRef,
    NotMappable,
    Rendered,
    to_ssis,
)
from d365tool.importers.ssis.expressions import ANY, BOOL, DATE, GUID, NUM, STR
from d365tool.jobs.compile import CompileError, compile_transform
from d365tool.jobs.expressions import Untranslatable, compile_expression
from d365tool.jobs.models import (
    ColumnMap,
    CsvSource,
    DataverseDestination,
    DataverseSource,
    FileDestination,
    Job,
    Step,
    XlsxSource,
)
from d365tool.jobs.steps import row_count_vars
from d365tool.jobs.transforms import TRANSFORM_LABELS
from d365tool.oscompat import user_path

SQL_MARKER = "SQL step"
SQL_SEPARATOR = "\n---\n"
TODO_PREFIX = "TODO"
YAML_FORMAT = "Format: yaml"
FROM_SQL = "(from a SQL step)"
# Transforms exported through the SQL shapes that map to native components.
VIA_SQL = {
    "sort": "Sort",
    "aggregate": "Aggregate",
    "union_all": "Union All",
    "merge_join": "Merge Join",
}
# audit_columns item -> (SSIS Audit LineageItem, value kind, column attributes).
AUDIT_LINEAGE: dict[str, tuple[int, str, dict[str, str]]] = {
    "run_id": (1, STR, {"length": "38"}),
    "job": (3, STR, {"length": "255"}),
    "run_started": (5, DATE, {}),
    "host": (6, STR, {"length": "255"}),
    "user": (7, STR, {"length": "255"}),
    "step": (8, STR, {"length": "255"}),
}
CONVERT_TYPES = {
    "text": ("wstr", STR, {"length": "4000"}),
    "integer": ("i8", NUM, {}),
    "real": ("r8", NUM, {}),
    "decimal": ("numeric", NUM, {"precision": "38"}),
    "boolean": ("bool", BOOL, {}),
    "date": ("dbDate", DATE, {}),
    "datetime": ("dbTimeStamp", DATE, {}),
    "time": ("dbTime2", DATE, {"scale": "0"}),
}


@dataclass
class Item:
    """One line of the export report."""

    job: str
    construct: str
    component: str
    status: str  # exact | approximate | placeholder
    note: str = ""


class Feed:
    """An SSIS output that may feed several consumers (a Multicast is added on demand)."""

    def __init__(self, flow: DataFlow, port: Port):
        self.flow = flow
        self.port = port
        self.multicast: Component | None = None

    def take(self) -> Port:
        first = next((p for p in self.flow.paths if p.start is self.port), None)
        if first is None and self.multicast is None:
            return self.port
        if self.multicast is None:
            assert first is not None
            mc = self.flow.add(C.multicast(f"{self.port.owner.name} copies"))  # type: ignore[union-attr]
            mi = mc.input("Multicast Input 1")
            self.flow.assign(mc)
            o1 = mc.output("Multicast Output 1", sync=mi, deleteOutputOnPathDetached="true")
            o1.exclusive = False
            self.flow.assign(mc)
            first.start = o1
            self.flow.paths.append(type(first)(self.port, mi, ""))
            self.flow.paths[-1].name = _path_name(self.flow, self.port.name)
            self.multicast = mc
        mc = self.multicast
        n = len(mc.outputs) + 1
        o = mc.output(f"Multicast Output {n}", sync=mc.inputs[0], deleteOutputOnPathDetached="true")
        o.exclusive = False
        self.flow.assign(mc)
        return o


def _path_name(flow: DataFlow, base: str) -> str:
    names = {p.name.lower() for p in flow.paths}
    name, i = base, 1
    while name.lower() in names:
        name = f"{base}{i}"
        i += 1
    return name


@dataclass
class Stream:
    feed: Feed
    cols: dict[str, OutCol] = field(default_factory=dict)  # visible name -> column
    sort: list[str] = field(default_factory=list)  # visible names of the sort keys, in order

    def col(self, name: str) -> OutCol:
        if name in self.cols:
            return self.cols[name]
        for k, v in self.cols.items():
            if k.lower() == name.lower():
                return v
        raise NotMappable(f"column [{name}] is not available here")

    def ref(self, name: str) -> ColRef:
        c = self.col(name)
        return ColRef(c.lineage, c.name, c.kind)


def windows_path(path: str, root: str) -> str:
    p = path.replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", p) or p.startswith("//"):
        return str(PureWindowsPath(path))
    if p.startswith("/"):
        return str(PureWindowsPath(root) / PurePosixPath(p).name)
    rel = PurePosixPath(p)
    parts = [x for x in rel.parts if x not in (".", "..")]
    return str(PureWindowsPath(root, *parts)) if parts else str(PureWindowsPath(root))


def _dtype(kind: str) -> tuple[str, dict[str, str]]:
    t, attrs = KIND_TYPES.get(kind, KIND_TYPES[ANY])
    return t, dict(attrs)


def _new_col(port: Port, name: str, kind: str, **kw: Any) -> OutCol:
    t, attrs = _dtype(kind)
    attrs.update(kw.pop("attrs", {}))
    c = port.col(name, t, attrs=attrs, **kw)
    c.kind = kind
    return c


def numeric_hints(job: Job) -> set[str]:
    """Column names a step uses as numbers (arithmetic, sums, numeric comparisons)."""
    out: set[str] = set()
    arith = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.Neg, exp.Sum, exp.Avg)
    compare = (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ, exp.NEQ)
    texts = [s.sql for s in job.steps if s.sql is not None]
    texts += [d.when for d in job.destinations if d.when]
    for sql in texts:
        try:
            tree = sqlglot.parse_one(sql, read="sqlite")
        except sqlglot.errors.ParseError:
            continue
        for col in tree.find_all(exp.Column):
            parent = col.parent
            while isinstance(parent, exp.Paren):
                parent = parent.parent
            if isinstance(parent, arith):
                out.add(col.name)
            elif isinstance(parent, compare):
                other = parent.expression if parent.this is col else parent.this
                if isinstance(other, exp.Literal) and not other.is_string:
                    out.add(col.name)
    return out


def _parse(sql: str) -> exp.Expression | None:
    try:
        return sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.ParseError:
        return None


def _table_name(t: exp.Expression | None) -> str | None:
    return t.name.lower() if isinstance(t, exp.Table) else None


def _unsupported_select(sel: exp.Select) -> str | None:
    for key in ("with", "having", "limit", "offset", "qualify", "windows"):
        if sel.args.get(key):
            return f"{key.upper()} has no SSIS component"
    for node in sel.walk():
        if isinstance(node, (exp.Subquery, exp.Exists, exp.Window)):
            return "subqueries and window functions have no SSIS component"
    return None


def _strip(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


class FlowBuilder:
    def __init__(
        self,
        job: Job,
        pkg: Package,
        flow: DataFlow,
        crm: tuple[str, str],
        file_root: str,
        metadata: Any = None,
    ):
        self.job = job
        self.pkg = pkg
        self.flow = flow
        self.crm = crm
        self.job_dir: Path | None = None
        self.file_root = file_root
        self.metadata = metadata
        self.streams: dict[str, Stream] = {}
        self.items: list[Item] = []
        self.var_kinds = {
            k: (BOOL if isinstance(v, bool) else NUM if isinstance(v, int | float) else STR)
            for k, v in job.vars.items()
        }
        self.numeric = numeric_hints(job)
        self.lookup_sources: dict[str, str] = {}  # source name -> step that consumes it
        self.notes: list[str] = []

    # Reporting

    def item(self, construct: str, component: str, status: str, note: str = "") -> None:
        self.items.append(Item(self.job.job, construct, component, status, note))

    def add(self, c: Component) -> Component:
        return self.flow.add(c)

    def connect(self, stream: Stream, port: Port) -> None:
        self.flow.connect(stream.feed.take(), port)
        if port.owner is not None:
            self.flow.assign(port.owner)

    def register(self, name: str, stream: Stream) -> None:
        self.streams[name.lower()] = stream

    def stream(self, name: str) -> Stream:
        s = self.streams.get(name.lower())
        if s is None:
            raise NotMappable(f"table '{name}' is not produced by this job")
        return s

    # Entry point

    def build(self) -> None:
        self._plan_lookups()
        order = self.job.execution_order()
        steps = {s.name.lower(): s for s in self.job.steps}
        for node in order:
            if node in {k.lower() for k in self.job.sources}:
                name = next(k for k in self.job.sources if k.lower() == node)
                if name.lower() in self.lookup_sources:
                    continue
                self.source(name, self.job.sources[name])
            elif node.startswith("dest["):
                self.destination(self.job.destinations[int(node[5:-1])])
            elif node in steps:
                self.step(steps[node])
        for t in self.job.todo:
            lines = [f"{TODO_PREFIX} ({t.kind}) {t.component}: {t.reason}"]
            if t.original:
                lines.append(f"Original: {t.original}")
            if t.file:
                lines.append(f"File: {t.file}")
            self.flow.annotate("\n".join(lines))
        if self.job.todo:
            self.item("todo", "annotation", "exact", f"{len(self.job.todo)} TODO note(s)")

    # Schema inference

    def source_columns(self, name: str, declared: list[str]) -> list[str]:
        if declared:
            return list(declared)
        found: list[str] = []
        key = name.lower()
        for s in self.job.steps:
            if s.sql is None:
                if key in s.reads():
                    found += [c for c in _referenced_columns(s, key) if c not in found]
                continue
            tree = _parse(s.sql)
            if tree is None:
                continue
            tables = {_table_name(t): t for t in tree.find_all(exp.Table)}
            if key not in tables:
                continue
            alias = tables[key].alias_or_name.lower()
            single = len(tables) == 1
            produced = set(tree.named_selects) if isinstance(tree, exp.Select) else set()
            for col in tree.find_all(exp.Column):
                q = col.table.lower() if col.table else None
                if (q in (alias, key)) or (q is None and single and col.name not in produced):
                    if col.name not in found:
                        found.append(col.name)
        for d in self.job.destinations:
            if d.from_.lower() != key:
                continue
            for m in d.columns.values():
                c = m if isinstance(m, str) else m.column
                if c and c not in found:
                    found.append(c)
            if d.when and (t := _parse(f"SELECT 1 WHERE {d.when}")) is not None:
                for col in t.find_all(exp.Column):
                    if col.name not in found:
                        found.append(col.name)
        return found

    # Sources

    def _source_stream(self, port: Port, names: list[str], externals: bool) -> Stream:
        cols: dict[str, OutCol] = {}
        for n in names:
            kind = NUM if n in self.numeric else STR
            c = _new_col(port, n, kind, external=n if externals else None)
            c.attrs.update(
                {
                    "errorOrTruncationOperation": "Conversion",
                    "errorRowDisposition": "FailComponent",
                    "truncationRowDisposition": "FailComponent",
                }
            )
            cols[n] = c
            t, attrs = _dtype(kind)
            port.externals.append(ExtCol(n, t, attrs))
        return Stream(Feed(self.flow, port), cols)

    def source(self, name: str, src: Any) -> None:
        if isinstance(src, DataverseSource):
            fetch, status, note = self._fetchxml(src)
            c = self.add(C.dataverse_source(name, fetch, self.crm))
            out = c.output("Primary Output")
            names = self.source_columns(name, src.columns)
            self.register(name, self._source_stream(out, names, True))
            if src.key_filter:
                status, note = "approximate", "key_filter not exported (reads every record)"
            self.item(f"source {name}", "Dataverse Source (KingswaySoft)", status, note)
        elif isinstance(src, CsvSource):
            o = {
                "codepage": C.CODEPAGE.get(src.encoding.lower(), 65001),
                "header": src.header,
                "delimiter": src.delimiter,
                "quote": src.quote,
                "empty_as_null": src.empty_as_null,
                "trim": src.trim,
                "skip_rows": src.skip_rows,
                "skip_empty_rows": src.skip_empty_rows,
            }
            c = self.add(C.flat_file_source(name, windows_path(src.path, self.file_root), o))
            out = c.output("Primary Output")
            names = self.source_columns(name, src.columns)
            self.register(name, self._source_stream(out, names, True))
            approx = []
            if src.encoding.lower() not in C.CODEPAGE:
                approx.append(f"encoding {src.encoding}")
            if src.quote not in C.QUALIFIERS:
                approx.append(f"quote {src.quote!r}")
            if not src.columns:
                approx.append("columns inferred from the steps that read it")
            if src.types or src.infer_types:
                approx.append("column types (types / infer_types) are not exported")
            self.item(
                f"source {name}",
                "Premium Flat File Source (KingswaySoft)",
                "approximate" if approx else "exact",
                "; ".join(approx),
            )
        elif isinstance(src, XlsxSource):
            c = self.add(
                C.excel_source(
                    name, windows_path(src.path, self.file_root), src.sheet, src.header_row
                )
            )
            out = c.output("Primary Output")
            names = self.source_columns(name, src.columns)
            self.register(name, self._source_stream(out, names, True))
            self.item(f"source {name}", "Excel Source (KingswaySoft)", "exact")

    def _fetchxml(self, src: DataverseSource) -> tuple[str, str, str]:
        if src.fetchxml:
            return src.fetchxml, "exact", ""
        assert src.sql is not None
        if self.metadata is not None:
            try:
                from d365tool.sql.translator import translate

                return (
                    translate(src.sql, self.metadata).fetchxml,
                    "approximate",
                    ("SQL source translated to FetchXML"),
                )
            except Exception as e:  # noqa: BLE001
                note = f"SQL not translated ({e})"
        else:
            note = "SQL source needs metadata to translate (use --profile)"
        tree = _parse(src.sql)
        entity = "TODO_entity"
        attrs: list[str] = []
        if isinstance(tree, exp.Select):
            entity = _table_name(tree.args.get("from_") and tree.args["from_"].this) or entity
            attrs = [n for n in tree.named_selects if n != "*"]
        body = (
            "".join(f'\n    <attribute name="{a}" />' for a in attrs) or "\n    <all-attributes />"
        )
        self.flow.annotate(
            f"{TODO_PREFIX} (dataverse_source) {entity}: replace the FetchXML; "
            f"the job read it with SQL:\n{src.sql}"
        )
        return (
            f'<fetch>\n  <entity name="{entity}">{body}\n  </entity>\n</fetch>',
            ("approximate"),
            note,
        )

    # Steps

    def step(self, s: Step) -> None:
        if s.todo:
            return self.placeholder(s, "the step has TODO items")
        if s.script is not None and s.script.language != "python":
            return self._script_component(s)
        if s.script is not None:
            return self.placeholder(s, "Python script step (no SSIS equivalent; kept as YAML)")
        if s.transform is not None:
            return self.transform(s)
        before = {id(c) for c in self.flow.components}
        self._sql_step(s)
        # Mark what a SQL step became, so the importer gives the SQL back (not a transform).
        for c in self.flow.components:
            placeholder = c.description.startswith(SQL_MARKER + " ")
            if id(c) not in before and not placeholder and FROM_SQL not in c.description:
                c.description = f"{c.description} {FROM_SQL}".strip()

    def _sql_step(self, s: Step) -> None:
        tree = _parse(s.sql)
        if tree is None:
            return self.placeholder(s, "SQL does not parse")
        snap = self._snapshot()
        try:
            if isinstance(tree, exp.Union):
                return self.union(s, tree)
            if not isinstance(tree, exp.Select):
                return self.placeholder(s, f"{type(tree).__name__} statement")
            why = _unsupported_select(tree)
            if why:
                return self.placeholder(s, why)
            if tree.args.get("joins"):
                if self.lookup(s, tree):
                    return
                return self.merge_join(s, tree)
            if tree.args.get("group") or any(
                isinstance(e, exp.AggFunc) for e in tree.find_all(exp.AggFunc)
            ):
                return self.aggregate(s, tree)
            if tree.args.get("order") or tree.args.get("distinct"):
                return self.sort(s, tree)
            return self.projection(s, tree)
        except NotMappable as e:
            self._restore(snap)
            return self.placeholder(s, str(e))

    def _snapshot(self) -> tuple[DataFlow, dict[str, Stream]]:
        return copy.deepcopy((self.flow, self.streams))

    def _restore(self, snap: tuple[DataFlow, dict[str, Stream]]) -> None:
        old = self.flow
        self.flow, self.streams = copy.deepcopy(snap)
        for t in self.pkg.tasks:
            if t.flow is old:
                t.flow = self.flow

    def _from(self, sel: exp.Select) -> str:
        frm = sel.args.get("from_") or sel.args.get("from")
        name = _table_name(frm.this if frm else None)
        if name is None:
            raise NotMappable("FROM must name one table")
        return name

    def _resolver(self, stream: Stream):
        def resolve(name: str, table: str | None) -> ColRef:
            return stream.ref(name)

        return resolve

    def render(self, node: exp.Expression, stream: Stream) -> Rendered:
        return to_ssis(node, self._resolver(stream), self.var_kinds)

    def filter(self, stream: Stream, cond: exp.Expression, name: str, out: str) -> Stream:
        """A Conditional Split keeping the rows where `cond` is true."""
        r = self.render(cond, stream)
        c = self.add(C.conditional_split(name))
        inp = c.input(
            "Conditional Split Input", description="Input to the Conditional Split Transformation"
        )
        for ref in r.columns:
            inp.use(_by_lineage(stream, ref.lineage))
        self.flow.assign(c)
        o = c.output(
            out,
            sync=inp,
            errorOrTruncationOperation="Computation",
            errorRowDisposition="FailComponent",
            truncationRowDisposition="FailComponent",
        )
        o.props = [
            prop("Expression", r.expr, containsID="true", description="Specifies the expression."),
            prop(
                "FriendlyExpression",
                r.friendly,
                containsID="true",
                expressionType="Notify",
                description="Specifies the friendly version of the expression.",
            ),
            prop("EvaluationOrder", 0, description="Specifies the position of the condition."),
        ]
        d = c.output("Conditional Split Default Output", sync=inp)
        d.props = [prop("IsDefaultOut", True)]
        c.error_output(inp, "Conditional Split Error Output")
        self.flow.assign(c)
        self.connect(stream, inp)
        return Stream(Feed(self.flow, o), dict(stream.cols), list(stream.sort))

    def derive(
        self, stream: Stream, items: list[tuple[str, exp.Expression]], name: str, keep_all: bool
    ) -> Stream:
        """A Derived Column adding (or replacing) `items`; plain columns pass through."""
        plain: dict[str, OutCol] = {}
        computed: list[tuple[str, Rendered, bool]] = []
        for out_name, node in items:
            node = _strip(node)
            if isinstance(node, exp.Column) and node.name.lower() == out_name.lower():
                plain[out_name] = stream.col(node.name)
                continue
            r = self.render(node, stream)
            replace = any(k.lower() == out_name.lower() for k in stream.cols)
            computed.append((out_name, r, replace))
        if not computed:
            if keep_all:
                return stream
            return Stream(stream.feed, dict(plain), [s for s in stream.sort if s in plain])
        c = self.add(C.derived_column(name))
        inp = c.input(
            "Derived Column Input", description="Input to the Derived Column Transformation"
        )
        o = c.output(
            "Derived Column Output",
            sync=inp,
            description="Default Output of the Derived Column Transformation",
        )
        result: dict[str, OutCol] = dict(stream.cols) if keep_all else {}
        if not keep_all:
            for out_name, _ in items:
                if out_name in plain:
                    result[out_name] = plain[out_name]
        for out_name, r, replace in computed:
            for ref in r.columns:
                inp.use(_by_lineage(stream, ref.lineage))
            exprs = [
                prop(
                    "Expression", r.expr, containsID="true", description="Derived Column Expression"
                ),
                prop(
                    "FriendlyExpression",
                    r.friendly,
                    containsID="true",
                    expressionType="Notify",
                    description="Derived Column Friendly Expression",
                ),
            ]
            if replace:
                up = stream.col(out_name)
                ic = InCol(up, usage="readWrite", props=exprs)
                inp.in_cols = [x for x in inp.in_cols if x.upstream is not up] + [ic]
                key = next((k for k in result if k.lower() == out_name.lower()), out_name)
                result[key] = up
            else:
                col = _new_col(o, out_name, r.kind)
                col.attrs.update(
                    {
                        "errorOrTruncationOperation": "Computation",
                        "errorRowDisposition": "FailComponent",
                        "truncationRowDisposition": "FailComponent",
                    }
                )
                col.props = exprs
                result[out_name] = col
        if not keep_all:
            result = {n: result[n] for n, _ in items if n in result}
        c.error_output(inp, "Derived Column Error Output")
        self.flow.assign(c)
        self.connect(stream, inp)
        return Stream(Feed(self.flow, o), result, [s for s in stream.sort if s in result])

    def _items(
        self, sel: exp.Select, stream: Stream
    ) -> tuple[bool, list[tuple[str, exp.Expression]]]:
        star = False
        items: list[tuple[str, exp.Expression]] = []
        for e in sel.expressions:
            if isinstance(e, exp.Star) or (
                isinstance(e, exp.Column) and isinstance(e.this, exp.Star)
            ):
                star = True
                continue
            name = e.alias_or_name
            if not name:
                raise NotMappable(f"select item {e.sql('sqlite')} needs a name")
            items.append((name, e.this if isinstance(e, exp.Alias) else e))
        return star, items

    def projection(self, s: Step, sel: exp.Select) -> None:
        src = self.stream(self._from(sel))
        star, items = self._items(sel, src)
        where = sel.args.get("where")
        trivial = all(
            isinstance(_strip(n), exp.Column) and _strip(n).name.lower() == o.lower()
            for o, n in items
        )
        if where is not None and trivial:
            st = self.filter(src, where.this, s.name, s.name)
            if not star:
                st = Stream(st.feed, {o: st.col(_strip(n).name) for o, n in items})
            self.register(s.name, st)
            self.item(
                f"step {s.name}",
                "Conditional Split",
                "exact" if star else "approximate",
                "" if star else "column selection is not kept",
            )
            return
        if where is not None:
            src = self.filter(src, where.this, f"{s.name} where", "rows")
        out = self.derive(src, items, s.name, star)
        self.register(s.name, out)
        if where is None and trivial:
            self.item(
                f"step {s.name}",
                "(column selection, no component)",
                "approximate",
                "the step's table is not re-created on import; readers use its input",
            )
        else:
            label = "Conditional Split + Derived Column" if where is not None else "Derived Column"
            self.item(
                f"step {s.name}",
                label,
                "exact" if star or trivial else "approximate",
                "" if star or trivial else "re-imports as SELECT *, ... (extra columns)",
            )

    def _prepare(
        self, sel: exp.Select, s: Step
    ) -> tuple[Stream, bool, list[tuple[str, exp.Expression]]]:
        src = self.stream(self._from(sel))
        where = sel.args.get("where")
        if where is not None:
            src = self.filter(src, where.this, f"{s.name} where", "rows")
        star, items = self._items(sel, src)
        return src, star, items

    def sort(self, s: Step, sel: exp.Select) -> None:
        src, star, items = self._prepare(sel, s)
        exprs = [(o, n) for o, n in items if not isinstance(_strip(n), exp.Column)]
        if exprs:
            src = self.derive(src, exprs, f"{s.name} columns", True)
            items = [(o, exp.column(o) if (o, n) in exprs else n) for o, n in items]
        chosen: dict[str, OutCol] = dict(src.cols) if star else {}
        for o, n in items:
            chosen[o] = src.col(_strip(n).name)
        selected = list(chosen.items())
        keys: list[tuple[OutCol, bool, bool]] = []
        order = sel.args.get("order")
        for ordered in order.expressions if order else []:
            node = _strip(ordered.this)
            nocase = False
            if isinstance(node, exp.Collate):
                nocase = str(node.expression.name).upper() == "NOCASE"
                node = _strip(node.this)
            if not isinstance(node, exp.Column):
                raise NotMappable("ORDER BY must use columns")
            match = next((c for o, c in selected if o.lower() == node.name.lower()), None)
            keys.append((match or src.col(node.name), bool(ordered.args.get("desc")), nocase))
        distinct = bool(sel.args.get("distinct"))
        if not keys:
            keys = [(c, False, False) for _, c in selected]
        c = self.add(C.sort(s.name, distinct))
        inp = c.input("Sort Input")
        o = c.output("Sort Output", is_sorted=True)
        key_pos = {id(col): (i + 1, desc, nocase) for i, (col, desc, nocase) in enumerate(keys)}
        seen: set[int] = set()
        for col in [x for _, x in selected] + [k for k, _, _ in keys]:
            if id(col) in seen:
                continue
            seen.add(id(col))
            pos, desc, nocase = key_pos.get(id(col), (0, False, False))
            inp.use(
                col,
                props=[
                    prop(
                        "NewComparisonFlags",
                        1 if nocase else 0,
                        description="Specifies the comparison options for character data.",
                    ),
                    prop(
                        "NewSortKeyPosition",
                        -pos if desc else pos,
                        description="Specifies the sort order of the column.",
                    ),
                ],
            )
        result: dict[str, OutCol] = {}
        for out_name, col in selected:
            pos = key_pos.get(id(col), (0, False, False))[0]
            oc = o.col(out_name, col.dtype, attrs=_size(col), sort_key=pos)
            oc.kind = col.kind
            oc.props = [
                prop(
                    "SortColumnId",
                    "#{" + col.lineage + "}",
                    containsID="true",
                    description="Specifies the lineage identifier of the input column "
                    "that is associated with this output column.",
                )
            ]
            result[out_name] = oc
        self.flow.assign(c)
        self.connect(src, inp)
        by_col = {id(col): out for out, col in selected}
        sort_names = [by_col[id(k)] for k, _, _ in keys if id(k) in by_col]
        self.register(s.name, Stream(Feed(self.flow, o), result, sort_names))
        self.item(
            f"step {s.name}",
            "Sort" + (" (remove duplicates)" if distinct else ""),
            "exact" if order else "approximate",
            "" if order else "DISTINCT without ORDER BY re-imports with an ORDER BY",
        )

    def aggregate(self, s: Step, sel: exp.Select) -> None:
        src, star, items = self._prepare(sel, s)
        if star:
            raise NotMappable("SELECT * with GROUP BY")
        group = sel.args.get("group")
        group_cols = {
            _strip(g).name.lower()
            for g in (group.expressions if group else [])
            if isinstance(_strip(g), exp.Column)
        }
        if group and len(group_cols) != len(group.expressions):
            raise NotMappable("GROUP BY must list columns")
        c = self.add(C.aggregate(s.name))
        inp = c.input("Aggregate Input 1")
        o = c.output("Aggregate Output 1")
        o.props = [
            prop("KeyScale", 0, typeConverter="KeyScaleType"),
            prop("Keys", None, "System.Null"),
        ]
        result: dict[str, OutCol] = {}
        listed: set[str] = set()
        for out_name, node in items:
            node = _strip(node)
            src_col: OutCol | None = None
            if isinstance(node, exp.Column):
                if node.name.lower() not in group_cols:
                    raise NotMappable(f"{node.name} is neither grouped nor aggregated")
                code, src_col = 0, src.col(node.name)
                listed.add(node.name.lower())
            elif isinstance(node, exp.Count):
                arg = node.this
                if isinstance(arg, exp.Star) or arg is None:
                    code = 2
                elif isinstance(arg, exp.Distinct):
                    code, src_col = 3, src.col(_col_name(arg.expressions[0]))
                else:
                    code, src_col = 1, src.col(_col_name(arg))
            elif isinstance(node, (exp.Sum, exp.Avg, exp.Min, exp.Max)):
                code = {exp.Sum: 4, exp.Avg: 5, exp.Min: 6, exp.Max: 7}[type(node)]
                src_col = src.col(_col_name(node.this))
            else:
                raise NotMappable(f"{node.sql('sqlite')} is not an SSIS aggregation")
            if src_col is not None:
                inp.use(src_col)
            if code in (1, 2, 3):
                dtype, kind, attrs = "ui8", NUM, {}
            elif code == 5 or (
                code == 4 and src_col is not None and src_col.dtype not in ("i4", "i8", "i2", "ui8")
            ):
                dtype, kind, attrs = "r8", NUM, {}
            elif code == 4:
                dtype, kind, attrs = "i8", NUM, {}
            else:
                assert src_col is not None
                dtype, kind = src_col.dtype, src_col.kind
                attrs = _size(src_col)
            oc = o.col(out_name, dtype, attrs=attrs)
            oc.kind = kind
            oc.props = [
                prop(
                    "AggregationColumnId",
                    "#{" + src_col.lineage + "}" if src_col else "",
                    "System.Int32",
                    containsID="true",
                    description="Specifies the ID of the input column used in the aggregation.",
                ),
                prop(
                    "AggregationType",
                    code,
                    typeConverter="AggregationType",
                    description="Specifies the type of aggregation.",
                ),
                prop(
                    "IsBig",
                    1 if code in (1, 2, 3, 4) else 0,
                    description="Indicates whether the column requires special handling.",
                ),
                prop(
                    "AggregationComparisonFlags",
                    0,
                    description="Specifies the string comparison options.",
                ),
            ]
            result[out_name] = oc
        if listed != group_cols:
            raise NotMappable("every GROUP BY column must be selected")
        self.flow.assign(c)
        self.connect(src, inp)
        st = Stream(Feed(self.flow, o), result)
        if sel.args.get("order"):
            raise NotMappable("ORDER BY after GROUP BY")
        self.register(s.name, st)
        self.item(f"step {s.name}", "Aggregate", "exact")

    def union(self, s: Step, tree: exp.Union) -> None:
        branches: list[exp.Expression] = []

        def flatten(n: exp.Expression) -> None:
            if isinstance(n, exp.Union):
                if n.args.get("distinct"):
                    raise NotMappable("UNION (distinct) is not UNION ALL")
                flatten(n.this)
                flatten(n.expression)
            else:
                branches.append(n)

        flatten(tree)
        prepared: list[tuple[Stream, list[OutCol]]] = []
        names: list[str] | None = None
        for i, b in enumerate(branches):
            if (
                not isinstance(b, exp.Select)
                or b.args.get("joins")
                or b.args.get("group")
                or b.args.get("order")
            ):
                raise NotMappable("UNION ALL branches must be simple SELECTs")
            why = _unsupported_select(b)
            if why:
                raise NotMappable(why)
            src = self.stream(self._from(b))
            where = b.args.get("where")
            if where is not None:
                src = self.filter(src, where.this, f"{s.name} where {i + 1}", "rows")
            star, items = self._items(b, src)
            if star and items:
                raise NotMappable("UNION ALL branch mixes * and columns")
            if star:
                cols = list(src.cols.items())
            else:
                exprs = [(o, n) for o, n in items if not isinstance(_strip(n), exp.Column)]
                if exprs:
                    src = self.derive(src, exprs, f"{s.name} input {i + 1}", True)
                cols = [(o, src.col(o if (o, n) in exprs else _strip(n).name)) for o, n in items]
            if names is None:
                names = [o for o, _ in cols]
            elif len(cols) != len(names):
                raise NotMappable("UNION ALL branches have different column counts")
            prepared.append((src, [c for _, c in cols]))
        assert names is not None
        c = self.add(C.union_all(s.name))
        o = c.output("Union All Output 1")
        result: dict[str, OutCol] = {}
        first = prepared[0][1]
        for n, col in zip(names, first, strict=True):
            oc = o.col(n, col.dtype, attrs=_size(col))
            oc.kind = col.kind
            result[n] = oc
        for i, (src, cols) in enumerate(prepared):
            inp = c.input(f"Union All Input {i + 1}")
            for col, oc in zip(cols, result.values(), strict=True):
                inp.use(
                    col,
                    props=[
                        prop(
                            "OutputColumnLineageID",
                            "#{" + oc.lineage + "}",
                            containsID="true",
                            description="Specifies the lineage ID of the output "
                            "column associated with this input column.",
                        )
                    ],
                )
            self.flow.assign(c)
            self.connect(src, inp)
        self.register(s.name, Stream(Feed(self.flow, o), result))
        self.item(f"step {s.name}", "Union All", "exact")

    def merge_join(self, s: Step, sel: exp.Select) -> None:
        joins = sel.args["joins"]
        if (
            len(joins) != 1
            or sel.args.get("where")
            or sel.args.get("group")
            or sel.args.get("order")
            or sel.args.get("distinct")
        ):
            raise NotMappable(
                "only a single two-table join without WHERE / GROUP / ORDER maps to Merge Join"
            )
        frm = sel.args.get("from_") or sel.args.get("from")
        lt, j = frm.this, joins[0]
        rt = j.this
        if not isinstance(lt, exp.Table) or not isinstance(rt, exp.Table):
            raise NotMappable("join inputs must be tables")
        side = (j.args.get("side") or "").upper()
        kind = (j.args.get("kind") or "").upper()
        if kind in ("CROSS",) or (kind and kind not in ("INNER", "OUTER")):
            raise NotMappable(f"{kind} JOIN has no SSIS component")
        join_type = {"": 2, "LEFT": 1, "FULL": 0, "RIGHT": 1}[side]
        la, ra = lt.alias_or_name.lower(), rt.alias_or_name.lower()
        lname, rname = lt.name.lower(), rt.name.lower()
        if side == "RIGHT":
            la, ra, lname, rname = ra, la, rname, lname
        lsrc, rsrc = self.stream(lname), self.stream(rname)
        on = j.args.get("on")
        if on is None:
            raise NotMappable("join needs ON")
        pairs: list[tuple[str, str]] = []
        ops: set[str] = set()
        for cond in _conjuncts(on):
            cond = _strip(cond)
            if isinstance(cond, exp.EQ):
                ops.add("=")
            elif isinstance(cond, exp.NullSafeEQ) or (
                isinstance(cond, exp.Is) and isinstance(cond.expression, exp.Column)
            ):
                ops.add("IS")
            else:
                raise NotMappable("join conditions must be column = column")
            a, b = _strip(cond.this), _strip(cond.expression)
            if not isinstance(a, exp.Column) or not isinstance(b, exp.Column):
                raise NotMappable("join conditions must be column = column")
            if a.table.lower() == ra and b.table.lower() == la:
                a, b = b, a
            if a.table.lower() != la or b.table.lower() != ra:
                raise NotMappable("join columns must be qualified with the table aliases")
            pairs.append((a.name, b.name))
        if len(ops) != 1:
            raise NotMappable("join mixes = and IS")
        lkeys, rkeys = [p[0] for p in pairs], [p[1] for p in pairs]
        self._added_sorts = False
        lsrc = self._sorted(lsrc, lkeys, f"{s.name} sort left")
        rsrc = self._sorted(rsrc, rkeys, f"{s.name} sort right")
        c = self.add(C.merge_join(s.name, join_type, len(pairs), "IS" in ops))
        li = c.input("Merge Join Left Input", hasSideEffects="true")
        ri = c.input("Merge Join Right Input", hasSideEffects="true")
        ports = {la: (li, lsrc), ra: (ri, rsrc)}
        for k in lkeys:
            li.use(lsrc.col(k))
        for k in rkeys:
            ri.use(rsrc.col(k))
        o = c.output("Merge Join Output", is_sorted=True)
        result: dict[str, OutCol] = {}
        selected: list[tuple[str, str, str]] = []  # out name, alias, column
        for e in sel.expressions:
            node = e.this if isinstance(e, exp.Alias) else e
            if isinstance(node, exp.Column) and isinstance(node.this, exp.Star):
                alias = node.table.lower()
                if alias not in ports:
                    raise NotMappable("unknown table alias in select")
                selected += [(n, alias, n) for n in ports[alias][1].cols]
                continue
            if isinstance(node, exp.Star):
                selected += [(n, la, n) for n in lsrc.cols] + [(n, ra, n) for n in rsrc.cols]
                continue
            node = _strip(node)
            if not isinstance(node, exp.Column) or node.table.lower() not in ports:
                raise NotMappable("Merge Join outputs must be qualified columns")
            selected.append((e.alias_or_name, node.table.lower(), node.name))
        self.flow.assign(c)
        for out_name, alias, col_name in selected:
            port, st = ports[alias]
            up = st.col(col_name)
            ic = port.use(up)
            self.flow.assign(c)
            pos = lkeys.index(col_name) + 1 if alias == la and col_name in lkeys else 0
            oc = o.col(out_name, up.dtype, attrs=_size(up), sort_key=pos)
            oc.kind = up.kind
            oc.props = [
                prop(
                    "InputColumnID",
                    "#{" + ic.ref_id + "}",
                    "System.Int32",
                    containsID="true",
                    description="The input column associated with this output column",
                )
            ]
            result[out_name] = oc
        self.flow.assign(c)
        self.connect(lsrc, li)
        self.connect(rsrc, ri)
        sort_names = [n for n, oc in result.items() if oc.sort_key]
        sort_names.sort(key=lambda n: result[n].sort_key)
        self.register(s.name, Stream(Feed(self.flow, o), result, sort_names))
        self.item(
            f"step {s.name}",
            "Merge Join",
            "exact" if not self._added_sorts else "approximate",
            ""
            if not self._added_sorts
            else "Sort components added before the join (re-import adds sort steps)",
        )

    def _sorted(self, st: Stream, keys: list[str], name: str) -> Stream:
        have = [k.lower() for k in st.sort[: len(keys)]]
        if have == [k.lower() for k in keys]:
            return st
        self._added_sorts = True
        c = self.add(C.sort(name, False))
        inp = c.input("Sort Input")
        o = c.output("Sort Output", is_sorted=True)
        result: dict[str, OutCol] = {}
        for n, col in st.cols.items():
            pos = next((i + 1 for i, k in enumerate(keys) if k.lower() == n.lower()), 0)
            inp.use(col, props=[prop("NewComparisonFlags", 0), prop("NewSortKeyPosition", pos)])
            oc = o.col(n, col.dtype, attrs=_size(col), sort_key=pos)
            oc.kind = col.kind
            oc.props = [prop("SortColumnId", "#{" + col.lineage + "}", containsID="true")]
            result[n] = oc
        self.flow.assign(c)
        self.connect(st, inp)
        names = sorted(
            (n for n, oc in result.items() if oc.sort_key), key=lambda n: result[n].sort_key
        )
        return Stream(Feed(self.flow, o), result, names)

    # Transform steps

    def _cols(self, table: str) -> list[str] | None:
        st = self.streams.get(table.lower())
        return list(st.cols) if st is not None else None

    def _expr_node(self, text: str, stream: Stream) -> exp.Expression:
        names = {**row_count_vars(self.job), **self.job.vars}
        try:
            sql, _ = compile_expression(text, list(stream.cols), set(names))
        except Untranslatable as e:
            raise NotMappable(str(e)) from None
        tree = _parse(f"SELECT {sql}")
        if not isinstance(tree, exp.Select) or len(tree.expressions) != 1:
            raise NotMappable(f"expression {text!r} does not parse")
        # SSIS columns are typed: the numeric comparison of untyped text needs no call there.
        return strip_as_number(tree.expressions[0])

    def transform(self, s: Step) -> None:
        t = s.transform
        assert t is not None
        label = TRANSFORM_LABELS.get("data_conversion" if t.type == "cast" else t.type, t.type)
        snap = self._snapshot()
        try:
            if t.type == "derived_column":
                src = self.stream(t.input)
                items = [(k, self._expr_node(v, src)) for k, v in t.columns.items()]
                self.register(s.name, self.derive(src, items, s.name, True))
                self.item(f"step {s.name}", "Derived Column", "exact")
            elif t.type == "conditional_split":
                self._split(s)
            elif t.type == "row_count":
                self._row_count(s)
            elif t.type in ("data_conversion", "cast"):
                self._conversion(s)
            elif t.type == "audit_columns":
                self._audit(s)
            elif t.type in QUALITY_BUILDERS:
                QUALITY_BUILDERS[t.type](self, s)
            elif t.type in VIA_SQL:
                names = {**row_count_vars(self.job), **self.job.vars}
                compiled = compile_transform(s.name, t, self._cols, set(names))
                tree = _parse(compiled.tables[0][1])
                if tree is None:
                    raise NotMappable("the generated SQL does not parse")
                fake = Step(name=s.name, sql=compiled.tables[0][1], description=s.description)
                if isinstance(tree, exp.Union):
                    self.union(fake, tree)
                elif not isinstance(tree, exp.Select):
                    raise NotMappable("unexpected SQL")
                elif tree.args.get("joins"):
                    self.merge_join(fake, tree)
                elif t.type == "aggregate":
                    self.aggregate(fake, tree)
                else:
                    self.sort(fake, tree)
            else:
                raise NotMappable(f"{label} has no native SSIS component here")
        except (NotMappable, CompileError) as e:
            self._restore(snap)
            self.placeholder(s, f"{label}: {e}")

    def _split(self, s: Step) -> None:
        t = s.transform
        src = self.stream(t.input)  # type: ignore[union-attr]
        rendered = [
            (o.name, self.render(self._expr_node(o.condition, src), src)) for o in t.outputs
        ]  # type: ignore[union-attr]
        if any(n == s.name for n, _ in rendered):
            raise NotMappable("an output named like the step")
        c = self.add(C.conditional_split(s.name))
        inp = c.input(
            "Conditional Split Input", description="Input to the Conditional Split Transformation"
        )
        for _, r in rendered:
            for ref in r.columns:
                if not any(ic.upstream.lineage == ref.lineage for ic in inp.in_cols):
                    inp.use(_by_lineage(src, ref.lineage))
        self.flow.assign(c)
        for i, (oname, r) in enumerate(rendered):
            o = c.output(
                oname,
                sync=inp,
                errorOrTruncationOperation="Computation",
                errorRowDisposition="FailComponent",
                truncationRowDisposition="FailComponent",
            )
            o.props = [
                prop(
                    "Expression", r.expr, containsID="true", description="Specifies the expression."
                ),
                prop(
                    "FriendlyExpression",
                    r.friendly,
                    containsID="true",
                    expressionType="Notify",
                    description="Specifies the friendly version of the expression.",
                ),
                prop("EvaluationOrder", i, description="Specifies the position of the condition."),
            ]
            self.register(
                f"{s.name}__{oname}", Stream(Feed(self.flow, o), dict(src.cols), list(src.sort))
            )
        dname = t.default_output  # type: ignore[union-attr]
        d = c.output("Conditional Split Default Output" if dname == "default" else dname, sync=inp)
        d.props = [prop("IsDefaultOut", True)]
        self.register(
            f"{s.name}__{dname}", Stream(Feed(self.flow, d), dict(src.cols), list(src.sort))
        )
        c.error_output(inp, "Conditional Split Error Output")
        self.flow.assign(c)
        self.connect(src, inp)
        self.register(s.name, src)
        self.item(
            f"step {s.name}",
            "Conditional Split",
            "exact",
            f"{len(rendered)} output(s) + default; the all-rows table with _output is not kept",
        )

    def _row_count(self, s: Step) -> None:
        t = s.transform
        src = self.stream(t.input)  # type: ignore[union-attr]
        var = t.variable  # type: ignore[union-attr]
        c = self.add(C.row_count(s.name, var))
        inp = c.input("Row Count Input 1")
        o = c.output("Row Count Output 1", sync=inp)
        self.flow.assign(c)
        self.connect(src, inp)
        self.pkg.variables.setdefault(var, 0)
        self.register(s.name, Stream(Feed(self.flow, o), dict(src.cols), list(src.sort)))
        self.item(f"step {s.name}", "Row Count", "exact", f"into User::{var}")

    def _audit(self, s: Step) -> None:
        t = s.transform
        src = self.stream(t.input)  # type: ignore[union-attr]
        cols: dict[str, str] = t.columns  # type: ignore[union-attr]
        taken = {c.lower() for c in src.cols}
        for name, item in cols.items():
            if item not in AUDIT_LINEAGE:
                raise NotMappable(f"'{item}' has no SSIS Audit equivalent")
            if name.lower() in taken:
                raise NotMappable(f"'{name}' replaces an input column (SSIS adds new ones)")
        c = self.add(C.audit(s.name))
        inp = c.input("Audit Input")
        o = c.output("Audit Output", sync=inp)
        result = dict(src.cols)
        for name, item in cols.items():
            code, kind, attrs = AUDIT_LINEAGE[item]
            col = _new_col(o, name, kind, attrs=attrs)
            col.props = [
                prop(
                    "LineageItem",
                    code,
                    typeConverter="LineageItem",
                    description="Specifies the lineage item.",
                )
            ]
            result[name] = col
        self.flow.assign(c)
        self.connect(src, inp)
        self.register(s.name, Stream(Feed(self.flow, o), result, list(src.sort)))
        self.item(f"step {s.name}", "Audit", "exact", f"{len(cols)} column(s)")

    def _conversion(self, s: Step) -> None:
        t = s.transform
        src = self.stream(t.input)  # type: ignore[union-attr]
        if any(not cv.name for cv in t.conversions):  # type: ignore[union-attr]
            raise NotMappable("a conversion in place (SSIS adds a new column)")
        c = self.add(C.data_conversion(s.name))
        inp = c.input("Data Conversion Input", description="Data Conversion Input")
        o = c.output("Data Conversion Output", sync=inp, description="Data Conversion Output")
        result = dict(src.cols)
        for cv in t.conversions:  # type: ignore[union-attr]
            up = src.col(cv.column)
            if not any(ic.upstream is up for ic in inp.in_cols):
                inp.use(up)
            dtype, kind, attrs = CONVERT_TYPES[cv.to]
            attrs = dict(attrs)
            if cv.to == "decimal":
                attrs["scale"] = str(cv.scale or 0)
            col = o.col(cv.name, dtype, attrs=attrs)
            col.kind = kind
            col.attrs.update(
                {
                    "errorOrTruncationOperation": "Conversion",
                    "errorRowDisposition": "FailComponent",
                    "truncationRowDisposition": "FailComponent",
                }
            )
            col.props = [
                prop(
                    "SourceInputColumnLineageID",
                    "#{" + up.lineage + "}",
                    containsID="true",
                    description="Specifies the input column used as the source of data "
                    "for the conversion.",
                ),
                prop(
                    "FastParse",
                    False,
                    description="Indicates whether the column uses the faster, "
                    "locale-neutral parsing routines.",
                ),
            ]
            result[cv.name] = col
        c.error_output(inp, "Data Conversion Error Output")
        self.flow.assign(c)
        self.connect(src, inp)
        self.register(s.name, Stream(Feed(self.flow, o), result, list(src.sort)))
        self.item(f"step {s.name}", "Data Conversion", "exact")

    # Premium Service Lookup (the importer's LEFT JOIN against a key-filtered source)

    def _plan_lookups(self) -> None:
        readers: dict[str, list[str]] = {}
        for s in self.job.steps:
            if s.sql is None:
                for t in s.reads():
                    readers.setdefault(t, []).append(s.name)
                continue
            tree = _parse(s.sql)
            if tree is None:
                continue
            for t in tree.find_all(exp.Table):
                readers.setdefault(t.name.lower(), []).append(s.name)
        for d in self.job.destinations:
            readers.setdefault(d.from_.lower(), []).append("dest")
        for name, src in self.job.sources.items():
            if not isinstance(src, DataverseSource) or not src.fetchxml:
                continue
            r = readers.get(name.lower(), [])
            if len(r) != 1 or r[0] == "dest":
                continue
            step = next(s for s in self.job.steps if s.name == r[0])
            if step.todo or step.sql is None:
                continue
            if self._lookup_shape(step, name) is not None:
                self.lookup_sources[name.lower()] = step.name

    def _lookup_shape(self, s: Step, data_name: str) -> dict | None:
        sel = _parse(s.sql)
        if not isinstance(sel, exp.Select) or _unsupported_select(sel):
            return None
        joins = sel.args.get("joins") or []
        if (
            len(joins) != 1
            or sel.args.get("where")
            or sel.args.get("group")
            or sel.args.get("order")
        ):
            return None
        j = joins[0]
        if (j.args.get("side") or "").upper() != "LEFT" or not isinstance(j.this, exp.Table):
            return None
        frm = sel.args.get("from_") or sel.args.get("from")
        if frm is None or not isinstance(frm.this, exp.Table):
            return None
        if j.this.name.lower() != data_name.lower():
            return None
        src = self.job.sources[data_name]
        entity = _simple_fetch(src.fetchxml or "")
        if entity is None:
            return None
        ua, ra = frm.this.alias_or_name.lower(), j.this.alias_or_name.lower()
        conds = []
        on = j.args.get("on")
        for cond in _conjuncts(on) if on is not None else []:
            cond = _strip(cond)
            if not isinstance(cond, exp.EQ):
                return None
            a, b = _strip(cond.this), _strip(cond.expression)
            guid = isinstance(a, exp.Lower) and isinstance(b, exp.Lower)
            if guid:
                a, b = _strip(a.this), _strip(b.this)
            if not isinstance(a, exp.Column) or not isinstance(b, exp.Column):
                return None
            if a.table.lower() == ua:
                a, b = b, a
            if a.table.lower() != ra or b.table.lower() != ua:
                return None
            conds.append((a.name, b.name, guid))
        if not conds:
            return None
        items: list[tuple[str, str, str]] = []  # (kind, out name, column)
        for e in sel.expressions:
            node = _strip(e.this if isinstance(e, exp.Alias) else e)
            if (
                isinstance(node, exp.Column)
                and isinstance(node.this, exp.Star)
                and node.table.lower() == ua
            ):
                items.append(("star", "", ""))
            elif isinstance(node, exp.Column) and node.table.lower() == ua:
                items.append(("pass", e.alias_or_name, node.name))
            elif isinstance(node, exp.Column) and node.table.lower() == ra:
                items.append(("field", e.alias_or_name, node.name))
            elif (
                isinstance(node, exp.Not)
                and isinstance(node.this, exp.Is)
                and isinstance(node.this.this, exp.Column)
                and e.alias_or_name.endswith("_MatchFound")
            ):
                items.append(("match", e.alias_or_name, node.this.this.name))
            else:
                return None
        return {"entity": entity, "conds": conds, "items": items, "up": frm.this.name}

    def lookup(self, s: Step, sel: exp.Select) -> bool:
        data = next((k for k, v in self.lookup_sources.items() if v == s.name), None)
        if data is None:
            return False
        name = next(k for k in self.job.sources if k.lower() == data)
        shape = self._lookup_shape(s, name)
        if shape is None:
            return False
        up = self.stream(shape["up"])
        conditions = [
            {
                "value": {"input_column_name": up.col(col).name},
                "field_name": field_name,
                "data_type": "DT_GUID" if guid else "DT_WSTR",
                "operator": "equal to",
            }
            for field_name, col, guid in shape["conds"]
        ]
        c = self.add(C.service_lookup(s.name, shape["entity"], json.dumps(conditions), self.crm))
        inp = c.input(
            "Primary Input",
            errorOrTruncationOperation="Insert",
            errorRowDisposition="FailComponent",
        )
        o = c.output("Default Ouptut")
        err = c.output("Error Ouptut", is_error=True)
        err.col("ErrorCode", "i4", special=1)
        err.col("ErrorColumn", "i4", special=2)
        passthrough: list[tuple[str, OutCol]] = []
        for kind, out_name, col in shape["items"]:
            if kind == "star":
                passthrough += list(up.cols.items())
            elif kind == "pass":
                passthrough.append((out_name, up.col(col)))
        result: dict[str, OutCol] = {}
        for out_name, upc in passthrough:
            oc = o.col(out_name, upc.dtype, attrs=_size(upc))
            oc.kind = upc.kind
            ec = err.col(out_name, upc.dtype, attrs=dict(oc.attrs))
            inp.use(
                upc,
                props=[
                    prop(
                        "AsyncErrorOutputColumnId",
                        "#{" + ec.ref_id + "}",
                        "System.Int32",
                        containsID="true",
                        description="The asynchronous error output column of this input column.",
                    ),
                    prop(
                        "AsyncDefaultOutputColumnId",
                        "#{" + oc.ref_id + "}",
                        "System.Int32",
                        containsID="true",
                        description="The asynchronous default output column of this input column.",
                    ),
                ],
            )
            self.flow.assign(c)
            result[out_name] = oc
        for _, col, _ in shape["conds"]:
            if not any(ic.upstream is up.col(col) for ic in inp.in_cols):
                inp.use(up.col(col))
        inp.externals = [ExtCol(up.col(col).name, "empty") for _, col, _ in shape["conds"]]
        for kind, out_name, col in shape["items"]:
            if kind == "field":
                k = (
                    GUID
                    if col.lower() == f"{shape['entity']}id"
                    else NUM
                    if out_name in self.numeric
                    else STR
                )
                oc = _new_col(o, out_name, k, external=col)
                o.externals.append(
                    ExtCol(
                        col,
                        oc.dtype,
                        dict(oc.attrs),
                        [
                            prop(
                                "TargetColumnId",
                                "#{" + oc.ref_id + "}",
                                "System.Int32",
                                containsID="true",
                            )
                        ],
                    )
                )
                result[out_name] = oc
            elif kind == "match":
                result[out_name] = _new_col(o, out_name, BOOL)
        self.flow.assign(c)
        self.connect(up, inp)
        self.register(s.name, Stream(Feed(self.flow, o), result))
        src = self.job.sources[name]
        approx = []
        if name.lower() != f"{s.name}_data".lower():
            approx.append(f"lookup source re-imports as {s.name}_data")
        if src.key_filter and src.key_filter.batch_size != 200:
            approx.append("key_filter batch size")
        if any(kind == "star" for kind, _, _ in shape["items"]):
            approx.append("u.* re-imports as an explicit column list")
        self.item(
            f"step {s.name} + source {name}",
            "Premium Service Lookup (KingswaySoft)",
            "approximate" if approx else "exact",
            "; ".join(approx),
        )
        return True

    # Fallback

    def placeholder(self, s: Step, reason: str) -> None:
        if s.sql is None:
            return self._yaml_placeholder(s, reason)
        tree = _parse(s.sql)
        tables = []
        if tree is not None:
            ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
            for t in tree.find_all(exp.Table):
                n = t.name.lower()
                if n not in ctes and n not in tables:
                    tables.append(n)
        inputs = [t for t in tables if t in self.streams]
        names: list[str] = []
        if isinstance(tree, exp.Select):
            names = [n for n in tree.named_selects if n and n != "*"]
            if (
                any(
                    isinstance(e, exp.Star)
                    or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star))
                    for e in tree.expressions
                )
                and inputs
            ):
                names = list(self.streams[inputs[0]].cols) + [
                    n for n in names if n not in self.streams[inputs[0]].cols
                ]
        elif isinstance(tree, exp.Union):
            first = tree
            while isinstance(first, exp.Union):
                first = first.this
            if isinstance(first, exp.Select):
                names = [n for n in first.named_selects if n != "*"]
                if not names and inputs:
                    names = list(self.streams[inputs[0]].cols)
        if not names and inputs:
            names = list(self.streams[inputs[0]].cols)
        lines = [
            f"{SQL_MARKER} {s.name}: replace this placeholder with a transformation "
            "that produces the rows of the SQL below."
        ]
        if s.description:
            lines.append(f"Description: {s.description}")
        if len(inputs) > 1:
            lines.append("Reads: " + ", ".join(inputs))
        lines += [f"{TODO_PREFIX}: {t}" for t in s.todo]
        desc = "\n".join(lines) + SQL_SEPARATOR + s.sql
        c = self.add(C.script_placeholder(s.name, desc))
        inp = c.input("Input 0", hasSideEffects="true") if inputs else None
        o = c.output("Output 0")
        result: dict[str, OutCol] = {}
        for n in names:
            kind = NUM if n in self.numeric else ANY
            if inputs and n in self.streams[inputs[0]].cols:
                kind = self.streams[inputs[0]].cols[n].kind
            result[n] = _new_col(o, n, kind)
        if inp is not None:
            first = self.streams[inputs[0]]
            for col in first.cols.values():
                inp.use(col)
            self.flow.assign(c)
            self.connect(first, inp)
        self.flow.assign(c)
        self.register(s.name, Stream(Feed(self.flow, o), result))
        note = reason
        if len(inputs) > 1:
            note += f"; reads {len(inputs)} tables, only {inputs[0]} is connected"
        self.item(f"step {s.name}", "Script Component placeholder", "placeholder", note)

    def _script_component(self, s: Step) -> None:
        """A C# / VB.NET script step: a Script Component holding its source code (and the
        step's YAML, so the importer gives the same step back)."""
        spec = s.script
        assert spec is not None
        code = spec.code
        if code is None and spec.file:
            base = self.job_dir
            p = user_path(spec.file, base) if base is not None else None
            try:
                code = p.read_text(encoding="utf-8-sig") if p is not None else None
            except OSError:
                code = None
        c = self._yaml_placeholder(
            s,
            "C# / VB.NET source kept in a Script Component: open Edit Script in SSIS once so "
            "it regenerates the buffer classes and builds",
            status="exact",
            head=f"{SQL_MARKER} {s.name}: {'VB.NET' if spec.language == 'vb' else 'C#'} "
            "script step (its settings in the YAML below).",
        )
        ext = ".vb" if spec.language == "vb" else ".cs"
        name = Path(spec.file).name if spec.file else "main" + ext
        for p in c.props:
            if p.name == "SourceCode" and code:
                p.array = [name, "UTF8", code]
            elif p.name == "ScriptLanguage":
                p.value = "VisualBasic" if spec.language == "vb" else "CSharp"
            elif p.name == "ReadWriteVariables":
                used = [v for v in self.job.vars if re.search(rf"\b{re.escape(v)}\b", code or "")]
                p.value = ",".join(f"User::{v}" for v in used) or None
        if not code:
            self.items[-1].note += f"; the script file {spec.file} was not found (no source)"

    def _yaml_placeholder(
        self, s: Step, reason: str, status: str = "placeholder", head: str | None = None
    ) -> Component:
        """A transform or script step kept as YAML in a Script Component placeholder; the
        importer reads it back unchanged."""
        import yaml

        inputs = [t for t in s.reads() if t in self.streams]
        order = [t.lower() for t in (_ordered_reads(s))]
        inputs = [t for t in order if t in inputs]
        names: list[str] = []
        names_cols = None
        try:
            if s.transform is not None:
                st = {t: self._cols(t) for t in s.reads()}
                compiled = compile_transform(s.name, s.transform, lambda t: st.get(t.lower()))
                names_cols = _select_names(compiled.tables[0][1])
        except CompileError:
            names_cols = None
        if s.script is not None and s.script.columns:
            names = list(s.script.columns)
        elif names_cols:
            names = names_cols
        elif inputs:
            names = list(self.streams[inputs[0]].cols)
        body = {
            k: v for k, v in s.model_dump(mode="json", exclude_defaults=True).items() if k != "name"
        }
        lines = [
            head
            or f"{SQL_MARKER} {s.name}: replace this placeholder with a transformation that does "
            "what the YAML below describes.",
            YAML_FORMAT,
        ]
        if s.description:
            lines.append(f"Description: {s.description}")
        if inputs:
            lines.append("Reads: " + ", ".join(inputs))
        lines += [f"{TODO_PREFIX}: {t}" for t in s.todo]
        text = yaml.safe_dump(body, sort_keys=False, allow_unicode=True, width=4096)
        c = self.add(C.script_placeholder(s.name, "\n".join(lines) + SQL_SEPARATOR + text))
        inp = c.input("Input 0", hasSideEffects="true") if inputs else None
        o = c.output("Output 0")
        result: dict[str, OutCol] = {}
        first = self.streams[inputs[0]] if inputs else None
        for n in names:
            kind = first.cols[n].kind if first is not None and n in first.cols else ANY
            result[n] = _new_col(o, n, kind)
        if inp is not None and first is not None:
            for col in first.cols.values():
                inp.use(col)
            self.flow.assign(c)
            self.connect(first, inp)
        self.flow.assign(c)
        st = Stream(Feed(self.flow, o), result)
        for table in s.outputs():
            self.register(table, st)
        label = "Script Component" if status != "placeholder" else "Script Component placeholder"
        self.item(f"step {s.name}", label, status, reason)
        return c

    # Destinations

    def _constants(
        self, stream: Stream, d: DataverseDestination, comp_name: str
    ) -> tuple[Stream, dict[str, str]]:
        """Derived columns for constant / expression mappings; attribute -> column name."""
        items: list[tuple[str, exp.Expression]] = []
        mapping: dict[str, str] = {}
        for attr, m in d.columns.items():
            if isinstance(m, str):
                mapping[attr] = m
                continue
            if m.column:
                mapping[attr] = m.column
                continue
            node: exp.Expression | None = None
            if m.value is not None:
                v = m.value
                node = (
                    exp.Boolean(this=v)
                    if isinstance(v, bool)
                    else exp.Literal.number(v)
                    if isinstance(v, int | float)
                    else exp.Literal.string(str(v))
                )
            elif m.expression:
                node = _parse(f"SELECT {m.expression}")
                node = node.expressions[0] if isinstance(node, exp.Select) else None
            if node is None:
                self.item(
                    f"destination {comp_name}: {attr}",
                    "(not exported)",
                    "placeholder",
                    "lookup / option-set mapping; map it in the destination editor",
                )
                self.flow.annotate(
                    f"{TODO_PREFIX} (mapping) {comp_name}: map {attr} "
                    f"({m.model_dump(exclude_none=True, by_alias=True)})"
                )
                continue
            col = attr
            while col.lower() in {k.lower() for k in stream.cols}:
                col = f"{col}_value"
            items.append((col, node))
            mapping[attr] = col
        if items:
            stream = self.derive(stream, items, f"{comp_name} values", True)
            self.item(
                f"destination {comp_name}: constants",
                "Derived Column",
                "approximate",
                "constant / expression mappings re-import as computed columns",
            )
        return stream, mapping

    def destination(self, d: Any) -> None:
        snap = self._snapshot()
        try:
            self._destination(d, d.when)
        except NotMappable as e:
            self._restore(snap)
            label = d.name or d.description or getattr(d, "entity", None) or d.path
            if d.when:
                try:
                    self._destination(d, None)
                    self.flow.annotate(
                        f"{TODO_PREFIX} (condition) {label}: add a Conditional Split for "
                        f"the destination's condition ({e})\nOriginal: {d.when}"
                    )
                    self.items[-1].status = "placeholder"
                    self.items[-1].note = f"when: not exported ({e})"
                    return
                except NotMappable:
                    self._restore(snap)
            self.flow.annotate(f"{TODO_PREFIX} (destination) {label}: not exported ({e})")
            self.item(f"destination {label}", "(not exported)", "placeholder", str(e))

    def _destination(self, d: Any, when: str | None) -> None:
        stream = self.stream(d.from_)
        base = (
            d.name
            or d.description
            or (
                f"{d.entity} {d.action}"
                if isinstance(d, DataverseDestination)
                else PurePosixPath(d.path).name
            )
        )
        comp_name = self.flow.unique(base)
        self.flow._names.discard(comp_name.lower())
        approx: list[str] = []
        if isinstance(d, DataverseDestination):
            stream, mapping = self._constants(stream, d, comp_name)
        else:
            mapping = dict(d.columns) or {n: n for n in stream.cols}
        if when:
            node = _parse(f"SELECT 1 WHERE {when}")
            if not isinstance(node, exp.Select):
                raise NotMappable("the condition does not parse")
            stream = self.filter(stream, node.args["where"].this, f"{comp_name} where", "rows")
        if not d.enabled:
            approx.append("disabled destination exported enabled")
        if isinstance(d, DataverseDestination):
            self._dataverse_destination(d, stream, mapping, comp_name, approx)
        else:
            self._file_destination(d, stream, mapping, comp_name, approx)

    def _dataverse_destination(
        self,
        d: DataverseDestination,
        stream: Stream,
        mapping: dict[str, str],
        name: str,
        approx: list[str],
    ) -> None:
        o = d.options
        crit, keys, ak = 0, "", None
        if d.match.primary_key:
            crit = 1
            if d.match.primary_key.lower() != f"{d.entity}id":
                approx.append(f"primary key {d.match.primary_key}")
        elif d.match.alternate_key:
            crit = 3
            k = d.match.alternate_key
            keys = ",".join([k] if isinstance(k, str) else k)
            ak = d.match.key_name
        elif d.match.fields:
            crit = 2
            f = d.match.fields
            keys = ",".join([f] if isinstance(f, str) else f)
        bypass = [
            n
            for flag, n in (("custom_sync", "CustomSync"), ("custom_async", "CustomAsync"))
            if flag in o.bypass
        ]
        p = {
            "ActionType": C.ACTION_CODES[d.action],
            "RecordMatchingCriteria": crit if d.action != "create" else 0,
            "RecordMatchingKeyFields": keys,
            "AlternateKey": ak,
            "BatchSize": o.batch_size,
            "ConcurrentWritingThreadsInTotal": o.concurrency
            if isinstance(o.concurrency, int)
            else 0,
            "IgnoreUnchangedFields": o.ignore_unchanged,
            "IgnoreNullValuedFields": o.ignore_nulls,
            "BypassBusinessLogicExecution": ",".join(bypass),
            "SuppressCallbackRegistrationExpanderJob": "power_automate" in o.bypass,
            "TentativelyDisableRelevantPlugins": o.disable_plugins,
            "TentativelyDisableRelevantWorkflows": o.disable_workflows,
            "TentativelyDisableEntityAuditing": o.disable_auditing,
            "EnableSystemDuplicateDetection": o.duplicate_detection,
            "RemoveInvalidCharacters": o.strip_invalid_chars,
        }
        for opt in ("max_records", "empty_as_null", "truncate_text"):
            if getattr(o, opt):
                approx.append(f"options.{opt} has no KingswaySoft property")
        if d.match.on_multiple:
            approx.append("match.on_multiple not exported")
        if d.action == "create" and (
            d.match.primary_key or d.match.alternate_key or d.match.fields
        ):
            approx.append("create ignores match")
        c = self.add(C.dataverse_destination(name, d.entity, self.crm, p))
        disposition = {
            "fail": "FailComponent",
            "redirect": "RedirectRow",
            "ignore": "IgnoreFailure",
        }[d.errors.mode]
        inp = c.input(
            "Input",
            errorOrTruncationOperation="Insert",
            errorRowDisposition=disposition,
            hasSideEffects="true",
        )
        for attr, col_name in mapping.items():
            up = stream.col(col_name)
            inp.use(up, external=attr)
            inp.externals.append(ExtCol(attr, up.dtype, _size(up)))
        for attr, m in d.columns.items():
            if isinstance(m, ColumnMap) and m.target:
                approx.append(f"{attr}: polymorphic target {m.target} not exported")
            if isinstance(m, ColumnMap) and m.changed_from:
                approx.append(f"{attr}: change flag {m.changed_from} not exported")
        out = c.output("Default Output", sync=inp)
        rid = out.col("SavedRecordId", "guid")
        rid.kind = GUID
        isnew = out.col("IsNew", "bool")
        isnew.kind = BOOL
        out.externals = []
        err = c.error_output(inp, "Error Output", message=True)
        self.flow.assign(c)
        self.connect(stream, inp)
        if d.name:
            cols = dict(stream.cols)
            ro = d.output.record_id if d.output else "_record_id"
            io = d.output.is_new if d.output else "_is_new"
            cols[ro], cols[io] = rid, isnew
            if d.output and (ro, io) != ("SavedRecordId", "IsNew"):
                approx.append("output columns re-import as SavedRecordId / IsNew")
            self.register(d.name, Stream(Feed(self.flow, out), cols))
            ecols = dict(stream.cols)
            for ec in err.out_cols:
                ecols[ec.name] = ec
            self.register(d.name + "_errors", Stream(Feed(self.flow, err), ecols))
        if d.errors.file:
            if d.errors.mode == "redirect":
                ff = self.add(
                    C.flat_file_destination(
                        f"{name} errors file",
                        windows_path(d.errors.file, self.file_root),
                        {
                            "codepage": 65001,
                            "header": True,
                            "delimiter": ",",
                            "append": False,
                            "skip_if_empty": False,
                        },
                    )
                )
                fi = ff.input(
                    "Primary Input",
                    errorOrTruncationOperation="Insert",
                    errorRowDisposition="FailComponent",
                    hasSideEffects="true",
                )
                errs = Stream(
                    Feed(self.flow, err), {**stream.cols, **{e.name: e for e in err.out_cols}}
                )
                if d.name:
                    errs = self.streams[(d.name + "_errors").lower()]
                for n, col in errs.cols.items():
                    fi.use(col, external=n)
                    fi.externals.append(ExtCol(n, "wstr", {"length": "4000"}))
                self.flow.assign(ff)
                self.connect(errs, fi)
            approx.append("errors.file re-imports as a csv destination")
        self.item(
            f"destination {name}",
            "Dataverse Destination (KingswaySoft)",
            "approximate" if approx else "exact",
            "; ".join(approx),
        )

    def _file_destination(
        self,
        d: FileDestination,
        stream: Stream,
        mapping: dict[str, str],
        name: str,
        approx: list[str],
    ) -> None:
        path = windows_path(d.path, self.file_root)
        o = {
            "codepage": C.CODEPAGE.get(d.encoding.lower(), 65001),
            "bom": d.encoding.lower() == "utf-8-sig",
            "header": d.header,
            "delimiter": d.delimiter,
            "append": d.mode == "append",
            "skip_if_empty": d.skip_if_empty,
        }
        if d.type == "csv":
            c = self.add(C.flat_file_destination(name, path, o))
            label = "Premium Flat File Destination (KingswaySoft)"
        else:
            c = self.add(C.excel_destination(name, path, d.sheet, o))
            label = "Excel Destination (KingswaySoft)"
            if not d.header:
                approx.append("header: false")
        inp = c.input(
            "Primary Input",
            errorOrTruncationOperation="Insert",
            errorRowDisposition="FailComponent",
            hasSideEffects="true",
        )
        for header, col_name in mapping.items():
            up = stream.col(col_name)
            inp.use(up, external=header)
            inp.externals.append(ExtCol(header, "wstr", {"length": "4000"}))
        c.error_output(inp, "Error Output")
        c.output("Default Output", sync=inp)
        self.flow.assign(c)
        self.connect(stream, inp)
        if not d.columns:
            approx.append("every column mapped explicitly")
        if d.name:
            approx.append("file destination name is not kept")
        self.item(
            f"destination {name}", label, "approximate" if approx else "exact", "; ".join(approx)
        )


def _size(col: OutCol) -> dict[str, str]:
    return {k: v for k, v in col.attrs.items() if k in ("length", "precision", "scale")}


def _by_lineage(stream: Stream, lineage: str) -> OutCol:
    for c in stream.cols.values():
        if c.lineage == lineage:
            return c
    raise NotMappable(f"column {lineage} is not available here")


def _col_name(node: exp.Expression) -> str:
    node = _strip(node)
    if not isinstance(node, exp.Column):
        raise NotMappable("aggregations must be over a column")
    return node.name


def _conjuncts(node: exp.Expression) -> list[exp.Expression]:
    node = _strip(node)
    if isinstance(node, exp.And):
        return _conjuncts(node.this) + _conjuncts(node.expression)
    return [node]


def _simple_fetch(fetchxml: str) -> str | None:
    """The entity name when the FetchXML only lists attributes of one entity."""
    try:
        root = ET.fromstring(fetchxml)
    except ET.ParseError:
        return None
    ent = root.find("entity")
    if root.tag != "fetch" or ent is None or len(root) != 1:
        return None
    if any(ch.tag != "attribute" for ch in ent):
        return None
    if any(k not in ("name",) for ch in ent for k in ch.attrib):
        return None
    return ent.get("name")


from d365tool.exporters.ssis.quality import BUILDERS as QUALITY_BUILDERS  # noqa: E402

__all__ = ["SQL_MARKER", "SQL_SEPARATOR", "TODO_PREFIX", "FlowBuilder", "Item", "windows_path"]


def _ordered_reads(s: Step) -> list[str]:
    from d365tool.jobs.transforms import table_ref, transform_inputs

    if s.transform is not None:
        return transform_inputs(s.transform)
    if s.script is not None:
        return [table_ref(t) for t in s.script.inputs]
    return sorted(s.reads())


def _select_names(sql: str) -> list[str] | None:
    tree = _parse(sql)
    while isinstance(tree, exp.Union):
        tree = tree.this
    if not isinstance(tree, exp.Select):
        return None
    names = [n for n in tree.named_selects if n and n != "*"]
    return names or None


def _referenced_columns(s: Step, table: str) -> list[str]:
    """Column names a transform or script step uses from `table` (to declare source columns)."""
    import re as _re

    out: list[str] = []
    t = s.transform
    if t is None:
        return out
    data = t.model_dump()
    texts: list[str] = []
    for k in ("columns", "outputs"):
        v = data.get(k)
        if t.type == "derived_column" and isinstance(v, dict):
            texts += list(v.values())
        if t.type == "conditional_split" and isinstance(v, list):
            texts += [o["condition"] for o in v]
    for text in texts:
        try:
            sql, _ = compile_expression(text, None, None)
        except Untranslatable:
            continue
        out += [m.replace('""', '"') for m in _re.findall(r'"((?:[^"]|"")+)"', sql)]
    for k in ("keys",):
        v = data.get(k)
        if isinstance(v, dict):
            out += (
                list(v) if t.type != "merge_join" or t.left.lower() == table else list(v.values())
            )
    for k in ("by", "group_by", "left_columns", "right_columns"):
        for x in data.get(k) or []:
            out.append(
                str(x).rsplit(" ", 1)[0]
                if k == "by" and str(x).lower().endswith((" asc", " desc"))
                else str(x)
            )
    for a in data.get("aggregations") or []:
        if a.get("column"):
            out.append(a["column"])
    for cv in data.get("conversions") or []:
        out.append(cv["column"])
    for k in ("pivot_column", "value_column"):
        if data.get(k):
            out.append(data[k])
    return list(dict.fromkeys(out))


def strip_as_number(node: exp.Expression) -> exp.Expression:
    """`as_number(x)` (the job language's numeric comparison of untyped columns) as `x`."""

    def fix(n: exp.Expression) -> exp.Expression:
        if isinstance(n, exp.Anonymous) and str(n.this).lower() == "as_number" and n.expressions:
            return n.expressions[0]
        return n

    return node.transform(fix)
