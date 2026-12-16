"""T-SQL SELECT → OData query options for Finance & Operations and Business Central.

What maps to OData runs on the server: SELECT columns, WHERE with = <> < <= > >= AND OR NOT,
IS [NOT] NULL, LIKE 'x%' / '%x%', IN (an `or` chain), ORDER BY and TOP. Anything else
(joins, GROUP BY, functions, DISTINCT, ...) is evaluated locally in SQLite over scans of
each table, with the WHERE conditions that map pushed to the server when the query reads
one table.

F&O and Business Central differ in two places: F&O supports neither `startswith` nor
`contains` (it matches `*` wildcards inside `eq`) and writes enum values as
`Namespace.Type'Member'`; Business Central takes `startswith` / `contains` and plain strings.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import sqlglot
from sqlglot import exp

from d365tool.config import ProfileKind
from d365tool.metadata.odata import ODataEntity, ODataProperty
from d365tool.sql.errors import SqlParseError, UnsupportedSqlError

_OPS = {exp.EQ: "eq", exp.NEQ: "ne", exp.GT: "gt", exp.GTE: "ge", exp.LT: "lt", exp.LTE: "le"}
_FLIP = {"eq": "eq", "ne": "ne", "gt": "lt", "ge": "le", "lt": "gt", "le": "ge"}
_NUMERIC = {"Edm.Int16", "Edm.Int32", "Edm.Int64", "Edm.Byte", "Edm.Decimal", "Edm.Double"}
_NUMERIC |= {"Edm.Single"}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


_XML_ESCAPE = re.compile(r"_x([0-9A-Fa-f]{4})_")


def member_name(members: dict[str, int], value: Any) -> str | None:
    """The enum member `value` names: exact, ignoring case, or with the `_x0020_`-style
    escapes metadata uses for spaces and punctuation decoded ("In Review" for
    `In_x0020_Review`)."""
    text = str(value).lower()
    for k in members:
        if k.lower() == text:
            return k
    for k in members:
        if _XML_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), k).lower() == text:
            return k
    return None


class NotPushable(Exception):
    """A condition OData can't express; it runs locally instead."""


@dataclass
class ODataScan:
    """One OData read: an entity set with query options."""

    table: str  # name the SQL uses
    entity: ODataEntity
    select: list[str] = field(default_factory=list)  # empty: every property
    filter: str | None = None
    orderby: list[str] = field(default_factory=list)
    top: int | None = None

    def params(self) -> dict[str, str]:
        p: dict[str, str] = {}
        if self.select:
            p["$select"] = ",".join(self.select)
        if self.filter:
            p["$filter"] = self.filter
        if self.orderby:
            p["$orderby"] = ",".join(self.orderby)
        if self.top is not None:
            p["$top"] = str(self.top)
        return p

    def columns(self) -> list[str]:
        return self.select or [p.name for p in self.entity.properties]


@dataclass
class ODataPlan:
    scans: list[ODataScan]
    # (output name, property) per output column when the server answers the whole query.
    output: list[tuple[str, str]] = field(default_factory=list)
    # SQLite SQL over the scan tables when part of the query runs locally.
    local_sql: str | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def is_local(self) -> bool:
        return self.local_sql is not None


def parse_select(sql: str) -> exp.Expression:
    try:
        tree = sqlglot.parse_one(sql, read="tsql")
    except sqlglot.errors.ParseError as e:
        raise SqlParseError(f"SQL parse error: {e}") from e
    if not isinstance(tree, exp.Query):
        raise UnsupportedSqlError(
            f"Only SELECT runs against F&O / Business Central, not {tree.key.upper()}; "
            "write data with a job destination (type: fo / bc)"
        )
    return tree


def query_tables(tree: exp.Expression) -> list[str]:
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    seen: dict[str, str] = {}
    for t in tree.find_all(exp.Table):
        if t.name and t.name.lower() not in ctes:
            seen.setdefault(t.name.lower(), t.name)
    return list(seen.values())


def _literal(node: exp.Expression) -> Any:
    if isinstance(node, exp.Null):
        return None
    if isinstance(node, exp.Boolean):
        return node.this
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
        v = _literal(node.this)
        if isinstance(v, int | float):
            return -v
        raise NotPushable
    if isinstance(node, exp.Literal):
        if node.is_string:
            return node.this
        text = node.this
        try:
            return int(text)
        except ValueError:
            return float(text)
    raise NotPushable


