"""Reusable SQL query execution shared by the CLI, the MCP server and the UI.

- SELECT: translated to FetchXML; whatever the server cannot run is finished locally in an
  in-memory SQLite database. Aggregates that hit the server's 50,000 record limit are
  re-run as plain scans and aggregated locally.
- INSERT / UPDATE / DELETE: a read query plus a write plan through the write engine.
- TDS: read-only SQL sent as-is to the Dataverse SQL endpoint (optional `tds` extra).
- Finance & Operations / Business Central profiles: SELECT translated to OData query options
  (`connectors.odataquery`), with the same local SQLite step for the rest.
"""

from __future__ import annotations

import asyncio
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import sqlglot
from sqlglot import exp

from d365tool import fetchpaging
from d365tool.auth import build_token_provider
from d365tool.client import DataverseClient, DataverseError
from d365tool.config import ConfigError, Profile, ProfileKind
from d365tool.metadata.cache import MetadataCache
from d365tool.metadata.models import EntityMeta, MetadataProvider, UnknownEntityError
from d365tool.sql import (
    DmlStatement,
    OutputColumn,
    SqlParseError,
    SqlTranslationError,
    TranslatedQuery,
    UnsupportedSqlError,
    describe,
    fetchxml_entities,
    fetchxml_to_query,
    parse_dml,
    translate,
)
from d365tool.sql.dml import split_typed_refs
from d365tool.sql.local import table_names as _query_tables
from d365tool.sql.localdb import connect, create_table, sqlite_value
from d365tool.store import open_store

LOCAL_WARN_ROWS = 50_000
DEFAULT_MAX_LOCAL_ROWS = 1_000_000
AGGREGATE_LIMIT = 50_000


class LocalRowLimitError(SqlTranslationError):
    """More rows would be pulled to the client than `max_local_rows` allows."""


class TdsUnavailableError(RuntimeError):
    """pyodbc or a SQL Server ODBC driver is missing."""


@dataclass
class QueryResult:
    columns: list[OutputColumn]
    rows: list[list[Any]]
    warnings: list[str] = field(default_factory=list)
    fetchxml: str = ""
    odata: str | None = None
    truncated: bool = False
    query: TranslatedQuery | None = None
    backend: str = "fetchxml"
    rows_fetched: int = 0  # rows read from the server (scans), before local evaluation
    fallback: bool = False  # the aggregate limit forced local aggregation

    @property
    def header(self) -> list[str]:
        return [c.name for c in self.columns]


@dataclass
class QueryProgress:
    """A live view of a running query, for callers that show progress or stop it early.

    `rows` fills page by page when the server returns the final rows; when a local step
    runs afterwards (`local`), only `fetched` moves until the query finishes."""

    columns: list[OutputColumn] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    fetched: int = 0
    local: bool = False


def make_client(profile: Profile) -> DataverseClient:
    if profile.kind != ProfileKind.DATAVERSE:
        raise ConfigError(
            f"this is a {profile.kind_label} profile; this feature works with Dataverse "
            "profiles only (F&O / Business Central support: d365 query, meta, export and "
            "job sources / destinations)"
        )
    return DataverseClient(profile, token_provider=build_token_provider(profile))


def parse_sql(sql: str) -> exp.Expression:
    try:
        return sqlglot.parse_one(sql, read="tsql")
    except sqlglot.errors.ParseError as e:
        raise SqlParseError(f"SQL parse error: {e}") from e


def table_names(sql: str) -> list[str]:
    """Dataverse tables a statement reads or writes (CTE names excluded)."""
    return _query_tables(parse_sql(sql))


async def load_metadata(cache: MetadataCache, names: list[str]) -> None:
    """Load each table's metadata; names that are entity set names are mapped to logical names."""
    missing = []
    for n in names:
        try:
            await cache.get(n)
        except UnknownEntityError:
            missing.append(n)
    if missing:
        by_set = {s.lower(): logical for logical, s, _ in await cache.list_entities()}
        for n in missing:
            if n not in by_set:
                raise UnknownEntityError(f"No entity '{n}'.")
            await cache.get(by_set[n])


