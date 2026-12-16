"""PostgreSQL (psycopg), MySQL / MariaDB (PyMySQL) and Oracle (python-oracledb, thin mode).

Same shape as the SQL Server connector: sources run a query; destinations insert, upsert
or truncate and insert, in batches, in one transaction that is rolled back on any error.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import islice
from typing import Any

from d365tool.config import ConfigError, get_data_connection, load_data_connections, resolve_secret
from d365tool.connectors.secrets import expand
from d365tool.connectors.sqlserver import _cell


class DbError(Exception):
    pass


LABELS = {"postgres": "PostgreSQL", "mysql": "MySQL", "oracle": "Oracle"}
EXTRAS = {"postgres": "postgres", "mysql": "mysql", "oracle": "oracle"}
DEFAULT_PORTS = {"postgres": 5432, "mysql": 3306, "oracle": 1521}
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def driver(kind: str) -> Any:
    """The DB-API module for a database type (DbError naming the extra when missing)."""
    try:
        if kind == "postgres":
            import psycopg

            return psycopg
        if kind == "mysql":
            import pymysql

            return pymysql
        if kind == "oracle":
            import oracledb

            return oracledb
    except ImportError as e:
        extra = EXTRAS[kind]
        raise DbError(
            f"{LABELS[kind]} needs the {extra} extra: uv sync --extra {extra} ({e})"
        ) from None
    raise DbError(f"unknown database type '{kind}'")


@dataclass
class Settings:
    kind: str
    host: str | None = None
    port: int | None = None
    database: str | None = None
    user: str | None = None
    password: str | None = None
    dsn: str | None = None
    timeout: int = 30


def settings(cfg: Any) -> Settings:
    """Connection settings from a job source / destination, filled in from the named data
    connection when `connection` names one."""
    kind = cfg.type
    ref = str(getattr(cfg, "connection", "") or "").strip()
    named = None
    if ref and _NAME.match(ref):
        try:
            conns = load_data_connections()
        except ConfigError:
            conns = {}
        if ref in conns:
            named = get_data_connection(ref)
            if named.kind.value != kind:
                raise DbError(f"data connection '{ref}' is {named.kind.value}, not {kind}")
    s = Settings(kind=kind)
    if named is not None:
        s.host, s.port, s.database = named.host, named.port, named.database
        s.user, s.password, s.dsn, s.timeout = (
            named.user,
            named.password,
            named.connection,
            named.timeout,
        )
    elif ref:
        s.dsn = ref
    for f in ("host", "port", "database", "user", "password"):
        v = getattr(cfg, f, None)
        if v:
            setattr(s, f, v)
    timeout = getattr(cfg, "timeout", 30)
    if named is None or timeout != 30:
        s.timeout = timeout
    return s


def connect(cfg: Any) -> Any:
    s = cfg if isinstance(cfg, Settings) else settings(cfg)
    mod = driver(s.kind)
    pwd = resolve_secret(s.password) if s.password else None
    dsn = expand(s.dsn) if s.dsn else None
    port = s.port or DEFAULT_PORTS[s.kind]
    try:
        if s.kind == "postgres":
            kw: dict[str, Any] = {"connect_timeout": s.timeout, "autocommit": False}
            if not dsn:
                kw.update(host=s.host, port=port, dbname=s.database)
            if s.user:
                kw["user"] = s.user
            if pwd is not None:
                kw["password"] = pwd
            return mod.connect(dsn or "", **kw)
        if s.kind == "mysql":
            return mod.connect(
                host=s.host,
                port=port,
                user=s.user,
                password=pwd or "",
                database=s.database,
                connect_timeout=s.timeout,
                autocommit=False,
                charset="utf8mb4",
            )
        dsn = dsn or f"{s.host}:{port}/{s.database or ''}"
        return mod.connect(user=s.user, password=pwd, dsn=dsn, tcp_connect_timeout=s.timeout)
    except mod.Error as e:
        raise DbError(f"{LABELS[s.kind]}: can't connect: {e}") from None


def test_connection(cfg: Any) -> str:
    """Connect and run SELECT 1; returns a short description."""
    s = cfg if isinstance(cfg, Settings) else settings(cfg)
    conn = connect(s)
    try:
        sql = "SELECT 1 FROM dual" if s.kind == "oracle" else "SELECT 1"
        read_query(conn, s.kind, sql, [])
        version = getattr(conn, "version", None) or getattr(conn, "server_version", None)
        info = getattr(conn, "get_server_info", None)
        if info:
            version = info()
    finally:
        conn.close()
    return f"{LABELS[s.kind]} connected" + (f" (server {version})" if version else "")


def read_query(
    conn: Any, kind: str, query: str, params: list[Any]
) -> tuple[list[str], list[dict[str, Any]]]:
    mod = driver(kind)
    cur = conn.cursor()
    try:
        if params:
            cur.execute(query, params)
        else:
            cur.execute(query)
        if cur.description is None:
            return [], []
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, (_value(v) for v in r), strict=True)) for r in cur.fetchall()]
        return cols, rows
    except mod.Error as e:
        raise DbError(f"query failed: {e}") from None
    finally:
        cur.close()


def _stream_cursor(conn: Any, kind: str, mod: Any, query: str) -> Any:
    """A cursor that leaves the result on the server and fetches as asked: a named
    (server-side) cursor on PostgreSQL, an unbuffered cursor on MySQL; Oracle and the
    rest fetch `arraysize` rows per round trip anyway."""
    plain = re.match(r"\s*(select|with)\b", query, re.I) is not None
    try:
        if kind == "postgres" and plain:
            return conn.cursor(name="d365tool_read")
        if kind == "mysql" and hasattr(mod, "cursors"):
            return conn.cursor(mod.cursors.SSCursor)
    except TypeError:
        pass
    return conn.cursor()


def iter_query(
    conn: Any, kind: str, query: str, params: list[Any], size: int = 5000
) -> Iterator[tuple[list[str], list[dict[str, Any]]]]:
    """Run a query and yield (columns, rows) `size` rows at a time; at least one batch."""
    mod = driver(kind)
    cur = _stream_cursor(conn, kind, mod, query)
    if hasattr(cur, "arraysize"):
        try:
            cur.arraysize = size
        except (AttributeError, TypeError):
            pass
    try:
        if params:
            cur.execute(query, params)
        else:
            cur.execute(query)
        if cur.description is None:
            yield [], []
            return
        cols = [d[0] for d in cur.description]
        fetch = getattr(cur, "fetchmany", None)
        first = True
        while True:
            got = fetch(size) if fetch is not None else (cur.fetchall() if first else [])
            if not got and not first:
                return
            first = False
            yield cols, [dict(zip(cols, (_value(v) for v in r), strict=True)) for r in got]
            if not got:
                return
    except mod.Error as e:
        raise DbError(f"query failed: {e}") from None
    finally:
        try:
            cur.close()
        except Exception:  # noqa: BLE001 - closing a broken cursor must not hide the error
            pass


def _value(v: Any) -> Any:
    if hasattr(v, "read") and callable(v.read):  # Oracle LOB
        v = v.read()
    if isinstance(v, memoryview):
        v = bytes(v)
    return _cell(v)


_SIMPLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
# Words that must be quoted when used as column names.
_RESERVED = {
    "all", "and", "as", "by", "check", "column", "date", "default", "desc", "distinct",
    "from", "group", "in", "index", "key", "level", "limit", "number", "or", "order",
    "select", "size", "table", "to", "user", "values", "where",
}  # fmt: skip


def quote_ident(kind: str, name: str) -> str:
    """Names that are plain identifiers stay unquoted, so each database applies its own
    case rules (Postgres folds to lower case, Oracle to upper); others are quoted."""
    if kind == "mysql":
        return "`" + name.replace("`", "``") + "`"
    if _SIMPLE.match(name) and name.lower() not in _RESERVED:
        return name
    return '"' + name.replace('"', '""') + '"'


def quote_table(kind: str, name: str) -> str:
    if any(c in name for c in '"`'):
        return name
    return ".".join(quote_ident(kind, p) for p in name.split("."))


def _marks(kind: str, n: int) -> list[str]:
    return [f":{i + 1}" for i in range(n)] if kind == "oracle" else ["%s"] * n


def insert_sql(kind: str, table: str, columns: list[str]) -> str:
    cols = ", ".join(quote_ident(kind, c) for c in columns)
    return (
        f"INSERT INTO {quote_table(kind, table)} ({cols}) "
        f"VALUES ({', '.join(_marks(kind, len(columns)))})"
    )


def upsert_sql(kind: str, table: str, columns: list[str], keys: list[str]) -> str:
    """One-row upsert run with executemany."""
    low = {k.lower() for k in keys}
    q = lambda c: quote_ident(kind, c)  # noqa: E731
    updates = [c for c in columns if c.lower() not in low]
    if kind == "postgres":
        sql = insert_sql(kind, table, columns)
        conflict = ", ".join(q(k) for k in keys)
        if not updates:
            return f"{sql} ON CONFLICT ({conflict}) DO NOTHING"
        sets = ", ".join(f"{q(c)} = EXCLUDED.{q(c)}" for c in updates)
        return f"{sql} ON CONFLICT ({conflict}) DO UPDATE SET {sets}"
    if kind == "mysql":
        sql = insert_sql(kind, table, columns)
        sets = ", ".join(f"{q(c)} = VALUES({q(c)})" for c in (updates or keys[:1]))
        return f"{sql} ON DUPLICATE KEY UPDATE {sets}"
    marks = _marks(kind, len(columns))
    src = ", ".join(f"{m} AS {q(c)}" for m, c in zip(marks, columns, strict=True))
    on = " AND ".join(f"t.{q(k)} = s.{q(k)}" for k in keys)
    cols = ", ".join(q(c) for c in columns)
    vals = ", ".join(f"s.{q(c)}" for c in columns)
    sql = f"MERGE INTO {quote_table(kind, table)} t USING (SELECT {src} FROM dual) s ON ({on})"
    if updates:
        sets = ", ".join(f"t.{q(c)} = s.{q(c)}" for c in updates)
        sql += f" WHEN MATCHED THEN UPDATE SET {sets}"
    return sql + f" WHEN NOT MATCHED THEN INSERT ({cols}) VALUES ({vals})"


def truncate_sql(kind: str, table: str) -> str:
    # TRUNCATE commits implicitly on MySQL and Oracle; DELETE keeps one transaction.
    if kind == "postgres":
        return f"TRUNCATE TABLE {quote_table(kind, table)}"
    return f"DELETE FROM {quote_table(kind, table)}"


def write_rows(
    conn: Any,
    kind: str,
    *,
    table: str,
    columns: list[str],
    rows: Iterable[Sequence[Any]],
    mode: str,
    keys: list[str],
    batch_size: int,
) -> int:
    """Write in one transaction (rolled back on any error); returns rows written. `rows`
    may be any iterable; it is sent `batch_size` rows at a time."""
    w = RowWriter(
        conn, kind, table=table, columns=columns, mode=mode, keys=keys, batch_size=batch_size
    )
    try:
        it = iter(rows)
        while batch := list(islice(it, max(1, batch_size))):
            w.write(batch)
        return w.commit()
    finally:
        w.close()


class RowWriter:
    """One transaction fed batch by batch: `write()` as often as needed, then `commit()`
    (any error rolls everything back). Memory holds one batch at a time; the database
    holds the uncommitted rows."""

    def __init__(
        self,
        conn: Any,
        kind: str,
        *,
        table: str,
        columns: list[str],
        mode: str,
        keys: list[str],
        batch_size: int,
    ):
        self.mod = driver(kind)
        self.conn = conn
        self.table = table
        self.batch_size = max(1, batch_size)
        self.sql = (
            upsert_sql(kind, table, columns, keys)
            if mode == "upsert"
            else insert_sql(kind, table, columns)
        )
        self.cur = conn.cursor()
        self.written = 0
        if mode == "truncate_insert":
            self._do(lambda: self.cur.execute(truncate_sql(kind, table)))

    def _do(self, fn: Any) -> None:
        try:
            fn()
        except self.mod.Error as e:
            self.conn.rollback()
            raise DbError(f"{self.table}: {e}; nothing written (rolled back)") from None

    def write(self, rows: Sequence[Sequence[Any]]) -> None:
        for start in range(0, len(rows), self.batch_size):
            part = [list(r) for r in rows[start : start + self.batch_size]]
            self._do(lambda part=part: self.cur.executemany(self.sql, part))
            self.written += len(part)

    def commit(self) -> int:
        self._do(self.conn.commit)
        return self.written

    def rollback(self) -> None:
        try:
            self.conn.rollback()
        except self.mod.Error:
            pass

    def close(self) -> None:
        try:
            self.cur.close()
        except self.mod.Error:
            pass


def placeholder_count(kind: str, query: str) -> int:
    """Placeholders in a query (outside quoted text), for validation."""
    text = re.sub(r"'(?:[^']|'')*'", "''", query)
    if kind == "oracle":
        return len(set(re.findall(r"(?<![:\w]):(\w+)", text)))
    return len(re.findall(r"%s", text))
