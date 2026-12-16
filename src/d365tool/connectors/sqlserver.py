"""SQL Server / Azure SQL over ODBC (needs the optional `tds` extra, pyodbc, and an ODBC
driver). Sources run a query; destinations insert, MERGE-upsert or truncate and insert."""

from __future__ import annotations

import asyncio
import re
import struct
import uuid
from collections.abc import Iterable, Iterator, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from itertools import islice
from types import SimpleNamespace
from typing import Any

from d365tool.config import Profile, get_data_connection, resolve_secret
from d365tool.connectors.secrets import expand

SQL_SCOPE = "https://database.windows.net/.default"
# pyodbc pre-connect attribute that carries an access token (msodbcsql).
SQL_COPT_SS_ACCESS_TOKEN = 1256


class SqlServerError(Exception):
    pass


def _pyodbc() -> Any:
    try:
        import pyodbc
    except ImportError as e:
        raise SqlServerError(
            "SQL Server needs pyodbc and an ODBC driver: install the 'tds' extra "
            f"(pip install 'd365-data-tool[tds]') and the Microsoft ODBC Driver ({e})"
        ) from None
    return pyodbc


def _odbc_value(v: str) -> str:
    return "{" + v.replace("}", "}}") + "}" if any(c in v for c in ";{}= ") else v


_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
ODBC_HINT = (
    "Install the Microsoft ODBC Driver 18 for SQL Server "
    "(https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server) "
    "and the 'tds' extra."
)


def effective(cfg: Any) -> Any:
    """The settings to connect with: when `connection` is the name of a saved data
    connection (connections.yaml) rather than an ODBC string, its fields fill in."""
    ref = str(getattr(cfg, "connection", "") or "").strip()
    if "=" in ref or not _NAME.match(ref):
        return cfg
    dc = get_data_connection(ref)
    if dc.kind != "sqlserver":
        raise SqlServerError(f"data connection '{ref}' is not a SQL Server connection")
    auth = getattr(cfg, "auth", "connection_string")
    return SimpleNamespace(
        connection=dc.connection,
        auth=dc.auth if auth == "connection_string" else auth,
        user=getattr(cfg, "user", None) or dc.user,
        password=getattr(cfg, "password", None) or dc.password,
        timeout=getattr(cfg, "timeout", 30) if getattr(cfg, "timeout", 30) != 30 else dc.timeout,
    )


def connection_string(cfg: Any) -> str:
    """The configured connection string with secrets expanded and SQL credentials added."""
    cfg = effective(cfg)
    cs = expand(cfg.connection).strip().rstrip(";")
    if cfg.auth == "sql":
        pwd = resolve_secret(cfg.password)
        cs += f";UID={_odbc_value(cfg.user)};PWD={_odbc_value(pwd)}"
    return cs


def token_struct(token: str) -> bytes:
    """An access token in the layout the ODBC driver expects (length-prefixed UTF-16-LE)."""
    raw = token.encode("utf-16-le")
    return struct.pack(f"<I{len(raw)}s", len(raw), raw)


async def entra_token(profile: Profile) -> str:
    """A token for Azure SQL from the profile's own sign-in."""
    from d365tool.auth import build_credential

    cred = build_credential(profile)
    tok = await asyncio.to_thread(cred.get_token, SQL_SCOPE)
    return str(tok.token)


def connect(cfg: Any, token: str | None = None) -> Any:
    odbc = _pyodbc()
    cfg = effective(cfg)
    kw: dict[str, Any] = {"timeout": cfg.timeout, "autocommit": False}
    if token:
        kw["attrs_before"] = {SQL_COPT_SS_ACCESS_TOKEN: token_struct(token)}
    try:
        return odbc.connect(connection_string(cfg), **kw)
    except odbc.Error as e:
        msg = str(e)
        if "IM002" in msg or "IM003" in msg or "01000" in msg and "Can't open lib" in msg:
            msg += f". {ODBC_HINT}"
        raise SqlServerError(f"can't connect: {msg}") from None


def test_connection(cfg: Any, token: str | None = None) -> str:
    """Connect and run `SELECT 1`; returns a short description of the server."""
    conn = connect(cfg, token)
    try:
        cols, rows = read_query(conn, "SELECT 1 AS ok, @@VERSION AS version", [])
    finally:
        conn.close()
    version = str(rows[0].get("version") or "") if rows else ""
    return version.splitlines()[0].strip() if version else "connected"