def is_aggregate_limit(e: BaseException) -> bool:
    """Dataverse error 0x8004e023: an aggregate query read more than 50,000 records."""
    if not isinstance(e, DataverseError):
        return False
    text = f"{e.code or ''} {e.message}".lower()
    return (
        "8004e023" in text
        or "aggregatequeryrecordlimit" in text
        or "maximum record limit of 50000" in text
    )


def _uses_server_aggregates(q: TranslatedQuery) -> bool:
    if q.local_remainder is None:
        return q.aggregate
    return any(s.aggregate for s in q.local_remainder.scans)


def _require_query(sql: str) -> None:
    tree = parse_sql(sql)
    if not isinstance(tree, exp.Query):
        raise UnsupportedSqlError(
            f"Only SELECT runs here, not {tree.key.upper()}; data changes go through "
            "`d365 query ... --execute` (dry run by default)"
        )


async def explain_query(
    name: str,
    profile: Profile,
    sql: str,
    *,
    page_size: int | None = None,
    client_factory: Any = None,
) -> str:
    if profile.kind != ProfileKind.DATAVERSE:
        return await explain_odata_query(name, profile, sql)
    make = client_factory or make_client
    with open_store(name) as store:
        async with make(profile) as client:
            cache = MetadataCache(client, store)
            await load_metadata(cache, table_names(sql))
            provider = cache.provider()
            parsed = parse_sql(sql)
            if isinstance(parsed, exp.Insert | exp.Update | exp.Delete):
                stmt = parse_dml(sql, provider)
                q = translate(stmt.read_sql, provider, page_size=page_size, allow_local=True)
                return _describe_dml(stmt) + "\n\n" + describe(q)
            return describe(translate(sql, provider, page_size=page_size, allow_local=True))


def _describe_dml(stmt: DmlStatement) -> str:
    return "\n".join(
        [
            f"Write: {stmt.action} {stmt.entity} (dry run unless --execute)",
            f"Rows from: {stmt.read_sql}",
            f"Columns: {', '.join(stmt.columns)}",
        ]
    )


async def run_query(
    name: str,
    profile: Profile,
    sql: str,
    *,
    page_size: int | None = None,
    max_rows: int | None = None,
    max_local_rows: int | None = DEFAULT_MAX_LOCAL_ROWS,
    client_factory: Any = None,
    progress: QueryProgress | None = None,
) -> QueryResult:
    """Translate and run a SELECT; stops after `max_rows` rows (sets `truncated`) when given.

    `max_local_rows` caps the rows pulled from the server for local evaluation (None: no cap).
    `progress`, when given, is updated after every page; cancelling the awaiting task stops
    further requests (the run is recorded as cancelled).
    """
    if profile.kind != ProfileKind.DATAVERSE:
        return await run_odata_query(
            name, profile, sql, max_rows=max_rows, max_local_rows=max_local_rows
        )
    _require_query(sql)
    make = client_factory or make_client
    with open_store(name) as store:
        async with make(profile) as client:
            cache = MetadataCache(client, store)
            await load_metadata(cache, table_names(sql))
            provider = cache.provider()
            q = translate(sql, provider, page_size=page_size, allow_local=True)
            run_id = store.start_run("query", q.entity or "(local)")
            try:
                result = await execute_translated(
                    client,
                    provider,
                    sql,
                    q,
                    page_size=page_size,
                    max_rows=max_rows,
                    max_local_rows=max_local_rows,
                    progress=progress,
                )
            except BaseException as e:
                if isinstance(e, asyncio.CancelledError):
                    got = progress.fetched if progress else 0
                    store.finish_run(run_id, "cancelled", rows_read=got, detail=sql[:500])
                else:
                    store.finish_run(run_id, "failed", rows_read=0, detail=str(e)[:500])
                raise
            store.finish_run(run_id, "ok", rows_read=len(result.rows), detail=sql[:500])
            return result


