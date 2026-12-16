"""Split a query the server cannot run whole into FetchXML scans plus a SQLite remainder.

Each SELECT scope that reads Dataverse tables becomes one or more scans. Per scope, in order
of preference:

1. aggregate pushdown: FROM / JOIN / WHERE / GROUP BY run on the server as an aggregate
   FetchXML; HAVING, expressions over aggregates, ORDER BY and TOP run locally;
2. joined scan: FROM / JOIN and every WHERE condition the server understands run as one
   FetchXML; the rest runs locally;
3. table scans: each table is read on its own (with the conditions that only touch it) and
   joined locally.

The local step is the original query, rewritten to read the scan tables, run in SQLite.
"""

from __future__ import annotations

import difflib
import itertools
import re
import sqlite3
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError, SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope

from d365tool.metadata.models import EntityMeta, MetadataProvider
from d365tool.sql.binder import LABELLED_TYPES, resolve_table
from d365tool.sql.errors import BindError, SqlParseError, SqlTranslationError, UnsupportedSqlError
from d365tool.sql.localdb import connect, create_table, to_sqlite
from d365tool.sql.plan import LocalRemainder, OutputColumn, ServerScan, TranslatedQuery
from d365tool.sql.values import OPTION_TYPES, coerce

_SERVER_AGGREGATES = (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)
_COMPARE = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
_NUMERIC = {"Integer": "INT", "BigInt": "BIGINT", "Decimal": "DECIMAL", "Money": "DECIMAL"}
_NUMERIC |= {"Double": "DOUBLE", "Picklist": "INT", "State": "INT", "Status": "INT"}
_NUMERIC |= {"Boolean": "INT"}


def parse_query(sql: str) -> exp.Query:
    try:
        statements = [s for s in sqlglot.parse(sql, read="tsql") if s is not None]
    except ParseError as e:
        raise SqlParseError(f"Could not parse SQL: {e}") from None
    if len(statements) != 1:
        raise UnsupportedSqlError("Exactly one SQL statement is supported per query")
    stmt = statements[0]
    if not isinstance(stmt, exp.Query):
        raise UnsupportedSqlError(f"Only SELECT is supported here, not {stmt.key.upper()}")
    return stmt


def table_names(tree: exp.Expression) -> list[str]:
    """Names of the Dataverse tables a statement reads (CTE names excluded)."""
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    return sorted(
        {
            t.name.lower()
            for t in tree.find_all(exp.Table)
            if t.name and not (t.name.lower() in ctes and not t.db)
        }
    )


def plan_local(
    sql: str,
    metadata: MetadataProvider,
    *,
    page_size: int | None = None,
    server_aggregates: bool = True,
    reason: str = "",
    warnings: list[str] | None = None,
) -> TranslatedQuery:
    return _Planner(metadata, page_size, server_aggregates, warnings).run(parse_query(sql), reason)


_Owners = dict[int, tuple[exp.Column, int, str]]  # id(column) -> (column, id(scope), alias)


@dataclass
class _ScopeInfo:
    scope: Scope
    tables: dict[str, exp.Table]  # alias -> entity table, FROM / JOIN order
    metas: dict[str, EntityMeta]
    need: dict[str, list[exp.Column]] = field(default_factory=dict)  # alias -> references


