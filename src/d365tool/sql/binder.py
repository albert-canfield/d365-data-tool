"""Parse T-SQL with sqlglot and bind it against metadata into a QueryPlan."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from d365tool.metadata.models import (
    AttributeMeta,
    EntityMeta,
    MetadataProvider,
    RelationshipMeta,
    UnknownEntityError,
)
from d365tool.sql.errors import BindError, SqlParseError, UnsupportedSqlError
from d365tool.sql.plan import (
    Condition,
    EntityNode,
    FetchAttribute,
    Filter,
    LinkFilter,
    Order,
    OutputItem,
    Predicate,
    QueryPlan,
    iter_links,
    predicate_nodes,
)
from d365tool.sql.values import (
    INT_TYPES,
    NUMBER_TYPES,
    OPTION_TYPES,
    TEXT_TYPES,
    Value,
    coerce,
    literal,
)

FETCH_TOP_LIMIT = 5000

_COMPARISONS: dict[type[exp.Expression], str] = {
    exp.EQ: "eq",
    exp.NEQ: "ne",
    exp.GT: "gt",
    exp.GTE: "ge",
    exp.LT: "lt",
    exp.LTE: "le",
}
_MIRROR = {"eq": "eq", "ne": "ne", "gt": "lt", "lt": "gt", "ge": "le", "le": "ge"}
_NEGATE = {
    "eq": "ne",
    "ne": "eq",
    "gt": "le",
    "le": "gt",
    "lt": "ge",
    "ge": "lt",
    "like": "not-like",
    "not-like": "like",
    "in": "not-in",
    "not-in": "in",
    "between": "not-between",
    "not-between": "between",
    "null": "not-null",
    "not-null": "null",
}
_AGGREGATES: dict[type[exp.Expression], str] = {
    exp.Sum: "sum",
    exp.Avg: "avg",
    exp.Min: "min",
    exp.Max: "max",
}
# FetchXML dategrouping that matches SQL exactly when grouped in UTC (usertimezone="false").
# week and quarter differ (first day of week, fiscal quarters), so they stay local.
_DATE_PARTS: dict[type[exp.Expression], str] = {
    exp.Year: "year",
    exp.Month: "month",
    exp.Day: "day",
}
_UNSUPPORTED_CLAUSES = {
    "with": "WITH (common table expressions)",
    "with_": "WITH (common table expressions)",
    "having": "HAVING",
    "qualify": "QUALIFY",
    "windows": "WINDOW",
    "offset": "OFFSET / FETCH",
    "into": "SELECT INTO",
    "laterals": "APPLY / LATERAL",
    "pivots": "PIVOT",
}
_LOCAL = "needs local evaluation (the server cannot run it)"
CHOICE_TYPES = OPTION_TYPES | {"Boolean"}
# Columns with display text: `<column>name` reads it (the TDS endpoint's name columns).
LABELLED_TYPES = CHOICE_TYPES | {"Lookup", "Customer", "Owner", "MultiSelectPicklist"}


def name_base(meta: EntityMeta, name: str) -> AttributeMeta | None:
    """The choice / yes-no / lookup column whose display text `name` (`<column>name`) is."""
    low = name.lower()
    if len(low) <= 4 or not low.endswith("name"):
        return None
    base = meta.attribute(low[:-4])
    if base is None or base.attribute_type not in LABELLED_TYPES or not base.is_valid_for_read:
        return None
    return base


def _is_aggregate(node: exp.Expression) -> bool:
    return isinstance(node, exp.Count | exp.Sum | exp.Avg | exp.Min | exp.Max)


def _unwrap_alias(item: exp.Expression) -> tuple[exp.Expression, str | None]:
    if isinstance(item, exp.Alias):
        return item.this, item.alias
    return item, None


def _fetch_alias(text: str) -> str:
    alias = re.sub(r"[^A-Za-z0-9_]", "_", text)
    if not alias or not alias[0].isalpha():
        alias = "c_" + alias
    return alias.lower()


def _suggest(name: str, candidates: list[str]) -> str:
    hints = difflib.get_close_matches(name.lower(), candidates, n=3, cutoff=0.6)
    return f" Did you mean: {', '.join(hints)}?" if hints else ""


def parse_select(sql: str) -> exp.Select:
    try:
        statements = [s for s in sqlglot.parse(sql, read="tsql") if s is not None]
    except ParseError as e:
        raise SqlParseError(f"Could not parse SQL: {e}") from None
    if len(statements) != 1:
        raise UnsupportedSqlError("Exactly one SQL statement is supported per query")
    stmt = statements[0]
    if isinstance(stmt, exp.SetOperation):
        raise UnsupportedSqlError(f"UNION / INTERSECT / EXCEPT {_LOCAL}")
    if not isinstance(stmt, exp.Select):
        raise UnsupportedSqlError(f"Only SELECT is supported, not {stmt.key.upper()}")
    return stmt


def resolve_table(metadata: MetadataProvider, table: exp.Table, warnings: list[str]) -> EntityMeta:
    """Entity for a table reference given as logical name or entity set name."""
    if table.catalog or (table.db and table.db.lower() != "dbo"):
        raise BindError(f"Unknown schema in table name '{table.sql('tsql')}'; use dbo or none")
    name = table.name
    try:
        return metadata.get_entity(name)
    except (UnknownEntityError, KeyError):
        pass
    meta = metadata.find_entity_by_set_name(name)
    if meta is None:
        raise BindError(f"Unknown table '{name}': no entity with that logical name")
    warnings.append(
        f"'{name}' is an entity set name; using entity logical name '{meta.logical_name}'"
    )
    return meta


@dataclass(eq=False)
class _SubJoin:
    """A JOIN inside a subquery: `node.attr = other.other_attr` along a relationship."""

    node: EntityNode
    attr: AttributeMeta
    other: EntityNode
    other_attr: AttributeMeta
    left: bool
    on: list[exp.Expression]  # the ON clause's other conditions


class Binder:
    def __init__(self, metadata: MetadataProvider, warnings: list[str]):
        self.metadata = metadata
        self.warnings = warnings
        self.nodes: list[EntityNode] = []
        self._aliases: set[str] = set()
        self._outer: list[list[EntityNode]] = []  # enclosing scopes while binding a subquery

    def bind(self, select: exp.Select, page_size: int | None = None) -> QueryPlan:
        for key, label in _UNSUPPORTED_CLAUSES.items():
            if select.args.get(key):
                raise UnsupportedSqlError(f"{label} {_LOCAL}")
        from_ = select.args.get("from_") or select.args.get("from")
        if from_ is None:
            raise UnsupportedSqlError("SELECT without FROM is not supported")
        root = self._root(from_.this)
        plan = QueryPlan(root=root, page_size=page_size)
        for join in select.args.get("joins") or []:
            self._join(join)

        group = select.args.get("group")
        plan.aggregate = bool(group) or any(
            _is_aggregate(_unwrap_alias(e)[0]) for e in select.expressions
        )
        plan.distinct = bool(select.args.get("distinct")) and not plan.aggregate
        if plan.aggregate:
            self._aggregate_select(plan, select, group)
        else:
            self._select(plan, select)

        where = select.args.get("where")
        if where is not None:
            self._where(plan, where.this)
        order = select.args.get("order")
        if order is not None:
            self._order(plan, order)
        plan.top = self._top(select)
        return plan

    def _entity(self, table: exp.Expression) -> EntityMeta:
        if not isinstance(table, exp.Table) or not isinstance(table.this, exp.Identifier):
            raise UnsupportedSqlError(f"Subqueries and table functions in FROM {_LOCAL}")
        return resolve_table(self.metadata, table, self.warnings)

    def _register(self, node: EntityNode) -> None:
        key = node.sql_name.lower()
        if key in self._aliases:
            raise BindError(
                f"Table name or alias '{node.sql_name}' is used twice; "
                "give each table a unique alias"
            )
        self._aliases.add(key)
        self.nodes.append(node)

    def _root(self, table: exp.Expression) -> EntityNode:
        meta = self._entity(table)
        node = EntityNode(meta=meta, sql_name=(table.alias or table.name).lower())
        self._register(node)
        return node

    def _join(self, join: exp.Join) -> None:
        side = (join.args.get("side") or "").upper()
        kind = (join.args.get("kind") or "").upper()
        if side == "" and kind in ("", "INNER"):
            link_type = "inner"
        elif side == "LEFT" and kind in ("", "OUTER"):
            link_type = "outer"
        else:
            raise UnsupportedSqlError(
                f"{' '.join(p for p in (side, kind) if p)} JOIN is not supported; "
                "use INNER JOIN or LEFT JOIN"
            )
        if join.args.get("using"):
            raise UnsupportedSqlError("JOIN ... USING is not supported; use JOIN ... ON")
        on = join.args.get("on")
        if on is None:
            raise UnsupportedSqlError("JOIN needs an ON clause comparing two columns")

        table = join.this
        meta = self._entity(table)
        sql_name = (table.alias or table.name).lower()
        node = EntityNode(meta=meta, sql_name=sql_name, alias=sql_name, link_type=link_type)
        existing = list(self.nodes)
        self._register(node)

        key: tuple[EntityNode, AttributeMeta, AttributeMeta] | None = None
        extra: list[exp.Expression] = []
        for conjunct in _conjuncts(on):
            if (
                key is None
                and isinstance(conjunct, exp.EQ)
                and isinstance(conjunct.this, exp.Column)
                and isinstance(conjunct.expression, exp.Column)
            ):
                left = self._column(conjunct.this)
                right = self._column(conjunct.expression)
                if left[0] is node and right[0] in existing:
                    key = (right[0], right[1], left[1])
                    continue
                if right[0] is node and left[0] in existing:
                    key = (left[0], left[1], right[1])
                    continue
            extra.append(conjunct)
        if key is None:
            raise UnsupportedSqlError(
                f"JOIN {table.name} ON must compare a column of '{sql_name}' "
                "with a column of a table earlier in the FROM clause"
            )
        parent, parent_attr, child_attr = key
        node.parent = parent
        node.to_attr = parent_attr.logical_name
        node.from_attr = child_attr.logical_name
        rel, many_to_one = _find_relationship(parent.meta, parent_attr, meta, child_attr)
        node.relationship, node.many_to_one = rel, many_to_one
        if rel is None:
            self.warnings.append(
                f"No relationship in metadata joins {parent.meta.logical_name}."
                f"{parent_attr.logical_name} to {meta.logical_name}.{child_attr.logical_name}; "
                "FetchXML will join the columns directly"
            )
        parent.children.append(node)

        for conjunct in extra:
            pred = self._predicate(conjunct)
            if any(n is not node for n in predicate_nodes(pred)) or any(
                link.node.parent is not node for link in iter_links(pred)
            ):
                raise UnsupportedSqlError(
                    f"JOIN ON conditions may only reference the joined table '{sql_name}' "
                    f"besides the join columns: {conjunct.sql('tsql')}"
                )
            node.filter_items.append(pred)
            node.on_filter = True

    def _name_column(self, col: exp.Column) -> tuple[EntityNode, AttributeMeta] | None:
        """(node, base column) when `col` is a `<column>name` display-text column."""
        if isinstance(col.this, exp.Star):
            return None
        if col.table:
            node = next((n for n in self.nodes if n.sql_name == col.table.lower()), None)
            if node is None:
                return None
            base = name_base(node.meta, col.name)
            return (node, base) if base is not None else None
        found = [(n, b) for n in self.nodes if (b := name_base(n.meta, col.name)) is not None]
        if len(found) > 1:
            options = ", ".join(f"{n.sql_name}.{col.name.lower()}" for n, _ in found)
            raise BindError(f"Ambiguous column '{col.name}'; qualify it as one of: {options}")
        return found[0] if found else None

    def _column(self, col: exp.Column) -> tuple[EntityNode, AttributeMeta]:
        if self._name_column(col) is not None:
            raise UnsupportedSqlError(f"The name column '{col.sql('tsql')}' here {_LOCAL}")
        name = col.name
        qualifier = col.table
        if qualifier:
            node = next((n for n in self.nodes if n.sql_name == qualifier.lower()), None)
            if node is None and self._in_outer_scope(col):
                raise UnsupportedSqlError(
                    f"The outer reference '{col.sql('tsql')}' in a subquery {_LOCAL}"
                )
            if node is None:
                known = ", ".join(n.sql_name for n in self.nodes)
                raise BindError(
                    f"Unknown table or alias '{qualifier}' in '{col.sql('tsql')}'. Known: {known}"
                )
            attr = node.meta.attribute(name)
            if attr is None:
                where = node.meta.logical_name
                if node.sql_name != where:
                    where += f" ({node.sql_name})"
                raise BindError(
                    f"Unknown column '{name}' on {where}."
                    + _suggest(name, list(node.meta.attributes))
                )
        else:
            matches = [(n, a) for n in self.nodes if (a := n.meta.attribute(name)) is not None]
            if not matches and self._in_outer_scope(col):
                raise UnsupportedSqlError(
                    f"The outer reference '{col.sql('tsql')}' in a subquery {_LOCAL}"
                )
            if not matches:
                candidates = [a for n in self.nodes for a in n.meta.attributes]
                tables = ", ".join(n.meta.logical_name for n in self.nodes)
                raise BindError(
                    f"Unknown column '{name}' (searched {tables})." + _suggest(name, candidates)
                )
            if len(matches) > 1:
                options = ", ".join(f"{n.sql_name}.{a.logical_name}" for n, a in matches)
                raise BindError(f"Ambiguous column '{name}'; qualify it as one of: {options}")
            node, attr = matches[0]
        if not attr.is_valid_for_read:
            raise BindError(
                f"Column '{attr.logical_name}' on {node.meta.logical_name} is not readable"
            )
        return node, attr

    def _select(self, plan: QueryPlan, select: exp.Select) -> None:
        for item in select.expressions:
            expr, alias = _unwrap_alias(item)
            if isinstance(expr, exp.Star):
                for node in self.nodes:
                    self._select_all(plan, node)
            elif isinstance(expr, exp.Column) and isinstance(expr.this, exp.Star):
                node = next((n for n in self.nodes if n.sql_name == expr.table.lower()), None)
                if node is None:
                    raise BindError(
                        f"Unknown table or alias '{expr.table}' in '{expr.sql('tsql')}'"
                    )
                self._select_all(plan, node)
            elif isinstance(expr, exp.Column) and (named := self._name_column(expr)):
                node, base = named
                node.add_attribute(base.logical_name)
                plan.outputs.append(
                    OutputItem(alias or f"{base.logical_name}name", node, base, label=True)
                )
            elif isinstance(expr, exp.Column):
                node, attr = self._column(expr)
                node.add_attribute(attr.logical_name)
                plan.outputs.append(OutputItem(alias or attr.logical_name, node, attr))
            else:
                raise UnsupportedSqlError(f"'{expr.sql('tsql')}' in SELECT {_LOCAL}")

    def _select_all(self, plan: QueryPlan, node: EntityNode) -> None:
        node.all_attributes = True
        node.attributes = [a for a in node.attributes if a.aggregate is not None]
        for attr in node.meta.attributes.values():
            if not attr.is_valid_for_read or attr.attribute_type == "Virtual":
                continue
            base = name_base(node.meta, attr.logical_name)
            if base is not None:
                plan.outputs.append(OutputItem(attr.logical_name, node, base, label=True))
            else:
                plan.outputs.append(OutputItem(attr.logical_name, node, attr))

    def _aggregate_select(
        self, plan: QueryPlan, select: exp.Select, group: exp.Group | None
    ) -> None:
        aliases: set[str] = set()

        def unique(base: str) -> str:
            alias, n = _fetch_alias(base), 2
            stem = alias
            while alias in aliases:
                alias, n = f"{stem}_{n}", n + 1
            aliases.add(alias)
            return alias

        grouped: dict[tuple[int, str, str | None], str] = {}
        group_exprs = list(group.expressions) if group else []
        group_keys: list[tuple[EntityNode, AttributeMeta, str | None]] = []
        for g in group_exprs:
            part = self._date_part(g)
            if part is not None:
                group_keys.append(part)
                continue
            if not isinstance(g, exp.Column):
                raise UnsupportedSqlError(f"GROUP BY '{g.sql('tsql')}' {_LOCAL}")
            group_keys.append((*self._column(g), None))

        def group_alias(
            node: EntityNode, attr: AttributeMeta, sql_alias: str | None, part: str | None = None
        ) -> str:
            key = (id(node), attr.logical_name, part)
            if key not in grouped:
                base = attr.logical_name if node.is_root else f"{node.alias}_{attr.logical_name}"
                alias = unique(sql_alias or (f"{part}_{base}" if part else base))
                grouped[key] = alias
                node.attributes.append(
                    FetchAttribute(attr.logical_name, alias=alias, groupby=True, dategrouping=part)
                )
            return grouped[key]

        for item in select.expressions:
            expr, sql_alias = _unwrap_alias(item)
            part_key = self._date_part(expr)
            if part_key is not None:
                node, attr, part = part_key
                if part_key not in group_keys:
                    raise BindError(
                        f"'{expr.sql('tsql')}' must appear in GROUP BY or be aggregated"
                    )
                alias = group_alias(node, attr, sql_alias, part)
                plan.outputs.append(OutputItem(sql_alias or alias, node, None, fetch_alias=alias))
            elif isinstance(expr, exp.Column) and not isinstance(expr.this, exp.Star):
                node, attr = self._column(expr)
                if not any(
                    n is node and a.logical_name == attr.logical_name and p is None
                    for n, a, p in group_keys
                ):
                    raise BindError(
                        f"Column '{expr.sql('tsql')}' must appear in GROUP BY or be aggregated"
                    )
                alias = group_alias(node, attr, sql_alias)
                plan.outputs.append(
                    OutputItem(sql_alias or attr.logical_name, node, attr, fetch_alias=alias)
                )
            elif _is_aggregate(expr):
                func, node, attr, distinct = self._aggregate(expr)
                if func == "count":
                    base = "count"
                elif distinct:
                    base = f"countdistinct_{attr.logical_name}"
                elif func == "countcolumn":
                    base = f"count_{attr.logical_name}"
                else:
                    base = f"{func}_{attr.logical_name}"
                alias = unique(sql_alias or base)
                node.attributes.append(
                    FetchAttribute(
                        attr.logical_name, alias=alias, aggregate=func, distinct=distinct
                    )
                )
                plan.outputs.append(
                    OutputItem(
                        sql_alias or alias,
                        node,
                        None if func == "count" else attr,
                        aggregate="countdistinct" if distinct else func,
                        fetch_alias=alias,
                    )
                )
            elif isinstance(expr, exp.Star) or isinstance(expr, exp.Column):
                raise BindError("SELECT * cannot be combined with GROUP BY or aggregates")
            else:
                raise UnsupportedSqlError(f"'{expr.sql('tsql')}' in SELECT {_LOCAL}")
        for node, attr, part in group_keys:
            group_alias(node, attr, None, part)

    def _date_part(self, e: exp.Expression) -> tuple[EntityNode, AttributeMeta, str] | None:
        """YEAR / MONTH / DAY of a date column: FetchXML dategrouping (in UTC)."""
        part = _DATE_PARTS.get(type(e))
        if part is None:
            return None
        arg = e.this
        if isinstance(arg, exp.TsOrDsToDate):
            arg = arg.this
        if not isinstance(arg, exp.Column):
            return None
        node, attr = self._column(arg)
        if attr.attribute_type != "DateTime":
            return None
        return node, attr, part

    def _aggregate(self, expr: exp.Expression) -> tuple[str, EntityNode, AttributeMeta, bool]:
        arg = expr.this
        distinct = isinstance(arg, exp.Distinct)
        if distinct:
            if len(arg.expressions) != 1:
                raise UnsupportedSqlError(f"'{expr.sql('tsql')}' {_LOCAL}")
            arg = arg.expressions[0]
        if isinstance(expr, exp.Count):
            if isinstance(arg, exp.Star) or (
                not distinct and isinstance(arg, exp.Literal) and not arg.is_string
            ):
                root = self.nodes[0]
                return "count", root, root.meta.attribute(root.meta.primary_id_attribute), False
            if not isinstance(arg, exp.Column):
                raise UnsupportedSqlError(f"'{expr.sql('tsql')}' {_LOCAL}")
            node, attr = self._column(arg)
            return "countcolumn", node, attr, distinct
        func = _AGGREGATES[type(expr)]
        if distinct:
            raise UnsupportedSqlError(f"{func.upper()}(DISTINCT ...) {_LOCAL}")
        if not isinstance(arg, exp.Column):
            raise UnsupportedSqlError(f"'{expr.sql('tsql')}' {_LOCAL}")
        node, attr = self._column(arg)
        allowed = INT_TYPES | NUMBER_TYPES
        if func in ("min", "max"):
            allowed = allowed | {"DateTime"}
        if attr.attribute_type not in allowed:
            raise BindError(
                f"{func.upper()} is not supported on {attr.attribute_type} column "
                f"'{attr.logical_name}'"
            )
        return func, node, attr, False

    def _where(self, plan: QueryPlan, where: exp.Expression) -> None:
        pred = self._predicate(where)
        conjuncts = pred.items if isinstance(pred, Filter) and pred.type == "and" else [pred]
        for conjunct in conjuncts:
            nodes = predicate_nodes(conjunct)
            target = nodes[0] if len(nodes) == 1 else None
            if (
                target is not None
                and not target.is_root
                and all(n.link_type == "inner" for n in target.chain())
            ):
                owner = target
                target.filter_items.append(conjunct)
            else:
                owner = plan.root
                plan.filter_items.append(conjunct)
            for link in iter_links(conjunct):
                parent = link.node.parent
                if parent is not owner:
                    name = parent.sql_name if parent is not None else "?"
                    raise UnsupportedSqlError(
                        f"A subquery correlated with '{name}' inside this condition {_LOCAL}"
                    )

    def _predicate(self, e: exp.Expression, negate: bool = False) -> Predicate:
        if isinstance(e, exp.Paren):
            return self._predicate(e.this, negate)
        if isinstance(e, exp.Not):
            return self._predicate(e.this, not negate)
        if isinstance(e, exp.And | exp.Or):
            kind = "and" if isinstance(e, exp.And) != negate else "or"
            items: list[Predicate] = []
            for side in (e.this, e.expression):
                sub = self._predicate(side, negate)
                if isinstance(sub, Filter) and sub.type == kind:
                    items.extend(sub.items)
                else:
                    items.append(sub)
            return Filter(kind, items)
        if isinstance(e, exp.Exists):
            return self._exists(e.this, "not any" if negate else "any", e)
        if isinstance(e, exp.In) and e.args.get("query") is not None:
            negated = negate != bool(e.args.get("is_not") or e.args.get("negate"))
            return self._in_subquery(e, negated)
        if _is_aggregate(e) or e.find(exp.AggFunc):
            raise UnsupportedSqlError("Aggregates in WHERE are not allowed; HAVING " + _LOCAL)
        if e.find(exp.Subquery, exp.Exists, exp.Select):
            raise UnsupportedSqlError(f"Subqueries {_LOCAL}")

        if isinstance(e, exp.EQ | exp.NEQ | exp.In | exp.Is):
            labelled = self._label_condition(e, negate)
            if labelled is not None:
                return labelled
        if isinstance(e, exp.Like | exp.ILike):
            node, attr = self._operand_column(e.this, e)
            if attr.attribute_type not in TEXT_TYPES:
                raise BindError(
                    f"LIKE is only supported on text columns; '{attr.logical_name}' "
                    f"is {attr.attribute_type}"
                )
            pattern = literal(e.expression)
            if not isinstance(pattern, str):
                raise BindError(f"LIKE needs a string pattern: {e.sql('tsql')}")
            op = "not-like" if negate != bool(e.args.get("negate")) else "like"
            return Condition(node, attr, op, [coerce(attr, pattern)])
        if isinstance(e, exp.In):
            if e.args.get("query") or e.args.get("unnest") or e.args.get("field"):
                raise UnsupportedSqlError(f"IN (subquery) {_LOCAL}")
            node, attr = self._operand_column(e.this, e)
            values = [self._value(attr, v, e) for v in e.expressions]
            op = "not-in" if negate != bool(e.args.get("is_not") or e.args.get("negate")) else "in"
            return Condition(node, attr, op, values)
        if isinstance(e, exp.Between):
            node, attr = self._operand_column(e.this, e)
            values = [self._value(attr, e.args["low"], e), self._value(attr, e.args["high"], e)]
            return Condition(node, attr, "not-between" if negate else "between", values)
        if isinstance(e, exp.Is):
            if not isinstance(e.expression, exp.Null):
                raise UnsupportedSqlError(f"'{e.sql('tsql')}' is not supported")
            node, attr = self._operand_column(e.this, e)
            return Condition(node, attr, "not-null" if negate else "null")
        op = _COMPARISONS.get(type(e))
        if op is None:
            raise UnsupportedSqlError(f"Condition '{e.sql('tsql')}' {_LOCAL}")
        left, right = e.this, e.expression
        if isinstance(left, exp.Column) and isinstance(right, exp.Column):
            return self._column_comparison(e, left, right, _NEGATE[op] if negate else op)
        if not isinstance(left, exp.Column) and isinstance(right, exp.Column):
            left, right, op = right, left, _MIRROR[op]
        node, attr = self._operand_column(left, e)
        if isinstance(right, exp.Null):
            raise BindError(f"'{e.sql('tsql')}' is never true in SQL; use IS NULL or IS NOT NULL")
        return Condition(node, attr, _NEGATE[op] if negate else op, [self._value(attr, right, e)])

    # EXISTS / IN (subquery) become a FetchXML link-entity inside a filter.

    def _outer_column(self, col: exp.Column) -> tuple[EntityNode, AttributeMeta] | None:
        """The column of the immediately enclosing query that `col` refers to, if any."""
        if not self._outer or isinstance(col.this, exp.Star):
            return None
        scope = self._outer[-1]
        if col.table:
            if any(n.sql_name == col.table.lower() for n in self.nodes):
                return None
            node = next((n for n in scope if n.sql_name == col.table.lower()), None)
            attr = node.meta.attribute(col.name) if node else None
            return (node, attr) if node is not None and attr is not None else None
        if any(n.meta.attribute(col.name) is not None for n in self.nodes):
            return None
        found = [(n, a) for n in scope if (a := n.meta.attribute(col.name)) is not None]
        return found[0] if len(found) == 1 else None

    def _in_outer_scope(self, col: exp.Column) -> bool:
        """`col` names a table or column of any enclosing query."""
        for scope in self._outer:
            if col.table and any(n.sql_name == col.table.lower() for n in scope):
                return True
            if not col.table and any(n.meta.attribute(col.name) for n in scope):
                return True
        return False

    def _inner_column(self, col: exp.Column) -> tuple[EntityNode, AttributeMeta] | None:
        """The subquery table column `col` names, or None (unknown, ambiguous, unreadable)."""
        if isinstance(col.this, exp.Star):
            return None
        if col.table:
            node = next((n for n in self.nodes if n.sql_name == col.table.lower()), None)
            found = [(node, node.meta.attribute(col.name))] if node is not None else []
        else:
            found = [(n, n.meta.attribute(col.name)) for n in self.nodes]
            found = [f for f in found if f[1] is not None]
        if len(found) != 1:
            return None
        node, attr = found[0]
        return (node, attr) if attr is not None and attr.is_valid_for_read else None

    def _sub_select(self, sub: exp.Expression, text: str) -> exp.Select:
        if isinstance(sub, exp.Subquery):
            sub = sub.this
        if not isinstance(sub, exp.Select):
            raise UnsupportedSqlError(f"The subquery in '{text}' {_LOCAL}")
        for key in (*_UNSUPPORTED_CLAUSES, "group", "order", "limit"):
            if sub.args.get(key):
                raise UnsupportedSqlError(f"The subquery in '{text}' {_LOCAL}")
        if any(e.find(exp.AggFunc, exp.Window) for e in sub.expressions):
            raise UnsupportedSqlError(f"Aggregates in the subquery of '{text}' {_LOCAL}")
        if (sub.args.get("from_") or sub.args.get("from")) is None:
            raise UnsupportedSqlError(f"The subquery in '{text}' {_LOCAL}")
        return sub

    def _enter(self, sub: exp.Select) -> tuple[list[_SubJoin], tuple[list[EntityNode], set[str]]]:
        """Open the subquery's scope: its FROM table and JOINs become this binder's tables."""
        from_ = sub.args.get("from_") or sub.args.get("from")
        table = from_.this
        meta = self._entity(table)
        node = EntityNode(meta=meta, sql_name=(table.alias or table.name).lower())
        saved = (self.nodes, self._aliases)
        self._outer.append(self.nodes)
        self.nodes, self._aliases = [node], {node.sql_name}
        try:
            return [self._sub_join(join) for join in sub.args.get("joins") or []], saved
        except Exception:
            self._leave(saved)
            raise

    def _leave(self, saved: tuple[list[EntityNode], set[str]]) -> None:
        self.nodes, self._aliases = saved
        self._outer.pop()

    def _sub_join(self, join: exp.Join) -> _SubJoin:
        """A JOIN inside a subquery: an equality along a relationship with an earlier table."""
        side = (join.args.get("side") or "").upper()
        kind = (join.args.get("kind") or "").upper()
        table = join.this
        words = " ".join(p for p in (side, kind) if p)
        label = f"{words + ' ' if words else ''}JOIN {table.sql('tsql')}"
        if side == "" and kind in ("", "INNER"):
            left = False
        elif side == "LEFT" and kind in ("", "OUTER"):
            left = True
        else:
            raise UnsupportedSqlError(f"{label} in a subquery {_LOCAL}")
        on = join.args.get("on")
        if on is None or join.args.get("using"):
            raise UnsupportedSqlError(f"{label} in a subquery without an ON clause {_LOCAL}")
        node = EntityNode(meta=self._entity(table), sql_name=(table.alias or table.name).lower())
        existing = list(self.nodes)
        self._register(node)

        key: tuple[AttributeMeta, EntityNode, AttributeMeta, exp.Expression] | None = None
        extra: list[exp.Expression] = []
        for conjunct in _conjuncts(on):
            if (
                key is None
                and isinstance(conjunct, exp.EQ)
                and isinstance(conjunct.this, exp.Column)
                and isinstance(conjunct.expression, exp.Column)
            ):
                a, b = self._column(conjunct.this), self._column(conjunct.expression)
                if a[0] is node and b[0] in existing:
                    key = (a[1], b[0], b[1], conjunct)
                    continue
                if b[0] is node and a[0] in existing:
                    key = (b[1], a[0], a[1], conjunct)
                    continue
            extra.append(conjunct)
        if key is None:
            raise UnsupportedSqlError(
                f"{label} in a subquery without 'column = column of an earlier table' "
                f"in its ON {_LOCAL}"
            )
        attr, other, other_attr, cond = key
        if _find_relationship(other.meta, other_attr, node.meta, attr)[0] is None:
            raise UnsupportedSqlError(
                f"{label} in a subquery, on columns with no relationship "
                f"({cond.sql('tsql')}), {_LOCAL}"
            )
        return _SubJoin(node, attr, other, other_attr, left, extra)

    def _hang(self, root: EntityNode, joins: list[_SubJoin]) -> list[EntityNode]:
        """Hang the subquery's joined tables under `root` (the table correlated with the outer
        query), each as a nested `any` link; a LEFT JOIN anti-join becomes `not any`.
        EXISTS over an inner join is EXISTS over the first table with EXISTS on the next."""
        for j in joins:
            if not j.left:
                continue
            name = j.node.sql_name
            if j.node is root:
                raise UnsupportedSqlError(
                    f"A subquery correlated through its LEFT JOIN table '{name}' {_LOCAL}"
                )
            if any(k.other is j.node for k in joins):
                raise UnsupportedSqlError(
                    f"A subquery joining further tables to its LEFT JOIN table '{name}' {_LOCAL}"
                )
        order: list[EntityNode] = []
        queue, seen = [root], {id(root)}
        while queue:
            cur = queue.pop(0)
            for j in joins:
                if j.other is cur and id(j.node) not in seen:
                    child, attr, parent_attr = j.node, j.attr, j.other_attr
                elif j.node is cur and id(j.other) not in seen:
                    child, attr, parent_attr = j.other, j.other_attr, j.attr
                else:
                    continue
                seen.add(id(child))
                child.parent = cur
                child.from_attr = attr.logical_name
                child.to_attr = parent_attr.logical_name
                child.relationship, child.many_to_one = _find_relationship(
                    cur.meta, parent_attr, child.meta, attr
                )
                child.link_type = "not any" if j.left else "any"
                order.append(child)
                queue.append(child)
        return order

    def _link(
        self,
        node: EntityNode,
        link_type: str,
        parent: tuple[EntityNode, AttributeMeta],
        child_attr: AttributeMeta,
        conjuncts: list[exp.Expression],
        joins: list[_SubJoin],
    ) -> LinkFilter:
        pnode, pattr = parent
        if _type_family(pattr) != _type_family(child_attr) or _type_family(pattr) is None:
            raise UnsupportedSqlError(
                f"Correlating {child_attr.attribute_type} with {pattr.attribute_type} {_LOCAL}"
            )
        node.parent = pnode
        node.link_type = link_type
        node.to_attr = pattr.logical_name
        node.from_attr = child_attr.logical_name
        node.relationship, node.many_to_one = _find_relationship(
            pnode.meta, pattr, node.meta, child_attr
        )
        hung = self._hang(node, joins)
        optional = {id(j.node): j for j in joins if j.left}
        anti: set[int] = set()
        pending = [(c, None) for c in conjuncts] + [(c, j) for j in joins for c in j.on]
        for conjunct, join in pending:
            pred = self._predicate(conjunct)
            owners = predicate_nodes(pred)
            if len(owners) > 1:
                raise UnsupportedSqlError(
                    f"The subquery condition '{conjunct.sql('tsql')}' uses more than one of "
                    f"its tables ({', '.join(n.sql_name for n in owners)}) and {_LOCAL}"
                )
            owner = owners[0] if owners else node
            left = optional.get(id(owner))
            if left is not None and join is not left:
                if join is None and _anti_join_key(pred, owner):
                    anti.add(id(owner))
                    continue
                raise UnsupportedSqlError(
                    f"The condition '{conjunct.sql('tsql')}' on '{owner.sql_name}', the LEFT "
                    f"JOIN table of a subquery, {_LOCAL}; only '{owner.sql_name}.<key> IS NULL' "
                    "(an anti-join) runs on the server"
                )
            if join is not None and join.left and owner is not join.node:
                raise UnsupportedSqlError(
                    f"The LEFT JOIN ON condition '{conjunct.sql('tsql')}' on "
                    f"'{owner.sql_name}' in a subquery {_LOCAL}"
                )
            if isinstance(pred, Filter) and pred.type == "and":
                owner.filter_items.extend(pred.items)
            else:
                owner.filter_items.append(pred)
        for j in joins:
            if j.left and id(j.node) not in anti:
                name = j.node.sql_name
                raise UnsupportedSqlError(
                    f"LEFT JOIN {j.node.meta.logical_name} {name} in a subquery without "
                    f"'WHERE {name}.<key> IS NULL' (an anti-join) {_LOCAL}"
                )
        for child in hung:
            assert child.parent is not None
            child.parent.filter_items.append(LinkFilter(child))
        return LinkFilter(node)

    def _exists(self, sub: exp.Expression, link_type: str, e: exp.Expression) -> LinkFilter:
        """EXISTS (SELECT ... FROM t [JOIN ...] WHERE t.col = outer.col AND ...) -> link-type
        any; tables joined in the subquery become links nested in its filter."""
        text = e.sql("tsql")
        select = self._sub_select(sub, text)
        joins, saved = self._enter(select)
        try:
            where = select.args.get("where")
            conjuncts = _conjuncts(where.this) if where is not None else []
            Outer = tuple[EntityNode, AttributeMeta]
            correlation: tuple[EntityNode, AttributeMeta, Outer] | None = None
            rest: list[exp.Expression] = []
            for conjunct in conjuncts:
                if (
                    correlation is None
                    and isinstance(conjunct, exp.EQ)
                    and isinstance(conjunct.this, exp.Column)
                    and isinstance(conjunct.expression, exp.Column)
                ):
                    left, right = conjunct.this, conjunct.expression
                    for a, b in ((left, right), (right, left)):
                        inner, outer = self._inner_column(a), self._outer_column(b)
                        if inner is not None and outer is not None:
                            correlation = (*inner, outer)
                            break
                    if correlation is not None:
                        continue
                rest.append(conjunct)
            if correlation is None:
                raise UnsupportedSqlError(
                    f"EXISTS without 'inner.column = outer.column' in its WHERE ('{text}') {_LOCAL}"
                )
            node, attr, outer = correlation
            return self._link(node, link_type, outer, attr, rest, joins)
        finally:
            self._leave(saved)

    def _in_subquery(self, e: exp.In, negated: bool) -> LinkFilter:
        """x IN (SELECT t.col FROM t [JOIN ...] WHERE ...) -> link-type any (NOT IN -> not any)."""
        text = e.sql("tsql")
        outer = self._operand_column(e.this, e)
        select = self._sub_select(e.args["query"], text)
        if len(select.expressions) != 1:
            raise UnsupportedSqlError(f"IN (subquery) needs one column ('{text}') {_LOCAL}")
        joins, saved = self._enter(select)
        try:
            picked = _unwrap_alias(select.expressions[0])[0]
            inner = self._inner_column(picked) if isinstance(picked, exp.Column) else None
            if inner is None:
                raise UnsupportedSqlError(f"The column of the IN subquery in '{text}' {_LOCAL}")
            where = select.args.get("where")
            conjuncts = _conjuncts(where.this) if where is not None else []
            link_type = "not any" if negated else "any"
            link = self._link(inner[0], link_type, outer, inner[1], conjuncts, joins)
            if negated and not (self._never_null_inner(*inner, conjuncts) and _never_null(*outer)):
                # NOT IN is unknown when either side is NULL; `not any` would keep the row.
                raise UnsupportedSqlError(
                    f"'{e.this.sql('tsql')} NOT IN (subquery)' on columns that may be NULL "
                    + _LOCAL
                )
            return link
        finally:
            self._leave(saved)

    def _never_null_inner(
        self, node: EntityNode, attr: AttributeMeta, conjuncts: list[exp.Expression]
    ) -> bool:
        if attr.is_primary_id:
            return True
        # An inner join on the column (a nested `any` link) keeps only rows where it is set.
        for item in node.filter_items:
            if (
                isinstance(item, LinkFilter)
                and item.node.link_type == "any"
                and item.node.to_attr == attr.logical_name
            ):
                return True
        for c in conjuncts:
            if (
                isinstance(c, exp.Not)
                and isinstance(c.this, exp.Is)
                and isinstance(c.this.expression, exp.Null)
                and isinstance(c.this.this, exp.Column)
                and self._inner_column(c.this.this) == (node, attr)
            ):
                return True
        return False

    def _label_condition(self, e: exp.Expression, negate: bool) -> Condition | None:
        """`<choice>name = 'label'` (also <>, IN, IS NULL) as a condition on the choice value."""
        col = e.this
        others = list(e.expressions) if isinstance(e, exp.In) else [e.expression]
        if isinstance(e, exp.EQ | exp.NEQ) and not isinstance(col, exp.Column):
            col, others = e.expression, [e.this]
        if not isinstance(col, exp.Column):
            return None
        named = self._name_column(col)
        if named is None:
            return None
        node, base = named
        if isinstance(e, exp.Is):
            if not isinstance(e.expression, exp.Null):
                return None
            return Condition(node, base, "not-null" if negate else "null")
        if base.attribute_type not in CHOICE_TYPES or (
            isinstance(e, exp.In) and e.args.get("query")
        ):
            raise UnsupportedSqlError(f"Condition '{e.sql('tsql')}' {_LOCAL}")
        values = []
        for other in others:
            text = literal(other) if isinstance(other, exp.Literal | exp.National) else None
            if not isinstance(text, str):
                raise UnsupportedSqlError(f"Condition '{e.sql('tsql')}' {_LOCAL}")
            matches = {o.value for o in base.options if o.label.casefold() == text.casefold()}
            if len(matches) != 1:
                raise UnsupportedSqlError(f"Condition '{e.sql('tsql')}' {_LOCAL}")
            value = matches.pop()
            boolean = base.attribute_type == "Boolean"
            values.append(Value("bool", bool(value)) if boolean else Value("int", value))
        if isinstance(e, exp.In):
            op = "not-in" if negate != bool(e.args.get("is_not") or e.args.get("negate")) else "in"
        else:
            op = "ne" if negate != isinstance(e, exp.NEQ) else "eq"
        return Condition(node, base, op, values)

    def _column_comparison(
        self, e: exp.Expression, left: exp.Column, right: exp.Column, op: str
    ) -> Condition:
        """Column-to-column comparison on one table, sent as FetchXML `valueof`."""
        lnode, lattr = self._operand_column(left, e)
        rnode, rattr = self._operand_column(right, e)
        if lnode is not rnode:
            raise UnsupportedSqlError(
                f"Comparing columns of different tables ({e.sql('tsql')}) {_LOCAL}"
            )
        if _type_family(lattr) != _type_family(rattr) or _type_family(lattr) is None:
            raise UnsupportedSqlError(
                f"Comparing {lattr.attribute_type} with {rattr.attribute_type} "
                f"({e.sql('tsql')}) {_LOCAL}"
            )
        return Condition(lnode, lattr, op, value_of=rattr.logical_name)

    def _operand_column(
        self, operand: exp.Expression, cond: exp.Expression
    ) -> tuple[EntityNode, AttributeMeta]:
        if not isinstance(operand, exp.Column) or isinstance(operand.this, exp.Star):
            raise UnsupportedSqlError(
                f"Condition '{cond.sql('tsql')}' must compare a column with literal values; "
                f"other expressions {_LOCAL}"
            )
        return self._column(operand)

    def _value(self, attr: AttributeMeta, node: exp.Expression, cond: exp.Expression):
        raw = literal(node)
        if raw is None:
            raise BindError(f"NULL is not allowed in '{cond.sql('tsql')}'; use IS NULL")
        return coerce(attr, raw)

    def _order(self, plan: QueryPlan, order: exp.Order) -> None:
        resolved: list[tuple[OutputItem | None, EntityNode | None, AttributeMeta | None, bool]] = []
        labels: list[bool] = []  # sorts on a `<column>name` (the display text)
        for ordered in order.expressions:
            desc = bool(ordered.args.get("desc"))
            e = ordered.this
            out: OutputItem | None = None
            if isinstance(e, exp.Literal) and not e.is_string:
                pos = int(e.this)
                if not 1 <= pos <= len(plan.outputs):
                    raise BindError(f"ORDER BY position {pos} is out of range")
                out = plan.outputs[pos - 1]
            elif isinstance(e, exp.Column) and not e.table:
                matches = [o for o in plan.outputs if o.name.lower() == e.name.lower()]
                sources = {
                    (id(o.node), o.attribute and o.attribute.logical_name, o.aggregate, o.label)
                    for o in matches
                }
                if len(sources) == 1:
                    out = matches[0]
            elif _is_aggregate(e):
                out = self._match_aggregate(plan, e)
            if out is not None:
                resolved.append((out, out.node, out.attribute, desc))
                labels.append(out.label)
                continue
            if not isinstance(e, exp.Column):
                raise UnsupportedSqlError(f"ORDER BY '{e.sql('tsql')}' {_LOCAL}")
            named = None if plan.aggregate else self._name_column(e)
            node, attr = named or self._column(e)
            resolved.append((None, node, attr, desc))
            labels.append(named is not None)

        if plan.aggregate:
            for out, node, attr, desc in resolved:
                alias = out.fetch_alias if out else None
                if alias is None and node is not None and attr is not None:
                    alias = next(
                        (
                            a.alias
                            for a in node.attributes
                            if a.groupby and a.name == attr.logical_name
                        ),
                        None,
                    )
                if alias is None:
                    raise BindError(
                        "ORDER BY in an aggregate query must use a selected or grouped column"
                    )
                plan.root.orders.append(Order(alias=alias, descending=desc))
                plan.sql_orders.append((None, alias, desc))
            return

        items = [(node, attr, desc) for _, node, attr, desc in resolved]
        # Dataverse sorts choice columns on their labels unless useraworderby is set (for
        # the whole query); lookups always sort on the related record's name.
        sorts = [(attr, label) for (_, attr, _), label in zip(items, labels, strict=True)]
        plan.label_order = any(label or attr.is_lookup for attr, label in sorts)
        plan.raw_order = any(
            not label and attr.attribute_type in CHOICE_TYPES for attr, label in sorts
        )
        if plan.raw_order and any(
            label and attr.attribute_type in CHOICE_TYPES for attr, label in sorts
        ):
            raise UnsupportedSqlError(
                f"Sorting on one choice column's value and another's label {_LOCAL}"
            )
        link_nodes = {id(n) for n, _, _ in items if not n.is_root}
        first_link = next((i for i, (n, _, _) in enumerate(items) if not n.is_root), len(items))
        in_place = (
            len(link_nodes) <= 1
            and all(n.is_root for n, _, _ in items[:first_link])
            and all(not n.is_root for n, _, _ in items[first_link:])
        )
        for node, attr, desc in items:
            plan.sql_orders.append((node, attr.logical_name, desc))
            if node.is_root or in_place:
                node.orders.append(Order(attribute=attr.logical_name, descending=desc))
            else:
                plan.root.orders.append(
                    Order(attribute=attr.logical_name, descending=desc, entityname=node.alias)
                )

    def _match_aggregate(self, plan: QueryPlan, e: exp.Expression) -> OutputItem | None:
        func, node, attr, distinct = self._aggregate(e)
        wanted = "countdistinct" if distinct else func
        for out in plan.outputs:
            if (
                out.aggregate == wanted
                and out.node is node
                and (
                    func == "count"
                    or (out.attribute and out.attribute.logical_name == attr.logical_name)
                )
            ):
                return out
        raise UnsupportedSqlError(f"ORDER BY {e.sql('tsql')} without selecting it {_LOCAL}")

    def _top(self, select: exp.Select) -> int | None:
        limit = select.args.get("limit")
        if limit is None:
            return None
        if not isinstance(limit, exp.Limit):
            raise UnsupportedSqlError(f"OFFSET / FETCH {_LOCAL}")
        options = limit.args.get("limit_options")
        if options is not None and (options.args.get("percent") or options.args.get("with_ties")):
            raise UnsupportedSqlError(f"TOP ... PERCENT / WITH TIES {_LOCAL}")
        value = literal(limit.expression)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise BindError("TOP needs a non-negative integer")
        return value


def _never_null(node: EntityNode, attr: AttributeMeta) -> bool:
    """A primary key read through inner joins only."""
    return attr.is_primary_id and all(n.link_type == "inner" for n in node.chain())


def _anti_join_key(pred: Predicate, node: EntityNode) -> bool:
    """`node.<key> IS NULL` for a LEFT JOIN table: true only when no row matched, as the
    primary key and the join column are set on every matched row."""
    return (
        isinstance(pred, Condition)
        and pred.node is node
        and pred.operator == "null"
        and (pred.attribute.is_primary_id or pred.attribute.logical_name == node.from_attr)
    )


def _type_family(attr: AttributeMeta) -> str | None:
    kind = attr.attribute_type
    if kind in TEXT_TYPES:
        return "text"
    if kind in INT_TYPES | NUMBER_TYPES:
        return "number"
    if kind == "DateTime":
        return "datetime"
    if kind in ("Uniqueidentifier", "Lookup", "Customer", "Owner"):
        return "guid"
    return None


def _conjuncts(e: exp.Expression) -> list[exp.Expression]:
    while isinstance(e, exp.Paren):
        e = e.this
    if isinstance(e, exp.And):
        return _conjuncts(e.this) + _conjuncts(e.expression)
    return [e]


def _find_relationship(
    parent: EntityMeta, parent_attr: AttributeMeta, child: EntityMeta, child_attr: AttributeMeta
) -> tuple[RelationshipMeta | None, bool]:
    p, pa = parent.logical_name.lower(), parent_attr.logical_name.lower()
    c, ca = child.logical_name.lower(), child_attr.logical_name.lower()
    for rel in parent.many_to_one + parent.one_to_many + child.many_to_one + child.one_to_many:
        ref = (rel.referenced_entity.lower(), rel.referenced_attribute.lower())
        refing = (rel.referencing_entity.lower(), rel.referencing_attribute.lower())
        if refing == (p, pa) and ref == (c, ca):
            return rel, True
        if ref == (p, pa) and refing == (c, ca):
            return rel, False
    return None, False