async def execute_translated(
    client: DataverseClient,
    provider: MetadataProvider,
    sql: str,
    q: TranslatedQuery,
    *,
    page_size: int | None = None,
    max_rows: int | None = None,
    max_local_rows: int | None = DEFAULT_MAX_LOCAL_ROWS,
    progress: QueryProgress | None = None,
) -> QueryResult:
    """Run a translated query, falling back to local aggregation on the aggregate limit."""
    warnings = list(q.warnings)
    fallback = False
    try:
        rows, truncated, fetched = await _run(
            client, q, max_rows, max_local_rows, warnings, progress, provider
        )
    except DataverseError as e:
        if not (is_aggregate_limit(e) and _uses_server_aggregates(q)):
            raise
        q = translate(sql, provider, page_size=page_size, server_aggregates=False)
        warnings = list(q.warnings) + [
            f"The server refused to aggregate more than {AGGREGATE_LIMIT:,} records; "
            "fetched the rows with paging and aggregated them locally"
        ]
        fallback = True
        if progress is not None:
            progress.rows.clear()
            progress.fetched = 0
        rows, truncated, fetched = await _run(
            client, q, max_rows, max_local_rows, warnings, progress, provider
        )
    return QueryResult(
        columns=q.columns,
        rows=rows,
        warnings=warnings,
        fetchxml=q.fetchxml,
        odata=q.odata,
        truncated=truncated,
        query=q,
        backend=q.backend,
        rows_fetched=fetched,
        fallback=fallback,
    )


async def _run(
    client: DataverseClient,
    q: TranslatedQuery,
    max_rows: int | None,
    max_local_rows: int | None,
    warnings: list[str],
    progress: QueryProgress | None = None,
    provider: MetadataProvider | None = None,
) -> tuple[list[list[Any]], bool, int]:
    if q.local_remainder is None:
        plan = _paging_plan(provider, q.fetchxml, q.top)
        if plan is not None:
            warnings.append(plan.warning[0].upper() + plan.warning[1:])
            return await _sorted_server_rows(client, q, plan, max_rows, max_local_rows, progress)
        rows, truncated = await _server_rows(client, q, max_rows, progress)
        return rows, truncated, len(rows)
    return await _local_rows(client, q, max_rows, max_local_rows, warnings, progress, provider)


def _paging_plan(
    provider: MetadataProvider | None, fetchxml: str, top: int | None
) -> fetchpaging.PagingPlan | None:
    """The cookie-pageable form of a query sorted on a linked table (None: read as is)."""
    if provider is None:
        return None

    def lookup(name: str) -> EntityMeta | None:
        try:
            return provider.get_entity(name)
        except (UnknownEntityError, KeyError):
            return None

    return fetchpaging.plan_paging(fetchxml, lookup, top)


def _local_cap(fetched: int, max_local_rows: int | None, source: str) -> None:
    if max_local_rows is not None and fetched > max_local_rows:
        raise LocalRowLimitError(
            f"More than {max_local_rows:,} rows would be read for local evaluation "
            f"({source}). Add filters the server can apply, or raise the limit with "
            "--max-local-rows."
        )


async def _sorted_server_rows(
    client: DataverseClient,
    q: TranslatedQuery,
    plan: fetchpaging.PagingPlan,
    max_rows: int | None,
    max_local_rows: int | None,
    progress: QueryProgress | None = None,
) -> tuple[list[list[Any]], bool, int]:
    """Read every row with cookie paging, then apply DISTINCT, sort and apply TOP locally."""
    if progress is not None:
        progress.local = True
        progress.columns = list(q.columns)
    held: list[tuple[list[Any], list[Any]]] = []
    seen = fetchpaging.SeenRows() if plan.distinct else None
    fetched = 0
    async for page in client.fetchxml(q.entity_set, plan.fetchxml):
        for rec in page:
            pair = (plan.values(rec), [rec.get(c.fetch_key) for c in q.columns])
            if seen is None or seen.first(pair[0] + pair[1]):
                held.append(pair)
        fetched += len(page)
        _local_cap(fetched, max_local_rows, f"sorting {q.entity} on a linked table")
        if progress is not None:
            progress.fetched = fetched
    fetchpaging.sort_rows(held, plan.sort)
    rows = [r for _, r in held[: plan.top]]
    truncated = max_rows is not None and len(rows) > max_rows
    if truncated:
        del rows[max_rows:]
    if progress is not None:
        progress.rows[:] = rows
        rows = progress.rows
    return rows, truncated, fetched