def format_value(prop: ODataProperty, value: Any, kind: ProfileKind) -> str:
    """An OData literal for `value` compared with `prop`."""
    if value is None:
        return "null"
    t = prop.type
    if prop.is_enum:
        name = value
        if isinstance(value, int | float) and not isinstance(value, bool):
            name = next((k for k, v in prop.members.items() if v == int(value)), None)
            if name is None:
                raise UnsupportedSqlError(f"{prop.name}: {value} is not a value of {t}")
        else:
            match = member_name(prop.members, value)
            if match is None and str(value).strip().lstrip("-").isdigit():
                match = next((k for k, v in prop.members.items() if v == int(value)), None)
            if prop.members and match is None:
                raise UnsupportedSqlError(
                    f"{prop.name}: '{value}' is not one of {', '.join(prop.members)}"
                )
            name = match or str(value)
        if kind == ProfileKind.FO:
            return f"{t}'{name}'"
        return "'" + str(name).replace("'", "''") + "'"
    if t == "Edm.Boolean":
        if isinstance(value, str):
            if value.lower() in ("true", "1", "yes"):
                return "true"
            if value.lower() in ("false", "0", "no"):
                return "false"
            raise UnsupportedSqlError(f"{prop.name}: '{value}' is not a boolean")
        return "true" if value else "false"
    if t in _NUMERIC:
        if isinstance(value, str):
            try:
                float(value)
            except ValueError:
                raise UnsupportedSqlError(f"{prop.name}: '{value}' is not a number") from None
        return str(value)
    if t == "Edm.Guid":
        return str(value).strip("{}")
    if t == "Edm.DateTimeOffset":
        if isinstance(value, datetime):
            value = value.isoformat()
        text = str(value)
        if not _DATE_RE.match(text):
            raise UnsupportedSqlError(f"{prop.name}: '{text}' is not a date/time")
        if len(text) == 10:
            text += "T00:00:00Z"
        text = text.replace(" ", "T")
        if not re.search(r"(Z|[+-]\d{2}:\d{2})$", text):
            text += "Z"
        return text
    if t == "Edm.Date":
        if isinstance(value, date):
            value = value.isoformat()
        text = str(value)[:10]
        if not _DATE_RE.match(text):
            raise UnsupportedSqlError(f"{prop.name}: '{value}' is not a date")
        return text
    return "'" + str(value).replace("'", "''") + "'"