def _cell(v: Any) -> Any:
    if isinstance(v, datetime | date | time):
        return v.isoformat()
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() and v.as_tuple().exponent >= 0 else float(v)
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, bytes | bytearray):
        return bytes(v).hex()
    if isinstance(v, bool):
        return int(v)
    return v


def read_query(conn: Any, query: str, params: list[Any]) -> tuple[list[str], list[dict[str, Any]]]:
    odbc = _pyodbc()
    cur = conn.cursor()
    try:
        if params:
            cur.execute(query, *params)
        else:
            cur.execute(query)
        if cur.description is None:
            return [], []
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, (_cell(v) for v in r), strict=True)) for r in cur.fetchall()]
        return cols, rows
    except odbc.Error as e:
        raise SqlServerError(f"query failed: {e}") from None
    finally:
        cur.close()


def iter_query(
    conn: Any, query: str, params: list[Any], size: int = 5000
) -> Iterator[tuple[list[str], list[dict[str, Any]]]]:
    """Run a query and yield (columns, rows) `size` rows at a time (ODBC fetches from the
    server as rows are asked for); at least one batch."""
    odbc = _pyodbc()
    cur = conn.cursor()
    try:
        if params:
            cur.execute(query, *params)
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
            yield cols, [dict(zip(cols, (_cell(v) for v in r), strict=True)) for r in got]
            if not got:
                return
    except odbc.Error as e:
        raise SqlServerError(f"query failed: {e}") from None
    finally:
        try:
            cur.close()
        except Exception:  # noqa: BLE001 - closing a broken cursor must not hide the error
            pass


def quote_ident(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def quote_table(name: str) -> str:
    """`dbo.Contacts` -> `[dbo].[Contacts]`; bracketed names pass through."""
    if "[" in name:
        return name
    return ".".join(quote_ident(p) for p in name.split("."))


def insert_sql(table: str, columns: list[str]) -> str:
    cols = ", ".join(quote_ident(c) for c in columns)
    marks = ", ".join("?" for _ in columns)
    return f"INSERT INTO {quote_table(table)} ({cols}) VALUES ({marks})"


def merge_sql(table: str, columns: list[str], keys: list[str]) -> str:
    """A one-row MERGE (run with executemany): update on key match, insert otherwise."""
    low = {k.lower() for k in keys}
    src = ", ".join(f"? AS {quote_ident(c)}" for c in columns)
    on = " AND ".join(f"t.{quote_ident(k)} = s.{quote_ident(k)}" for k in keys)
    updates = [c for c in columns if c.lower() not in low]
    cols = ", ".join(quote_ident(c) for c in columns)
    vals = ", ".join(f"s.{quote_ident(c)}" for c in columns)
    sql = f"MERGE INTO {quote_table(table)} WITH (HOLDLOCK) AS t USING (SELECT {src}) AS s ON {on}"
    if updates:
        sets = ", ".join(f"t.{quote_ident(c)} = s.{quote_ident(c)}" for c in updates)
        sql += f" WHEN MATCHED THEN UPDATE SET {sets}"
    return sql + f" WHEN NOT MATCHED THEN INSERT ({cols}) VALUES ({vals});"


def write_rows(
    conn: Any,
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
    w = RowWriter(conn, table=table, columns=columns, mode=mode, keys=keys, batch_size=batch_size)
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
        *,
        table: str,
        columns: list[str],
        mode: str,
        keys: list[str],
        batch_size: int,
    ):
        self.odbc = _pyodbc()
        self.conn = conn
        self.table = table
        self.batch_size = max(1, batch_size)
        self.sql = (
            merge_sql(table, columns, keys) if mode == "upsert" else insert_sql(table, columns)
        )
        self.cur = conn.cursor()
        self.cur.fast_executemany = True
        self.written = 0
        if mode == "truncate_insert":
            self._do(lambda: self.cur.execute(f"TRUNCATE TABLE {quote_table(table)}"))

    def _do(self, fn: Any) -> None:
        try:
            fn()
        except self.odbc.Error as e:
            self.conn.rollback()
            raise SqlServerError(f"{self.table}: {e}; nothing written (rolled back)") from None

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
        except self.odbc.Error:
            pass

    def close(self) -> None:
        try:
            self.cur.close()
        except self.odbc.Error:
            pass