async def _server_rows(
    client: DataverseClient,
    q: TranslatedQuery,
    max_rows: int | None,
    progress: QueryProgress | None = None,
) -> tuple[list[list[Any]], bool]:
    limit = q.top
    if max_rows is not None:
        limit = max_rows if limit is None else min(limit, max_rows)
    rows: list[list[Any]] = progress.rows if progress is not None else []
    if progress is not None:
        progress.columns = list(q.columns)
    truncated = False
    async for page in client.fetchxml(q.entity_set, q.fetchxml):
        for rec in page:
            if limit is not None and len(rows) >= limit:
                truncated = q.top is None or limit < q.top
                break
            rows.append([rec.get(c.fetch_key) for c in q.columns])
        if progress is not None:
            progress.fetched = len(rows)
        if truncated or (q.top is not None and len(rows) >= q.top):
            break
    return rows, truncated


async def _local_rows(
    client: DataverseClient,
    q: TranslatedQuery,
    max_rows: int | None,
    max_local_rows: int | None,
    warnings: list[str],
    progress: QueryProgress | None = None,
    provider: MetadataProvider | None = None,
) -> tuple[list[list[Any]], bool, int]:
    lr = q.local_remainder
    assert lr is not None
    if progress is not None:
        progress.local = True
        progress.columns = list(q.columns)
    con = connect()
    fetched = 0
    warned = False
    try:
        for scan in lr.scans:
            create_table(con, scan.table, scan.columns)
            marks = ", ".join("?" for _ in scan.columns)
            insert = f'INSERT INTO "{scan.table}" VALUES ({marks})'
            sq = scan.query
            plan = _paging_plan(provider, sq.fetchxml, sq.top)
            if plan is not None:
                warnings.append(f"Scan of {scan.source}: {plan.warning}")
            held: list[tuple[list[Any], list[Any]]] = []
            seen = fetchpaging.SeenRows() if plan is not None and plan.distinct else None
            taken = 0
            async for page in client.fetchxml(
                sq.entity_set, plan.fetchxml if plan else sq.fetchxml
            ):
                if sq.top is not None and plan is None:
                    page = page[: max(sq.top - taken, 0)]
                taken += len(page)
                fetched += len(page)
                if progress is not None:
                    progress.fetched = fetched
                _local_cap(fetched, max_local_rows, f"scan of {scan.source}")
                if fetched > LOCAL_WARN_ROWS and not warned:
                    warned = True
                    warnings.append(
                        f"Read more than {LOCAL_WARN_ROWS:,} rows to evaluate the query locally; "
                        "filters the server can apply would make it faster"
                    )
                values = ([sqlite_value(rec.get(c.fetch_key)) for c in sq.columns] for rec in page)
                if plan is not None:
                    for pair in zip((plan.values(rec) for rec in page), values, strict=True):
                        if seen is None or seen.first(pair[0] + pair[1]):
                            held.append(pair)
                    continue
                con.executemany(insert, values)
                if sq.top is not None and taken >= sq.top:
                    break
            if plan is not None:
                fetchpaging.sort_rows(held, plan.sort)
                con.executemany(insert, (r for _, r in held[: plan.top]))
        try:
            cur = con.execute(lr.sql)
            if max_rows is None:
                rows = [list(r) for r in cur.fetchall()]
                truncated = False
            else:
                rows = [list(r) for r in cur.fetchmany(max_rows + 1)]
                truncated = len(rows) > max_rows
                rows = rows[:max_rows]
        except Exception as e:  # sqlite3.Error or a T-SQL helper raising ValueError
            raise UnsupportedSqlError(f"Local evaluation failed: {e}") from None
    finally:
        con.close()
    return rows, truncated, fetched


# --- Finance & Operations / Business Central (OData) ------------------------------------


def odata_client(profile: Profile, **kw: Any) -> Any:
    from d365tool.connectors.odata import open_client

    return open_client(profile, **kw)


async def plan_odata(cache: Any, sql: str, kind: ProfileKind) -> Any:
    """Load the metadata of every table the SQL reads and plan the OData requests."""
    from d365tool.connectors.odataquery import parse_select, plan_query, query_tables

    tree = parse_select(sql)
    entities = {}
    for t in query_tables(tree):
        entities[t.lower()] = await cache.get(t)
    return plan_query(sql, entities, kind)


