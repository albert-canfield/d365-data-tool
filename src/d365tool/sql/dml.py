"""INSERT / UPDATE / DELETE → a read query plus a write-engine action (pure: no I/O).

The read query is an ordinary SELECT run through the query engine; its rows become the input
of a write plan:

- INSERT ... VALUES / INSERT ... SELECT: rows of the target columns, action create;
- UPDATE ... SET ... WHERE: the primary id plus the new values, action update;
- DELETE ... WHERE: the primary id of every matching record, action delete.

Lookups take a GUID; a lookup with several possible targets (customer, owner, regarding)
takes `'<entity>:<guid>'`, e.g. `SET parentcustomerid = 'account:<guid>'` or
`ownerid = 'team:<guid>'`. Literal values are checked against the lookup's targets here;
values computed by the read query are split per row by `split_typed_refs`.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from d365tool.metadata.models import EntityMeta, MetadataProvider
from d365tool.sql.binder import resolve_table
from d365tool.sql.errors import BindError, DmlGuardError, SqlParseError, UnsupportedSqlError

DML_TYPES = (exp.Insert, exp.Update, exp.Delete)


@dataclass
class DmlStatement:
    action: str  # create | update | delete
    entity: str  # logical name
    primary_id: str
    columns: list[str]  # names of the read query's output, in order (input of the write)
    read_sql: str  # T-SQL SELECT producing the rows to write
    warnings: list[str]
    # Lookup columns written with '<entity>:<guid>' values -> the targets they allow.
    typed_refs: dict[str, list[str]] = field(default_factory=dict)


TARGET_SUFFIX = "__target"


class TypedRefError(ValueError):
    pass


def parse_typed_ref(column: str, targets: list[str], value: Any) -> tuple[str | None, str]:
    """('<entity>' or None, guid) for a lookup value; raises TypedRefError."""
    text = str(value).strip()
    kind, sep, rest = text.partition(":")
    target = kind.strip().lower() if sep else None
    guid = rest.strip() if sep else text
    try:
        guid = str(uuid.UUID(guid.strip("{}")))
    except ValueError:
        raise TypedRefError(f"{column}: {value!r} is not a GUID or '<entity>:<guid>'") from None
    if target is not None and targets and target not in targets:
        raise TypedRefError(f"{column} can't point to '{target}'; targets: {', '.join(targets)}")
    if target is None and len(targets) > 1:
        raise TypedRefError(
            f"{column} can point to {', '.join(targets)}; write the value as "
            f"'<entity>:<guid>', e.g. '{targets[0]}:{guid}'"
        )
    return target, guid


def split_typed_refs(
    stmt: DmlStatement, rows: list[dict[str, Any]]
) -> tuple[list[str], dict[str, dict[str, str]]]:
    """Split '<entity>:<guid>' values in place: the column keeps the GUID and
    `<column>__target` gets the entity. Returns the write columns and the write-engine
    field settings (`target_from`). A bad value keeps its text and gets an empty target,
    so the write plan reports that row."""
    columns = list(stmt.columns)
    fields: dict[str, dict[str, str]] = {}
    for col, targets in stmt.typed_refs.items():
        tcol = col + TARGET_SUFFIX
        columns.append(tcol)
        fields[col] = {"column": col, "target_from": tcol}
        for r in rows:
            v = r.get(col)
            if v is None or str(v).strip() == "":
                r[tcol] = None
                continue
            try:
                target, guid = parse_typed_ref(col, targets, v)
            except TypedRefError:
                r[tcol] = ""
                continue
            r[col] = guid
            r[tcol] = target or (targets[0] if len(targets) == 1 else "")
    return columns, fields


def parse_statement(sql: str) -> exp.Expression:
    try:
        statements = [s for s in sqlglot.parse(sql, read="tsql") if s is not None]
    except ParseError as e:
        raise SqlParseError(f"Could not parse SQL: {e}") from None
    if len(statements) != 1:
        raise UnsupportedSqlError("Exactly one SQL statement is supported per query")
    return statements[0]


def is_dml(sql: str) -> bool:
    try:
        return isinstance(parse_statement(sql), DML_TYPES)
    except (SqlParseError, UnsupportedSqlError):
        return False


# sqlglot reads `DELETE TOP (n) FROM t` as a delete from a table named TOP.
_DML_TOP = re.compile(r"^(\s*(?:UPDATE|DELETE))\s+TOP\s*\(\s*(\d+)\s*\)", re.I)


def parse_dml(sql: str, metadata: MetadataProvider) -> DmlStatement:
    top = _DML_TOP.match(sql)
    if top:
        sql = top.group(1) + sql[top.end() :]
    stmt = parse_statement(sql)
    warnings: list[str] = []
    if isinstance(stmt, exp.Insert):
        return _insert(stmt, metadata, warnings)
    if isinstance(stmt, exp.Update):
        out = _update(stmt, metadata, warnings)
    elif isinstance(stmt, exp.Delete):
        out = _delete(stmt, metadata, warnings)
    else:
        raise UnsupportedSqlError(f"Not an INSERT, UPDATE or DELETE statement: {stmt.key.upper()}")
    if top:
        out.read_sql = f"SELECT TOP {int(top.group(2))} " + out.read_sql.removeprefix("SELECT ")
    return out


def _check_column(meta: EntityMeta, name: str, *, for_update: bool) -> str:
    attr = meta.attribute(name)
    if attr is None:
        raise BindError(f"Unknown column '{name}' on {meta.logical_name}")
    if for_update and attr.logical_name == meta.primary_id_attribute.lower():
        raise BindError(f"The primary id '{attr.logical_name}' cannot be changed by UPDATE")
    return attr.logical_name


def _typed_refs(
    meta: EntityMeta, columns: list[str], values: list[list[exp.Expression]]
) -> dict[str, list[str]]:
    """Polymorphic lookup columns (and lookups given '<entity>:<guid>' literals), with
    literal values checked against the lookup's targets."""
    out: dict[str, list[str]] = {}
    for i, col in enumerate(columns):
        attr = meta.attributes[col]
        if not attr.is_lookup:
            continue
        typed = len(attr.targets) > 1
        for row in values:
            v = row[i] if i < len(row) else None
            if isinstance(v, exp.Literal) and v.is_string:
                try:
                    target, _ = parse_typed_ref(col, attr.targets, v.this)
                except TypedRefError as e:
                    raise BindError(str(e)) from None
                typed = typed or target is not None
        if typed:
            out[col] = list(attr.targets)
    return out