class _Planner:
    def __init__(
        self,
        metadata: MetadataProvider,
        page_size: int | None,
        server_aggregates: bool,
        warnings: list[str] | None,
    ):
        self.metadata = metadata
        self.page_size = page_size
        self.server_aggregates = server_aggregates
        self.warnings: list[str] = warnings if warnings is not None else []
        self.scans: list[ServerScan] = []
        self.counter = itertools.count(1)
        # (id(scope), alias) -> (new table qualifier or None to keep, column name prefix)
        self.renames: dict[tuple[int, str], tuple[str | None, str]] = {}

    # --- setup -------------------------------------------------------------------------

    def run(self, tree: exp.Query, reason: str) -> TranslatedQuery:
        if tree.find(exp.Lateral):
            raise UnsupportedSqlError(
                "CROSS APPLY / OUTER APPLY is not supported; run the FetchXML instead"
            )
        for limit in tree.find_all(exp.Limit):
            options = limit.args.get("limit_options")
            if options is not None and (
                options.args.get("percent") or options.args.get("with_ties")
            ):
                raise UnsupportedSqlError("TOP ... PERCENT / WITH TIES is not supported")
        metas = self._resolve_tables(tree)
        names = _output_names(tree)
        try:
            tree = qualify(
                tree,
                schema=self._schema(metas),
                dialect="tsql",
                quote_identifiers=False,
                identify=False,
                validate_qualify_columns=True,
            )
        except OptimizeError as e:
            raise BindError(self._friendly(str(e), metas)) from None
        except SqlglotError as e:
            raise UnsupportedSqlError(f"Cannot plan this query: {e}") from None

        scopes = traverse_scope(tree)
        infos = {id(s): self._info(s) for s in scopes}
        owners = self._owners(scopes, infos)
        self._labels_to_values(tree, owners, infos)
        for s in scopes:
            info = infos[id(s)]
            if info.tables:
                self._plan_scope(info, owners, tree)
        for col, scope_id, alias in owners.values():
            rename = self.renames.get((scope_id, alias))
            if rename is None:
                continue
            qualifier, prefix = rename
            if qualifier is not None:
                col.set("table", exp.to_identifier(qualifier))
            col.set("this", exp.to_identifier(prefix + col.name))

        local_sql = to_sqlite(tree)
        self._validate(local_sql)
        header = _header(tree, names)
        first = self.scans[0].query if self.scans else None
        return TranslatedQuery(
            entity=first.entity if first else "",
            entity_set=first.entity_set if first else "",
            fetchxml=first.fetchxml if first else "",
            odata=None,
            columns=[
                OutputColumn(
                    name=n,
                    entity="",
                    entity_alias=None,
                    attribute=None,
                    attribute_type=None,
                    fetch_key=n,
                )
                for n in header
            ],
            warnings=self.warnings,
            odata_unavailable="the query needs local evaluation",
            page_size=self.page_size,
            local_remainder=LocalRemainder(
                sql=local_sql,
                tsql=tree.sql("tsql", pretty=False),
                scans=self.scans,
                reason=reason,
            ),
            backend="fetchxml+sqlite" if self.scans else "sqlite",
        )

    def _resolve_tables(self, tree: exp.Query) -> dict[str, EntityMeta]:
        ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        metas: dict[str, EntityMeta] = {}
        for t in list(tree.find_all(exp.Table)):
            if not t.name or (t.name.lower() in ctes and not t.db):
                continue
            if not isinstance(t.this, exp.Identifier):
                raise UnsupportedSqlError(f"Table functions are not supported: {t.sql('tsql')}")
            meta = resolve_table(self.metadata, t, self.warnings)
            alias = (t.alias or t.name).lower()
            t.set("this", exp.to_identifier(meta.logical_name))
            t.set("db", None)
            t.set("catalog", None)
            t.set("alias", exp.TableAlias(this=exp.to_identifier(alias)))
            metas[meta.logical_name] = meta
        return metas

    @staticmethod
    def _schema(metas: dict[str, EntityMeta]) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for name, meta in metas.items():
            cols = out[name] = {}
            for a in meta.attributes.values():
                if not a.is_valid_for_read:
                    continue
                if a.attribute_type in LABELLED_TYPES:
                    cols[f"{a.logical_name}name"] = "VARCHAR"
                if a.attribute_type != "Virtual" and a.logical_name not in cols:
                    cols[a.logical_name] = _NUMERIC.get(a.attribute_type, "VARCHAR")
        return out

    @staticmethod
    def _friendly(message: str, metas: dict[str, EntityMeta]) -> str:
        m = re.search(r"Column '([^']+)' could not be resolved", message)
        if not m:
            return message
        name = m.group(1).split(".")[-1].strip('"[]')
        candidates = [a for meta in metas.values() for a in meta.attributes]
        hints = difflib.get_close_matches(name.lower(), candidates, n=3, cutoff=0.6)
        tables = ", ".join(sorted(metas))
        text = f"Unknown column '{name}' (searched {tables})."
        return text + (f" Did you mean: {', '.join(hints)}?" if hints else "")

    def _info(self, scope: Scope) -> _ScopeInfo:
        tables: dict[str, exp.Table] = {}
        metas: dict[str, EntityMeta] = {}
        select = scope.expression
        if isinstance(select, exp.Select):
            items = []
            from_ = select.args.get("from_")
            if from_ is not None:
                items.append(from_.this)
            items += [j.this for j in select.args.get("joins") or []]
            for item in items:
                alias = item.alias_or_name.lower() if isinstance(item, exp.Table) else None
                if alias and isinstance(scope.sources.get(alias), exp.Table):
                    tables[alias] = item
                    metas[alias] = self.metadata.get_entity(item.name)
        return _ScopeInfo(scope, tables, metas)

    @staticmethod
    def _owners(scopes: list[Scope], infos: dict[int, _ScopeInfo]) -> _Owners:
        owners: _Owners = {}
        for scope in scopes:
            for col in scope.columns:
                alias = col.table.lower()
                s: Scope | None = scope
                while s is not None and alias not in s.sources:
                    s = s.parent
                if s is None or alias not in infos[id(s)].tables:
                    continue
                owners[id(col)] = (col, id(s), alias)
                infos[id(s)].need.setdefault(alias, []).append(col)
        return owners

    def _labels_to_values(
        self,
        tree: exp.Expression,
        owners: _Owners,
        infos: dict[int, _ScopeInfo],
    ) -> None:
        """Option-set and boolean labels compared in local SQL become their numeric values."""
        for node in list(tree.find_all(*_COMPARE, exp.In)):
            cols = [c for c in (node.this, node.args.get("expression")) if c is not None]
            col = next((c for c in cols if isinstance(c, exp.Column) and id(c) in owners), None)
            if col is None:
                continue
            _, scope_id, alias = owners[id(col)]
            attr = infos[scope_id].metas[alias].attribute(col.name)
            if attr is None or attr.attribute_type not in OPTION_TYPES | {"Boolean"}:
                continue
            others = (
                node.expressions if isinstance(node, exp.In) else [c for c in cols if c is not col]
            )
            for other in others:
                if isinstance(other, exp.Literal) and other.is_string:
                    value = coerce(attr, other.this).value
                    other.replace(exp.Literal.number(int(value)))

    # --- per scope -----------------------------------------------------------------------

    def _plan_scope(self, info: _ScopeInfo, owners: _Owners, tree: exp.Expression) -> None:
        select = info.scope.expression
        assert isinstance(select, exp.Select)
        all_tables = all(
            isinstance(item, exp.Table) and item.alias_or_name.lower() in info.tables
            for item in _from_items(select)
        )
        correlated = any(
            col.table and col.table.lower() not in info.scope.sources for col in info.scope.columns
        )
        if all_tables and self.server_aggregates and not correlated:
            if self._aggregate_pushdown(info, select, owners):
                return
        if all_tables and len(info.tables) > 1 and self._joined_scan(info, select, tree):
            return
        self._table_scans(info, select, tree)

    def _translate(self, select: exp.Select) -> TranslatedQuery | None:
        from d365tool.sql.translator import translate

        try:
            return translate(select.sql("tsql"), self.metadata, page_size=self.page_size)
        except SqlTranslationError:
            return None

    def _pushable(self, info: _ScopeInfo, conj: exp.Expression, base: exp.Select) -> bool:
        if conj.find(exp.Select, exp.Subquery, exp.Exists, exp.Window, exp.AggFunc):
            return False
        cols = list(conj.find_all(exp.Column))
        if any(c.table.lower() not in info.tables for c in cols):
            return False
        return self._translate(base.copy().where(conj.copy())) is not None

    def _base(self, info: _ScopeInfo, select: exp.Select) -> exp.Select:
        """SELECT <root primary id> FROM <the scope's FROM and JOINs>."""
        root = next(iter(info.tables))
        pk = info.metas[root].primary_id_attribute
        base = exp.select(exp.column(pk, table=root))
        base.set("from_", select.args["from_"].copy())
        base.set("joins", [j.copy() for j in select.args.get("joins") or []])
        return base

    def _new_table(self) -> tuple[str, str]:
        n = next(self.counter)
        return f"__t{n}", f"__s{n}"

    def _aggregate_pushdown(self, info: _ScopeInfo, select: exp.Select, owners: _Owners) -> bool:
        group = select.args.get("group")
        parts: list[exp.Expression] = list(select.expressions)
        if select.args.get("having"):
            parts.append(select.args["having"])
        if select.args.get("order"):
            parts.append(select.args["order"])
        aggs = [a for p in parts for a in _own(p, exp.AggFunc, select)]
        if not group and not aggs:
            return False
        if any(_own(p, exp.Window, select) for p in parts):
            return False
        if any(not isinstance(a, _SERVER_AGGREGATES) or not _simple_aggregate(a) for a in aggs):
            return False
        keys = list(group.expressions) if group else []
        if any(not isinstance(k, exp.Column) or k.table.lower() not in info.tables for k in keys):
            return False
        # Columns of this scope read from outside it (correlated subqueries) need raw rows.
        scope_cols = {id(c) for c in info.scope.columns}
        if any(sid == id(info.scope) and id(c) not in scope_cols for c, sid, _ in owners.values()):
            return False

        base = self._base(info, select)
        where = select.args.get("where")
        if where is not None:
            conjuncts = list(_conjuncts(where.this))
            if not all(self._pushable(info, c, base) for c in conjuncts):
                return False
            base = base.where(where.this.copy())
        key_text = [k.sql("tsql") for k in keys]
        agg_text: list[str] = []
        for a in aggs:
            if a.sql("tsql") not in agg_text:
                agg_text.append(a.sql("tsql"))
        items = [exp.alias_(k.copy(), f"g{i}") for i, k in enumerate(keys)]
        uniq_aggs = [next(a for a in aggs if a.sql("tsql") == t) for t in agg_text]
        items += [exp.alias_(a.copy(), f"a{i}") for i, a in enumerate(uniq_aggs)]
        server = base.copy()
        server.set("expressions", items)
        if keys:
            server = server.group_by(*[k.copy() for k in keys])
        q = self._translate(server)
        if q is None or len(q.columns) != len(items):
            return False

        # Every remaining column reference must be a grouped column.
        for p in parts:
            for col in _own_columns(p, select):
                if col.find_ancestor(exp.AggFunc) is not None:
                    continue
                if col.table.lower() in info.tables and col.sql("tsql") not in key_text:
                    return False

        table, alias = self._new_table()
        names = [f"g{i}" for i in range(len(keys))] + [f"a{i}" for i in range(len(uniq_aggs))]
        self.scans.append(
            ServerScan(table, _describe(select), q, names, aggregate=bool(q.aggregate))
        )
        for p in parts:
            for a in list(_own(p, exp.AggFunc, select)):
                a.replace(exp.column(f"a{agg_text.index(a.sql('tsql'))}", table=alias))
            for col in list(_own_columns(p, select)):
                text = col.sql("tsql")
                if col.table.lower() in info.tables and text in key_text:
                    col.replace(exp.column(f"g{key_text.index(text)}", table=alias))
        select.set("from_", exp.From(this=exp.to_table(table).as_(alias)))
        select.set("joins", None)
        select.set("group", None)
        having = select.args.get("having")
        select.set("where", exp.Where(this=having.this) if having else None)
        select.set("having", None)
        return True

    def _split_where(
        self, info: _ScopeInfo, select: exp.Select, base: exp.Select, targets: set[str]
    ) -> tuple[list[exp.Expression], list[exp.Expression]]:
        where = select.args.get("where")
        if where is None:
            return [], []
        pushed, kept = [], []
        for conj in _conjuncts(where.this):
            cols = {c.table.lower() for c in conj.find_all(exp.Column)}
            if cols and cols <= targets and self._pushable(info, conj, base):
                pushed.append(conj)
            else:
                kept.append(conj)
        return pushed, kept

    def _items(
        self, info: _ScopeInfo, aliases: list[str], consumed: list[exp.Expression]
    ) -> list[tuple[str, str]]:
        """Attributes to read: those referenced outside what the server already evaluated."""
        done = {id(e) for e in consumed}
        out: list[tuple[str, str]] = []
        for a in aliases:
            for col in info.need.get(a, []):
                if (a, col.name) not in out and not _inside(col, done):
                    out.append((a, col.name))
        if not out:
            out = [(aliases[0], info.metas[aliases[0]].primary_id_attribute)]
        return out

    def _joined_scan(self, info: _ScopeInfo, select: exp.Select, tree: exp.Expression) -> bool:
        base = self._base(info, select)
        if self._translate(base) is None:
            return False
        pushed, kept = self._split_where(info, select, base, set(info.tables))
        ons = [j.args["on"] for j in select.args.get("joins") or [] if j.args.get("on")]
        cols = self._items(info, list(info.tables), pushed + ons)
        server = base.copy()
        server.set(
            "expressions",
            [exp.alias_(exp.column(a, table=t), f"{t}__{a}") for t, a in cols],
        )
        if pushed:
            server = server.where(exp.and_(*[c.copy() for c in pushed]))
        q = self._push_top(server, select, tree, kept) or self._translate(server)
        if q is None:
            return False
        table, alias = self._new_table()
        self.scans.append(ServerScan(table, _describe(select), q, [f"{t}__{a}" for t, a in cols]))
        for t in info.tables:
            self.renames[(id(info.scope), t)] = (alias, f"{t}__")
        select.set("from_", exp.From(this=exp.to_table(table).as_(alias)))
        select.set("joins", None)
        select.set("where", exp.Where(this=exp.and_(*kept, copy=False)) if kept else None)
        return True

    def _table_scans(self, info: _ScopeInfo, select: exp.Select, tree: exp.Expression) -> None:
        nullable = _nullable(select)
        kept_all: list[exp.Expression] | None = None
        where = select.args.get("where")
        pushed_any: list[exp.Expression] = []
        for alias, table in info.tables.items():
            base = exp.select(
                exp.column(info.metas[alias].primary_id_attribute, table=alias)
            ).from_(table.copy())
            pushed: list[exp.Expression] = []
            if alias not in nullable and where is not None:
                pushed, _ = self._split_where(info, select, base, {alias})
            cols = self._items(info, [alias], pushed)
            server = base.copy()
            server.set("expressions", [exp.alias_(exp.column(a, table=alias), a) for _, a in cols])
            if pushed:
                server = server.where(exp.and_(*[c.copy() for c in pushed]))
            pushed_any += pushed
            q = None
            if len(info.tables) == 1 and len(_from_items(select)) == 1:
                kept_all = [
                    c
                    for c in (_conjuncts(where.this) if where else [])
                    if not any(c is x for x in pushed)
                ]
                q = self._push_top(server, select, tree, kept_all)
            q = q or self._translate(server)
            if q is None:
                raise UnsupportedSqlError(f"Cannot read table '{table.name}' from the server")
            name, _ = self._new_table()
            self.scans.append(ServerScan(name, table.sql("tsql"), q, [a for _, a in cols]))
            table.replace(exp.to_table(name).as_(alias))
        if where is not None:
            kept = [c for c in _conjuncts(where.this) if not any(c is p for p in pushed_any)]
            select.set("where", exp.Where(this=exp.and_(*kept, copy=False)) if kept else None)

    def _push_top(
        self,
        server: exp.Select,
        select: exp.Select,
        tree: exp.Expression,
        kept: list[exp.Expression],
    ) -> TranslatedQuery | None:
        """Send TOP / ORDER BY to the server when the local step only computes columns."""
        if select is not tree or kept:
            return None
        if select.args.get("group") or select.args.get("having") or select.args.get("distinct"):
            return None
        if any(
            _own(p, exp.AggFunc, select) or _own(p, exp.Window, select) for p in select.expressions
        ):
            return None
        limit = select.args.get("limit")
        order = select.args.get("order")
        if limit is None and order is None:
            return None
        pushed = server.copy()
        if order is not None:
            terms = []
            for o in order.expressions:
                col = _order_column(o.this, select)
                if col is None:
                    return None
                term = o.copy()
                term.set("this", col.copy())
                terms.append(term)
            pushed.set("order", exp.Order(expressions=terms))
        if limit is not None:
            pushed.set("limit", limit.copy())
        return self._translate(pushed)

    def _validate(self, local_sql: str) -> None:
        con = connect()
        try:
            for scan in self.scans:
                create_table(con, scan.table, scan.columns)
            con.execute("EXPLAIN " + local_sql)
        except sqlite3.Error as e:
            raise UnsupportedSqlError(f"The local step cannot run in SQLite: {e}") from None
        finally:
            con.close()