async def run_odata_plan(
    client: Any,
    plan: Any,
    *,
    max_rows: int | None = None,
    max_local_rows: int | None = DEFAULT_MAX_LOCAL_ROWS,
) -> tuple[list[str], list[list[Any]], bool, int]:
    """(header, rows, truncated, rows read from the server) for an `ODataPlan`."""
    if not plan.is_local:
        scan = plan.scans[0]
        limit = scan.top
        if max_rows is not None:
            limit = max_rows if limit is None else min(limit, max_rows)
        rows: list[list[Any]] = []
        truncated = False
        async for page in client.iter_pages(scan.entity.name, scan.params()):
            for rec in page:
                if limit is not None and len(rows) >= limit:
                    truncated = scan.top is None or limit < scan.top
                    break
                rows.append([rec.get(p) for _, p in plan.output])
            if truncated or (limit is not None and len(rows) >= limit):
                break
        return [n for n, _ in plan.output], rows, truncated, len(rows)
    con = connect()
    fetched = 0
    try:
        for scan in plan.scans:
            cols = scan.columns()
            create_table(con, scan.table, cols)
            insert = f'INSERT INTO "{scan.table}" VALUES ({", ".join("?" for _ in cols)})'
            async for page in client.iter_pages(scan.entity.name, scan.params()):
                fetched += len(page)
                if max_local_rows is not None and fetched > max_local_rows:
                    raise LocalRowLimitError(
                        f"More than {max_local_rows:,} rows would be read for local evaluation "
                        f"(scan of {scan.entity.name}). Add filters the server can apply, or "
                        "raise the limit with --max-local-rows."
                    )
                con.executemany(insert, ([sqlite_value(r.get(c)) for c in cols] for r in page))
        try:
            cur = con.execute(plan.local_sql)
            header = [d[0] for d in cur.description or []]
            if max_rows is None:
                data = [list(r) for r in cur.fetchall()]
                truncated = False
            else:
                data = [list(r) for r in cur.fetchmany(max_rows + 1)]
                truncated = len(data) > max_rows
                data = data[:max_rows]
        except Exception as e:
            raise UnsupportedSqlError(f"Local evaluation failed: {e}") from None
    finally:
        con.close()
    return header, data, truncated, fetched


async def run_odata_query(
    name: str,
    profile: Profile,
    sql: str,
    *,
    max_rows: int | None = None,
    max_local_rows: int | None = DEFAULT_MAX_LOCAL_ROWS,
    client: Any = None,
) -> QueryResult:
    """Run a SELECT against an F&O or Business Central profile."""
    from d365tool.metadata.odata import ODataMetadataCache

    owned = client is None
    client = client or odata_client(profile)
    try:
        with open_store(name) as store:
            cache = ODataMetadataCache(client, store)
            plan = await plan_odata(cache, sql, profile.kind)
            run_id = store.start_run("query", plan.scans[0].entity.name)
            try:
                header, rows, truncated, fetched = await run_odata_plan(
                    client, plan, max_rows=max_rows, max_local_rows=max_local_rows
                )
            except BaseException as e:
                store.finish_run(run_id, "failed", rows_read=0, detail=str(e)[:500])
                raise
            store.finish_run(run_id, "ok", rows_read=len(rows), detail=sql[:500])
    finally:
        if owned:
            await client.aclose()
    types = {}
    if not plan.is_local:
        types = {p.name: p.type for p in plan.scans[0].entity.properties}
    by_name = dict(plan.output)
    columns = [
        OutputColumn(
            name=h,
            entity=plan.scans[0].entity.name,
            entity_alias=None,
            attribute=by_name.get(h),
            attribute_type=types.get(by_name.get(h, "")),
            fetch_key=by_name.get(h, h),
        )
        for h in header
    ]
    return QueryResult(
        columns=columns,
        rows=rows,
        warnings=list(plan.warnings),
        fetchxml="",
        odata=_odata_urls(client, plan),
        truncated=truncated,
        backend=profile.kind.value,
        rows_fetched=fetched,
    )


def _odata_urls(client: Any, plan: Any) -> str:
    return "\n".join(client.set_url(s.entity.name, s.params()) for s in plan.scans)