class _Filter:
    def __init__(self, entity: ODataEntity, kind: ProfileKind, alias: str | None):
        self.entity = entity
        self.kind = kind
        self.names = {entity.name.lower()} | ({alias.lower()} if alias else set())

    def prop(self, node: exp.Expression) -> ODataProperty:
        if not isinstance(node, exp.Column):
            raise NotPushable
        if node.table and node.table.lower() not in self.names:
            raise NotPushable
        p = self.entity.prop(node.name)
        if p is None:
            raise UnsupportedSqlError(f"{self.entity.name} has no field '{node.name}'")
        return p

    def __call__(self, node: exp.Expression) -> str:
        if isinstance(node, exp.Paren):
            return self(node.this)
        if isinstance(node, exp.And):
            return f"{self._wrap(node.left)} and {self._wrap(node.right)}"
        if isinstance(node, exp.Or):
            # Business Central can't `or` conditions on different fields (no AL filter
            # equivalent), so those run locally.
            # https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/use-filter-expressions-in-odata-uris
            if self.kind == ProfileKind.BC and len(self._fields(node)) > 1:
                raise NotPushable
            return f"{self._wrap(node.left)} or {self._wrap(node.right)}"
        if isinstance(node, exp.Not):
            inner = node.this
            if isinstance(inner, exp.Is):
                return self._is(inner, negate=True)
            if isinstance(inner, exp.In):
                return self._in(inner, negate=True)
            if isinstance(inner, exp.Like):
                raise NotPushable
            # `not` isn't among Business Central's filter operators (same page).
            if self.kind == ProfileKind.BC:
                raise NotPushable
            return f"not ({self(inner)})"
        if type(node) in _OPS:
            op = _OPS[type(node)]
            left, right = node.left, node.right
            if not isinstance(left, exp.Column) and isinstance(right, exp.Column):
                left, right, op = right, left, _FLIP[op]
            p = self.prop(left)
            value = _literal(right)
            if p.is_enum and op not in ("eq", "ne"):
                raise NotPushable
            if value is None and op not in ("eq", "ne"):
                raise NotPushable
            return f"{p.name} {op} {format_value(p, value, self.kind)}"
        if isinstance(node, exp.Is):
            return self._is(node, negate=False)
        if isinstance(node, exp.In):
            return self._in(node, negate=False)
        if isinstance(node, exp.Like):
            return self._like(node)
        raise NotPushable

    def _fields(self, node: exp.Expression) -> set[str]:
        return {c.name.lower() for c in node.find_all(exp.Column)}

    def _wrap(self, node: exp.Expression) -> str:
        text = self(node)
        while isinstance(node, exp.Paren):
            node = node.this
        return f"({text})" if isinstance(node, exp.Or) else text

    def _is(self, node: exp.Is, negate: bool) -> str:
        if not isinstance(node.expression, exp.Null):
            raise NotPushable
        p = self.prop(node.this)
        return f"{p.name} {'ne' if negate else 'eq'} null"

    def _in(self, node: exp.In, negate: bool) -> str:
        if node.args.get("query") or not node.expressions:
            raise NotPushable
        p = self.prop(node.this)
        values = [_literal(v) for v in node.expressions]
        op, join = ("ne", " and ") if negate else ("eq", " or ")
        parts = [f"{p.name} {op} {format_value(p, v, self.kind)}" for v in values]
        return parts[0] if len(parts) == 1 else "(" + join.join(parts) + ")"

    def _like(self, node: exp.Like) -> str:
        p = self.prop(node.this)
        pattern = _literal(node.expression)
        if not isinstance(pattern, str) or "_" in pattern or "[" in pattern:
            raise NotPushable
        core = pattern.strip("%")
        if "%" in core or "*" in core or not core:
            raise NotPushable
        starts, ends = pattern.startswith("%"), pattern.endswith("%")
        text = core.replace("'", "''")
        if self.kind == ProfileKind.FO:
            # F&O matches `*` wildcards inside eq (no startswith / contains functions).
            return f"{p.name} eq '{'*' if starts else ''}{text}{'*' if ends else ''}'"
        if starts and ends:
            return f"contains({p.name},'{text}')"
        if ends:
            return f"startswith({p.name},'{text}')"
        if starts:
            return f"endswith({p.name},'{text}')"
        return f"{p.name} eq '{text}'"


def _from(select: exp.Select) -> exp.Expression | None:
    f = select.args.get("from_") or select.args.get("from")
    return f.this if f is not None else None


def _conjuncts(node: exp.Expression) -> list[exp.Expression]:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _conjuncts(node.left) + _conjuncts(node.right)
    return [node]


def _top(select: exp.Select) -> int | None:
    limit = select.args.get("limit")
    if limit is None:
        return None
    value = limit.expression if isinstance(limit, exp.Limit) else limit.this
    try:
        n = _literal(value)
    except NotPushable:
        raise UnsupportedSqlError("TOP must be a number") from None
    if not isinstance(n, int) or n < 0:
        raise UnsupportedSqlError("TOP must be a whole number")
    return n


def _simple(select: exp.Select) -> bool:
    """One table, no joins / grouping / functions in the output: OData answers it alone."""
    if not isinstance(select, exp.Select):
        return False
    if select.args.get("joins") or select.args.get("group") or select.args.get("having"):
        return False
    if select.args.get("distinct") or select.args.get("with") or select.args.get("offset"):
        return False
    if not isinstance(_from(select), exp.Table):
        return False
    if select.find(exp.Subquery) or select.find(exp.Window) or select.find(exp.AggFunc):
        return False
    for e in select.expressions:
        inner = e.this if isinstance(e, exp.Alias) else e
        if not isinstance(inner, exp.Column | exp.Star):
            return False
    order = select.args.get("order")
    if order:
        for o in order.expressions:
            if not isinstance(o.this, exp.Column):
                return False
    return True