def _insert(stmt: exp.Insert, metadata: MetadataProvider, warnings: list[str]) -> DmlStatement:
    target = stmt.this
    if not isinstance(target, exp.Schema) or not target.expressions:
        raise UnsupportedSqlError("INSERT needs a column list: INSERT INTO entity (col, ...) ...")
    table = target.this
    if not isinstance(table, exp.Table):
        raise UnsupportedSqlError("INSERT target must be a table")
    meta = resolve_table(metadata, table, warnings)
    columns = [_check_column(meta, c.name, for_update=False) for c in target.expressions]
    source = stmt.expression
    literal_rows: list[list[exp.Expression]] = []
    if isinstance(source, exp.Values):
        selects = []
        for row in source.expressions:
            values = row.expressions if isinstance(row, exp.Tuple) else [row]
            if len(values) != len(columns):
                raise BindError(
                    f"INSERT has {len(columns)} columns but a VALUES row has {len(values)} values"
                )
            literal_rows.append(list(values))
            selects.append(
                exp.select(*[exp.alias_(v.copy(), c) for v, c in zip(values, columns, strict=True)])
            )
        query: exp.Query = selects[0]
        for s in selects[1:]:
            query = exp.union(query, s, distinct=False)
        read_sql = query.sql("tsql")
    elif isinstance(source, exp.Query):
        width = len(_projections(source))
        if width and width != len(columns):
            raise BindError(f"INSERT has {len(columns)} columns but the SELECT returns {width}")
        read_sql = source.sql("tsql")
    else:
        raise UnsupportedSqlError("INSERT supports VALUES (...) or SELECT ...")
    return DmlStatement(
        "create",
        meta.logical_name,
        meta.primary_id_attribute,
        columns,
        read_sql,
        warnings,
        _typed_refs(meta, columns, literal_rows),
    )