async def explain_odata_query(name: str, profile: Profile, sql: str, *, client: Any = None) -> str:
    """The OData request(s) a SELECT becomes, and its local SQLite step if any."""
    from d365tool.connectors.odataquery import describe_plan
    from d365tool.metadata.odata import ODataMetadataCache

    owned = client is None
    client = client or odata_client(profile)
    try:
        with open_store(name) as store:
            plan = await plan_odata(ODataMetadataCache(client, store), sql, profile.kind)
            for s in plan.scans:
                await client.entity_path(s.entity.name)
            text = describe_plan(plan, lambda s: client.set_url(s.entity.name, s.params()))
    finally:
        if owned:
            await client.aclose()
    head = f"Back end: {profile.kind_label} OData"
    warn = "".join(f"\nWarning: {w}" for w in plan.warnings)
    return f"{head}\n{text}{warn}"


# --- FetchXML input ----------------------------------------------------------------------


async def fetchxml_sql(
    name: str, profile: Profile, xml: str, *, client_factory: Any = None
) -> tuple[str, int | None]:
    """T-SQL for a FetchXML query (and its page size), using the profile's metadata."""
    make = client_factory or make_client
    with open_store(name) as store:
        async with make(profile) as client:
            cache = MetadataCache(client, store)
            await load_metadata(cache, fetchxml_entities(xml))
            r = fetchxml_to_query(xml, cache.provider())
            return r.sql, r.page_size


# --- DML -------------------------------------------------------------------------------


@dataclass
class DmlResult:
    statement: DmlStatement
    plan: Any  # d365tool.write.WritePlan
    read: QueryResult
    warnings: list[str] = field(default_factory=list)


def _dml_rows(stmt: DmlStatement, read: QueryResult) -> list[dict[str, Any]]:
    width = len(stmt.columns)
    if read.rows and len(read.rows[0]) != width:
        raise SqlTranslationError(
            f"The rows to write have {len(read.rows[0])} columns; expected {width} "
            f"({', '.join(stmt.columns)})"
        )
    return [dict(zip(stmt.columns, r, strict=True)) for r in read.rows]


def single_target_refs(
    stmt: DmlStatement,
    read_columns: list[OutputColumn],
    provider: MetadataProvider,
    rows: list[dict[str, Any]],
) -> None:
    """Values written to a lookup with several targets from a lookup with one target (e.g.
    INSERT INTO contact (parentcustomerid) SELECT parentaccountid ...) get that target, as
    '<entity>:<guid>', in place."""
    for col, read in zip(stmt.columns, read_columns, strict=False):
        allowed = stmt.typed_refs.get(col)
        if not allowed or not read.attribute or not read.entity:
            continue
        try:
            attr = provider.get_entity(read.entity).attribute(read.attribute)
        except (UnknownEntityError, KeyError):
            continue
        if attr is None or not attr.is_lookup or len(attr.targets) != 1:
            continue
        target = attr.targets[0].lower()
        if target not in allowed:
            continue
        for r in rows:
            v = r.get(col)
            if isinstance(v, str) and v.strip() and ":" not in v:
                r[col] = f"{target}:{v}"


async def plan_dml(
    name: str,
    profile: Profile,
    sql: str,
    *,
    max_local_rows: int | None = DEFAULT_MAX_LOCAL_ROWS,
    batch_size: int | None = None,
    client_factory: Any = None,
) -> DmlResult:
    """Run the read part of an INSERT / UPDATE / DELETE and make a write plan (dry run)."""
    from d365tool.write import Action, MatchSpec, WriteOptions, WriteSpec, plan_write

    make = client_factory or make_client
    with open_store(name) as store:
        async with make(profile) as client:
            cache = MetadataCache(client, store)
            await load_metadata(cache, table_names(sql))
            provider = cache.provider()
            stmt = parse_dml(sql, provider)
            await load_metadata(cache, table_names(stmt.read_sql))
            provider = cache.provider()
            q = translate(stmt.read_sql, provider, allow_local=True)
            read = await execute_translated(
                client, provider, stmt.read_sql, q, max_local_rows=max_local_rows
            )
            rows = _dml_rows(stmt, read)
            single_target_refs(stmt, read.columns, provider, rows)
            columns, fields = split_typed_refs(stmt, rows)
            action = Action(stmt.action)
            options: dict[str, Any] = {"empty_as_null": action == Action.UPDATE}
            if batch_size:
                options["batch_size"] = batch_size
            spec = WriteSpec(
                entity=stmt.entity,
                action=action,
                match=MatchSpec()
                if action == Action.CREATE
                else MatchSpec(primary_key=stmt.primary_id),
                options=WriteOptions(**options),
                fields=fields,
                job="sql",
            )
            plan = await plan_write(
                rows, spec, store=store, profile_name=name, client=client, columns=columns
            )
            return DmlResult(stmt, plan, read, stmt.warnings + read.warnings)


