"""Native SSIS components for the data-quality steps: Fuzzy Lookup (fuzzy_lookup), Fuzzy
Grouping (fuzzy_group) and Slowly Changing Dimension (scd).

SSIS reads the reference / dimension table through an OLE DB connection, so each package
gets a placeholder `Reference database` connection to point at a SQL Server copy of it. The
component's description carries the step's YAML, so `d365 import ssis` gives the same step
back; SSIS shows it as the component's description.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import yaml

from d365tool.exporters.ssis.dtsx import Component, ConnectionManager, OutCol, prop
from d365tool.exporters.ssis.expressions import NotMappable
from d365tool.importers.ssis.expressions import ANY, NUM
from d365tool.importers.ssis.kinds import SCD_COLUMN_CODES
from d365tool.jobs.models import Step
from d365tool.jobs.transforms import OUTPUT_SEP, table_ref

if TYPE_CHECKING:
    from d365tool.exporters.ssis.flow import FlowBuilder, Stream

REFERENCE_DB = "Reference database"
OLEDB_STRING = (
    "Data Source=;Initial Catalog=;Provider=MSOLEDBSQL19.1;Integrated Security=SSPI;"
    "Auto Translate=False;"
)
MS = (
    "Microsoft Corporation; Microsoft SQL Server; (C) Microsoft Corporation; All Rights "
    "Reserved; http://www.microsoft.com/sql/support"
)
# Fuzzy Lookup output ColumnType.
FL_SIMILARITY, FL_CONFIDENCE, FL_COLUMN_SIMILARITY = 1, 2, 3
# Fuzzy Grouping output ColumnType.
KEY_IN, KEY_OUT, SIMILARITY, COLUMN_SIMILARITY, PASS_THROUGH, CANONICAL = 1, 2, 3, 4, 5, 6
SCD_OUTPUTS = {
    "new": "New Output",
    "type1": "Changing Attribute Updates Output",
    "type2": "Historical Attribute Inserts Output",
    "inferred": "Inferred Member Updates Output",
    "fixed": "Fixed Attribute Output",
    "unchanged": "Unchanged Output",
}


def marker(s: Step) -> str:
    """The description that carries the step (read back by the importer's sql_marker)."""
    from d365tool.exporters.ssis.flow import SQL_MARKER, SQL_SEPARATOR, TODO_PREFIX, YAML_FORMAT

    body = {
        k: v for k, v in s.model_dump(mode="json", exclude_defaults=True).items() if k != "name"
    }
    lines = [
        f"{SQL_MARKER} {s.name}: made from the step below; `d365 import ssis` reads it back.",
        YAML_FORMAT,
    ]
    if s.description:
        lines.append(f"Description: {s.description}")
    lines += [f"{TODO_PREFIX}: {t}" for t in s.todo]
    text = yaml.safe_dump(body, sort_keys=False, allow_unicode=True, width=4096)
    return "\n".join(lines) + SQL_SEPARATOR + text


def _component(fb: FlowBuilder, s: Step, class_id: str, label: str, version: int) -> Component:
    return Component(
        s.name,
        class_id,
        description=marker(s),
        contact=f"{label};{MS};{version}",
    )


def _connection(fb: FlowBuilder, c: Component, conn_name: str = "OleDbConnection") -> None:
    cm = next((x for x in fb.pkg.connections if x.name == REFERENCE_DB), None)
    if cm is None:
        cm = ConnectionManager(
            REFERENCE_DB, "OLEDB", fb.pkg.ids.guid(f"cm:{fb.pkg.name}:{REFERENCE_DB}"), OLEDB_STRING
        )
        fb.pkg.connections.append(cm)
    c.connections.append((conn_name, cm.ref_id, cm.component_id))


def _readers(fb: FlowBuilder, tables: set[str]) -> list[str]:
    """Steps and destinations that read any of `tables` (lower-case)."""
    out = [f"step {x.name}" for x in fb.job.steps if x.reads() & tables]
    out += [
        f"destination {d.name or d.from_}"
        for d in fb.job.destinations
        if table_ref(d.from_).lower() in tables
    ]
    return out


def _sql_table(name: str) -> str:
    return f"[dbo].[{name}]"


def _col(port: Any, name: str, kind: str) -> OutCol:
    from d365tool.exporters.ssis.flow import _new_col

    return _new_col(port, name, kind)


def fuzzy_lookup(fb: FlowBuilder, s: Step) -> None:
    from d365tool.exporters.ssis.flow import Feed, Stream

    t: Any = s.transform
    src = fb.stream(table_ref(t.input))
    if t.top > 1:
        raise NotMappable("top > 1 (SSIS keeps the matches without a rank column)")
    rcols = fb._cols(table_ref(t.reference))
    if not t.columns and rcols is None:
        raise NotMappable(f"the columns of '{t.reference}' are not known")
    copy = dict(t.columns) if t.columns else {t.prefix + c: c for c in rcols or []}
    if any(src.cols.get(n) for n in copy):
        raise NotMappable("a copied reference column has an input column's name")
    for a in [*t.match, *t.block]:
        src.col(a)
    c = fb.add(_component(fb, s, "Microsoft.FuzzyLookup", "Fuzzy Lookup", 5))
    c.props = [
        prop("ReferenceTableName", _sql_table(table_ref(t.reference))),
        prop("MinSimilarity", repr(float(t.threshold)), "System.Double"),
        prop("MaxOutputMatchesPerInput", 1),
        prop("CopyReferenceTable", True),
        prop("Exhaustive", False),
        prop("WarmCaches", True),
    ]
    _connection(fb, c)
    inp = c.input("Fuzzy Lookup Input")
    used = {a.lower(): (b, 2) for a, b in t.match.items()}
    used |= {a.lower(): (b, 1) for a, b in t.block.items()}
    for n, col in src.cols.items():
        ref = used.get(n.lower())
        props = []
        if ref is not None:
            props = [
                prop("JoinToReferenceColumn", ref[0]),
                prop("JoinType", ref[1]),
                prop("MinSimilarity", "0", "System.Double"),
                prop("FuzzyComparisonFlags", 0),
            ]
        inp.use(col, props=props)
    o = c.output("Fuzzy Lookup Output")
    result: dict[str, OutCol] = {}
    for n, col in src.cols.items():
        oc = _col(o, n, col.kind)
        oc.props = [
            prop("SourceInputColumnLineageID", "#{" + col.lineage + "}", containsID="true"),
            prop("ColumnType", 0, typeConverter="ColumnType"),
        ]
        result[n] = oc
    for n, r in copy.items():
        oc = _col(o, n, ANY)
        oc.props = [
            prop("CopyFromReferenceColumn", r),
            prop("ColumnType", 0, typeConverter="ColumnType"),
        ]
        result[n] = oc

    def added(name: str, ctype: int, source: Any = None) -> None:
        oc = _col(o, name, NUM)
        oc.props = []
        if source is not None:
            oc.props.append(
                prop("SourceInputColumnLineageID", "#{" + source.lineage + "}", containsID="true")
            )
        oc.props.append(prop("ColumnType", ctype, typeConverter="ColumnType"))
        result[name] = oc

    added(t.score_column, FL_SIMILARITY)
    if t.confidence_column:
        added(t.confidence_column, FL_CONFIDENCE)
    if t.similarity_prefix:
        for a in t.match:
            added(f"{t.similarity_prefix}{a}", FL_COLUMN_SIMILARITY, src.col(a))
    fb.flow.assign(c)
    fb.connect(src, inp)
    st = Stream(Feed(fb.flow, o), result)
    fb.register(s.name, st)
    fb.register(s.name + OUTPUT_SEP + "matched", st)
    note = f"point '{REFERENCE_DB}' at a SQL Server copy of {t.reference}"
    if _readers(fb, {(s.name + OUTPUT_SEP + "unmatched").lower()}):
        note += "; unmatched rows: filter on an empty score"
    fb.item(f"step {s.name}", "Fuzzy Lookup", "approximate", note)


def fuzzy_group(fb: FlowBuilder, s: Step) -> None:
    from d365tool.exporters.ssis.flow import Feed, Stream

    t: Any = s.transform
    src = fb.stream(table_ref(t.input))
    if t.order_by:
        raise NotMappable("order_by (SSIS picks the canonical row itself)")
    if t.weights:
        raise NotMappable("column weights")
    readers = _readers(fb, {s.name.lower()})
    c = fb.add(_component(fb, s, "Microsoft.FuzzyGrouping", "Fuzzy Grouping", 3))
    c.props = [
        prop("MinSimilarity", repr(float(t.threshold)), "System.Double"),
        prop("Exhaustive", False),
        prop("Delimiters", " \t\r\n,.;:-\"'&/\\@!?()<>[]{}|#*^%"),
    ]
    _connection(fb, c)
    inp = c.input("Fuzzy Grouping Input")
    fuzzy = {x.lower() for x in t.columns}
    exact = {x.lower() for x in t.block}
    for x in [*t.columns, *t.block]:
        src.col(x)
    for n, col in src.cols.items():
        cleaned = n.lower() in fuzzy or n.lower() in exact
        inp.use(
            col,
            props=[
                prop("ToBeCleaned", cleaned),
                prop("ExactFuzzy", 1 if n.lower() in exact else 2),
                prop("LeadingTrailingNumeralsSignificant", 0),
                prop("MinSimilarity", "0", "System.Double"),
                prop("FuzzyComparisonFlags", 0),
            ],
        )
    o = c.output("Fuzzy Grouping Output")
    result: dict[str, OutCol] = {}

    def add(name: str, kind: str, ctype: int, lineage: str | None = None) -> None:
        oc = _col(o, name, kind)
        oc.props = [prop("ColumnType", ctype, typeConverter="ColumnType")]
        if lineage:
            oc.props.append(prop("InputId", "#{" + lineage + "}", containsID="true"))
        result[name] = oc

    for n, col in src.cols.items():
        add(n, col.kind, PASS_THROUGH, col.lineage)
    add(t.row_column or "_key_in", NUM, KEY_IN)
    add(t.group_column, NUM, KEY_OUT)
    add(t.score_column, NUM, SIMILARITY)
    for x in t.columns:
        col = src.col(x)
        if t.clean_suffix:
            add(f"{x}{t.clean_suffix}", col.kind, CANONICAL, col.lineage)
        if t.similarity_prefix:
            add(f"{t.similarity_prefix}{x}", NUM, COLUMN_SIMILARITY, col.lineage)
    fb.flow.assign(c)
    fb.connect(src, inp)
    fb.register(s.name, Stream(Feed(fb.flow, o), result))
    note = f"point '{REFERENCE_DB}' at a SQL Server database for the grouping's work tables"
    if readers:
        note += (
            f"; {t.size_column} and {t.canonical_column} are not SSIS columns "
            f"({t.canonical_column}: {t.row_column or '_key_in'} = {t.group_column})"
        )
    fb.item(f"step {s.name}", "Fuzzy Grouping", "approximate", note)


def scd(fb: FlowBuilder, s: Step) -> None:
    from d365tool.exporters.ssis.flow import Feed

    t: Any = s.transform
    src = fb.stream(table_ref(t.input))
    blocked = _readers(fb, {s.name.lower(), (s.name + OUTPUT_SEP + "expire").lower()})
    if blocked:
        raise NotMappable(
            "its own table or the expire output is read ("
            + ", ".join(blocked)
            + "); SSIS has no such output"
        )
    if t.current_column and t.end_column:
        raise NotMappable("both a current flag and an end date (SSIS uses one)")
    cols = {k.lower(): "key" for k in t.keys} | {k.lower(): v for k, v in t.columns.items()}
    for x in [*t.keys, *t.columns]:
        src.col(x)
    c = fb.add(_component(fb, s, "Microsoft.SCD", "Slowly Changing Dimension", 3))
    if t.current_column:
        v = t.current_value
        lit = str(int(v)) if isinstance(v, bool | int) else "'" + str(v).replace("'", "''") + "'"
        where = f"[{t.current_column}] = {lit}"
    elif t.end_column:
        where = f"[{t.end_column}] IS NULL"
    else:
        where = ""
    c.props = [
        prop("SqlCommand", f"SELECT * FROM {_sql_table(table_ref(t.dimension))}"),
        prop("CurrentRowWhere", where),
        prop("UpdateChangingAttributeHistory", t.update_all_history),
        prop("FailOnFixedAttributeChange", t.fixed_change == "fail"),
        prop("FailOnLookupFailure", False),
        prop("IncomingRowChangeType", 0),
        prop("EnableInferredMember", t.inferred_member),
        prop("InferredMemberIndicator", t.inferred_column or ""),
    ]
    _connection(fb, c, "LookupConnection")
    inp = c.input("Slowly Changing Dimension Input")
    for n, col in src.cols.items():
        role = cols.get(n.lower(), "other")
        code = int(SCD_COLUMN_CODES[role])
        inp.use(col, props=[prop("ColumnType", code, typeConverter="ColumnType")])
    for out, label in SCD_OUTPUTS.items():
        o = c.output(label, sync=inp, **({"exclusionGroup": "2"} if out == "type2" else {}))
        fb.register(s.name + OUTPUT_SEP + out, _sync(Feed(fb.flow, o), src))
    fb.flow.assign(c)
    fb.connect(src, inp)
    extra = [x for x in (t.current_column, t.start_column, t.end_column) if x]
    note = f"point '{REFERENCE_DB}' at the dimension table"
    if extra:
        note += (
            f"; the new and historical outputs carry the input columns only: add "
            f"{', '.join(extra)} after them (Derived Column) and expire the old versions "
            "(OLE DB Command), as the SSIS wizard does"
        )
    fb.item(f"step {s.name}", "Slowly Changing Dimension", "approximate", note)


def _sync(feed: Any, src: Stream) -> Stream:
    from d365tool.exporters.ssis.flow import Stream

    return Stream(feed, dict(src.cols), list(src.sort))


BUILDERS = {"fuzzy_lookup": fuzzy_lookup, "fuzzy_group": fuzzy_group, "scd": scd}