def plan_query(sql: str, entities: dict[str, ODataEntity], kind: ProfileKind) -> ODataPlan:
    """Plan a SELECT; `entities` maps each table name the SQL uses (lower-cased) to its
    metadata."""
    tree = parse_select(sql)
    if isinstance(tree, exp.Select) and _simple(tree):
        try:
            return _plan_server(tree, entities, kind)
        except NotPushable:
            pass
    return _plan_local(tree, entities, kind)


def _entity_for(table: exp.Table, entities: dict[str, ODataEntity]) -> ODataEntity:
    e = entities.get(table.name.lower())
    if e is None:
        raise UnsupportedSqlError(f"No entity '{table.name}'.")
    return e


def _plan_server(
    select: exp.Select, entities: dict[str, ODataEntity], kind: ProfileKind
) -> ODataPlan:
    table = _from(select)
    assert isinstance(table, exp.Table)
    entity = _entity_for(table, entities)
    flt = _Filter(entity, kind, table.alias or None)
    output: list[tuple[str, str]] = []
    for e in select.expressions:
        inner = e.this if isinstance(e, exp.Alias) else e
        if isinstance(inner, exp.Star) or (
            isinstance(inner, exp.Column) and isinstance(inner.this, exp.Star)
        ):
            output += [(p.name, p.name) for p in entity.properties]
            continue
        p = flt.prop(inner)
        output.append((e.alias_or_name if isinstance(e, exp.Alias) else p.name, p.name))
    where = select.args.get("where")
    text = flt(where.this) if where is not None else None
    orderby = []
    order = select.args.get("order")
    if order:
        for o in order.expressions:
            p = flt.prop(o.this)
            orderby.append(f"{p.name} desc" if o.args.get("desc") else p.name)
    star = any(isinstance(e, exp.Star) for e in select.expressions)
    scan = ODataScan(
        table=table.name,
        entity=entity,
        select=[] if star else list(dict.fromkeys(p for _, p in output)),
        filter=text,
        orderby=orderby,
        top=_top(select),
    )
    return ODataPlan([scan], output=output)


def _plan_local(
    tree: exp.Expression, entities: dict[str, ODataEntity], kind: ProfileKind
) -> ODataPlan:
    from d365tool.sql.localdb import to_sqlite

    names = query_tables(tree)
    if not names:
        raise UnsupportedSqlError("The query reads no entity")
    star = any(isinstance(s.parent, exp.Select | exp.Column) for s in tree.find_all(exp.Star))
    scans: list[ODataScan] = []
    warnings: list[str] = []
    single = len(names) == 1 and isinstance(tree, exp.Select)
    referenced = {c.name.lower() for c in tree.find_all(exp.Column) if c.name}
    for name in names:
        entity = entities.get(name.lower())
        if entity is None:
            raise UnsupportedSqlError(f"No entity '{name}'.")
        select = [] if star else [p.name for p in entity.properties if p.name.lower() in referenced]
        if not star and not select:
            select = entity.keys[:1] or [p.name for p in entity.properties[:1]]
        scan = ODataScan(table=name, entity=entity, select=select)
        if single:
            assert isinstance(tree, exp.Select)
            table = _from(tree)
            alias = table.alias if isinstance(table, exp.Table) else None
            where = tree.args.get("where")
            if where is not None and not tree.find(exp.Subquery):
                flt = _Filter(entity, kind, alias or None)
                pushed = []
                for c in _conjuncts(where.this):
                    try:
                        pushed.append(flt._wrap(c))
                    except NotPushable:
                        continue
                scan.filter = " and ".join(pushed) or None
        scans.append(scan)
    warnings.append(
        "Part of this query runs locally: every matching row is read from the server first"
    )
    return ODataPlan(scans, local_sql=to_sqlite(tree), warnings=warnings)


def describe_plan(plan: ODataPlan, url_of: Any) -> str:
    """Text for --explain: each OData request and the local SQLite step."""
    lines = []
    for s in plan.scans:
        lines.append(f"GET {url_of(s)}")
    if plan.local_sql:
        lines += ["", "Local SQLite:", plan.local_sql]
    else:
        lines += ["", "Runs entirely on the server."]
    return "\n".join(lines)