async def execute_dml(
    name: str,
    profile: Profile,
    plan_id: str,
    *,
    log_root: Path | None = None,
    on_progress: Any = None,
    client_factory: Any = None,
) -> Any:
    """Run a plan made by `plan_dml` (refused on read-only profiles by the write engine)."""
    from d365tool.write import execute_plan

    make = client_factory or make_client
    with open_store(name) as store:
        async with make(profile) as client:
            return await execute_plan(
                plan_id,
                client=client,
                store=store,
                profile_name=name,
                profile=profile,
                log_root=log_root,
                on_progress=on_progress,
            )


# --- TDS endpoint ------------------------------------------------------------------------

SQL_COPT_SS_ACCESS_TOKEN = 1256
TDS_PORT = 5558
_DRIVERS = ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server")


def _import_pyodbc() -> Any:
    try:
        import pyodbc
    except (ImportError, OSError) as e:
        raise TdsUnavailableError(
            "The TDS endpoint needs pyodbc and an ODBC driver manager: install the extra "
            "(pip install 'd365-data-tool[tds]') and Microsoft's 'ODBC Driver 18 for SQL "
            f"Server' (on macOS/Linux also unixODBC). Details: {e}"
        ) from None
    return pyodbc


def tds_connection_string(profile: Profile, driver: str) -> str:
    host = urlparse(profile.url).hostname or profile.url
    return (
        f"Driver={{{driver}}};Server=tcp:{host},{TDS_PORT};"
        "Encrypt=yes;TrustServerCertificate=no;Connection Timeout=30"
    )


def token_struct(token: str) -> bytes:
    """The access token in the layout SQL_COPT_SS_ACCESS_TOKEN expects."""
    raw = token.encode("utf-16-le")
    return struct.pack(f"<I{len(raw)}s", len(raw), raw)


def _check_read_only(sql: str) -> None:
    tree = parse_sql(sql)
    if not isinstance(tree, exp.Query) or tree.find(exp.Into):
        raise UnsupportedSqlError("The TDS endpoint is read-only: send a SELECT statement")


async def run_tds(
    profile: Profile,
    sql: str,
    *,
    max_rows: int | None = None,
    token_provider: Any = None,
) -> QueryResult:
    """Run read-only SQL as-is on the Dataverse TDS (SQL) endpoint."""
    _check_read_only(sql)
    pyodbc = _import_pyodbc()
    installed = set(pyodbc.drivers())
    driver = next((d for d in _DRIVERS if d in installed), None)
    if driver is None:
        driver = next((d for d in sorted(installed) if "SQL Server" in d), None)
    if driver is None:
        raise TdsUnavailableError(
            "No SQL Server ODBC driver found. Install Microsoft's 'ODBC Driver 18 for SQL "
            "Server' to use --tds."
        )
    tokens = token_provider or build_token_provider(profile)
    try:
        token = await tokens.get_token()
    finally:
        if token_provider is None:
            close = getattr(tokens, "close", None)
            if close:
                await close()

    def work() -> tuple[list[str], list[list[Any]], bool]:
        conn = pyodbc.connect(
            tds_connection_string(profile, driver),
            attrs_before={SQL_COPT_SS_ACCESS_TOKEN: token_struct(token)},
        )
        try:
            cur = conn.cursor()
            cur.execute(sql)
            header = [d[0] for d in cur.description or []]
            if max_rows is None:
                data = [list(r) for r in cur.fetchall()]
                return header, data, False
            data = [list(r) for r in cur.fetchmany(max_rows + 1)]
            return header, data[:max_rows], len(data) > max_rows
        finally:
            conn.close()

    try:
        header, rows, truncated = await asyncio.to_thread(work)
    except pyodbc.Error as e:
        raise SqlTranslationError(f"TDS endpoint error: {e}") from None
    columns = [
        OutputColumn(
            name=h, entity="", entity_alias=None, attribute=None, attribute_type=None, fetch_key=h
        )
        for h in header
    ]
    return QueryResult(columns=columns, rows=rows, truncated=truncated, backend="tds")