def _projections(query: exp.Query) -> list[exp.Expression]:
    while isinstance(query, exp.SetOperation):
        query = query.this
    if not isinstance(query, exp.Select):
        return []
    if any(isinstance(p, exp.Star) for p in query.expressions):
        return []
    return list(query.expressions)


def _source(
    target: exp.Table, from_: exp.Expression | None, metadata: MetadataProvider, warnings: list[str]
) -> tuple[EntityMeta, str, str]:
    """(target entity, its SQL name, FROM clause text) for UPDATE / DELETE."""
    if from_ is None:
        meta = resolve_table(metadata, target, warnings)
        name = target.alias_or_name
        return meta, name, target.sql("tsql")
    if isinstance(from_, exp.From):
        from_ = from_.this
    wanted = target.name.lower()
    tables = [from_] + [j.this for j in from_.args.get("joins") or []]
    match = next(
        (t for t in tables if isinstance(t, exp.Table) and t.alias_or_name.lower() == wanted),
        None,
    )
    if match is None:
        raise BindError(f"'{target.name}' is not a table or alias in the FROM clause")
    meta = resolve_table(metadata, match, warnings)
    return meta, match.alias_or_name, from_.sql("tsql")


def _require_where(stmt: exp.Expression, verb: str) -> exp.Expression:
    where = stmt.args.get("where")
    if where is None:
        raise DmlGuardError(
            f"{verb} without WHERE is blocked; add a WHERE clause that selects the records"
        )
    return where.this


def _update(stmt: exp.Update, metadata: MetadataProvider, warnings: list[str]) -> DmlStatement:
    target = stmt.this
    if not isinstance(target, exp.Table):
        raise UnsupportedSqlError("UPDATE target must be a table")
    condition = _require_where(stmt, "UPDATE")
    meta, name, from_sql = _source(target, stmt.args.get("from_"), metadata, warnings)
    items = [f"{name}.{meta.primary_id_attribute} AS {meta.primary_id_attribute}"]
    columns = [meta.primary_id_attribute]
    assigned: list[exp.Expression] = [exp.Null()]
    for assignment in stmt.expressions:
        if not isinstance(assignment, exp.EQ) or not isinstance(assignment.this, exp.Column):
            raise UnsupportedSqlError(f"Unsupported SET item: {assignment.sql('tsql')}")
        column = _check_column(meta, assignment.this.name, for_update=True)
        if column in columns:
            raise BindError(f"Column '{column}' is set twice")
        columns.append(column)
        assigned.append(assignment.expression)
        items.append(f"{assignment.expression.sql('tsql')} AS {column}")
    read_sql = f"SELECT {', '.join(items)} FROM {from_sql} WHERE {condition.sql('tsql')}"
    refs = _typed_refs(meta, columns[1:], [assigned[1:]])
    return DmlStatement(
        "update",
        meta.logical_name,
        meta.primary_id_attribute,
        columns,
        read_sql,
        warnings,
        refs,
    )


def _delete(stmt: exp.Delete, metadata: MetadataProvider, warnings: list[str]) -> DmlStatement:
    condition = _require_where(stmt, "DELETE")
    tables = stmt.args.get("tables") or []
    source = stmt.this
    if len(tables) > 1:
        raise UnsupportedSqlError("DELETE removes rows from one table at a time")
    if tables and isinstance(source, exp.Table):
        meta, name, from_sql = _source(tables[0], source, metadata, warnings)
    else:
        source = tables[0] if tables else source
        if not isinstance(source, exp.Table):
            raise UnsupportedSqlError("DELETE target must be a table")
        joined = bool(source.args.get("joins"))
        meta, name, from_sql = _source(source, source if joined else None, metadata, warnings)
    pk = meta.primary_id_attribute
    read_sql = f"SELECT {name}.{pk} AS {pk} FROM {from_sql} WHERE {condition.sql('tsql')}"
    return DmlStatement("delete", meta.logical_name, pk, [pk], read_sql, warnings)