def _inside(node: exp.Expression, ids: set[int]) -> bool:
    cur: exp.Expression | None = node
    while cur is not None:
        if id(cur) in ids:
            return True
        cur = cur.parent
    return False


def _conjuncts(e: exp.Expression) -> list[exp.Expression]:
    while isinstance(e, exp.Paren):
        e = e.this
    if isinstance(e, exp.And):
        return _conjuncts(e.this) + _conjuncts(e.expression)
    return [e]


def _from_items(select: exp.Select) -> list[exp.Expression]:
    from_ = select.args.get("from_")
    items = [from_.this] if from_ is not None else []
    return items + [j.this for j in select.args.get("joins") or []]


def _own(node: exp.Expression, kind: type | tuple[type, ...], select: exp.Select) -> list:
    """Nodes of `kind` under `node` that belong to `select` (not to a nested query)."""
    return [n for n in node.find_all(kind) if n.find_ancestor(exp.Select) is select]


def _own_columns(node: exp.Expression, select: exp.Select) -> list[exp.Column]:
    return _own(node, exp.Column, select)


def _simple_aggregate(agg: exp.Expression) -> bool:
    arg = agg.this
    if isinstance(arg, exp.Distinct):
        if not isinstance(agg, exp.Count) or len(arg.expressions) != 1:
            return False
        arg = arg.expressions[0]
    if isinstance(agg, exp.Count) and (isinstance(arg, exp.Star) or isinstance(arg, exp.Literal)):
        return True
    return isinstance(arg, exp.Column)


def _nullable(select: exp.Select) -> set[str]:
    """Aliases on the NULL-supplying side of an outer join."""
    from_ = select.args.get("from_")
    seen = [from_.this.alias_or_name.lower()] if from_ is not None else []
    out: set[str] = set()
    for j in select.args.get("joins") or []:
        alias = j.this.alias_or_name.lower()
        side = (j.args.get("side") or "").upper()
        if side == "LEFT":
            out.add(alias)
        elif side == "RIGHT":
            out.update(seen)
        elif side == "FULL":
            out.update(seen + [alias])
        seen.append(alias)
    return out


def _order_column(e: exp.Expression, select: exp.Select) -> exp.Column | None:
    if isinstance(e, exp.Column) and e.table:
        return e
    if isinstance(e, exp.Column):
        for p in select.expressions:
            if p.alias_or_name.lower() == e.name.lower():
                inner = p.this if isinstance(p, exp.Alias) else p
                return inner if isinstance(inner, exp.Column) and inner.table else None
    return None


def _describe(select: exp.Select) -> str:
    parts = []
    for item in _from_items(select):
        parts.append(item.sql("tsql"))
    return " JOIN ".join(parts)


def _output_names(tree: exp.Query) -> list[str | None] | None:
    """Output names as the user wrote them (qualify lower-cases identifiers)."""
    select = tree
    while isinstance(select, exp.SetOperation):
        select = select.this
    if not isinstance(select, exp.Select):
        return None
    names: list[str | None] = []
    for p in select.expressions:
        if isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star)):
            return None
        names.append(p.alias_or_name if isinstance(p, exp.Alias | exp.Column) else None)
    return names


_AUTO = re.compile(r"^_col_\d+$")


def _header(tree: exp.Query, names: list[str | None] | None) -> list[str]:
    select = tree
    while isinstance(select, exp.SetOperation):
        select = select.this
    assert isinstance(select, exp.Select)
    out: list[str] = []
    for i, p in enumerate(select.expressions):
        name = p.alias_or_name
        if names is not None and i < len(names) and names[i] and names[i].lower() == name.lower():
            name = names[i]  # type: ignore[assignment]
        elif _AUTO.match(name):
            inner = p.this if isinstance(p, exp.Alias) else p
            name = _auto_name(inner, i)
        out.append(name)
    return out


def _auto_name(e: exp.Expression, i: int) -> str:
    if isinstance(e, exp.Count):
        return "count"
    if isinstance(e, _SERVER_AGGREGATES) and isinstance(e.this, exp.Column):
        return f"{e.key}_{e.this.name}"
    return f"col{i + 1}"
