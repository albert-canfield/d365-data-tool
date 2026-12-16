from __future__ import annotations

import struct
from types import SimpleNamespace

import pytest

from d365tool.connectors import sqlserver
from d365tool.jobs.models import SqlServerDestination, SqlServerSource


class FakeError(Exception):
    pass


class FakeCursor:
    def __init__(self, db: FakeDb):
        self.db = db
        self.description = None
        self.fast_executemany = False
        self._rows: list[tuple] = []

    def execute(self, sql, *params):
        self.db.log.append(("execute", sql, params))
        if self.db.fail_on and self.db.fail_on in sql:
            raise FakeError("boom")
        if sql.lstrip().upper().startswith("SELECT"):
            self.description = [(c,) for c in self.db.result_cols]
            self._rows = list(self.db.result_rows)

    def executemany(self, sql, rows):
        self.db.log.append(("executemany", sql, [list(r) for r in rows]))
        assert self.fast_executemany

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class FakeDb:
    def __init__(self):
        self.log: list[tuple] = []
        self.result_cols: list[str] = []
        self.result_rows: list[tuple] = []
        self.fail_on: str | None = None
        self.connects: list[tuple[str, dict]] = []
        self.committed = 0
        self.rolled_back = 0
        self.closed = 0


class FakeConn:
    def __init__(self, db: FakeDb):
        self.db = db

    def cursor(self):
        return FakeCursor(self.db)

    def commit(self):
        self.db.committed += 1

    def rollback(self):
        self.db.rolled_back += 1

    def close(self):
        self.db.closed += 1


@pytest.fixture
def fakedb(monkeypatch):
    db = FakeDb()

    def connect(cs, **kw):
        db.connects.append((cs, kw))
        return FakeConn(db)

    mod = SimpleNamespace(connect=connect, Error=FakeError)
    monkeypatch.setattr(sqlserver, "_pyodbc", lambda: mod)
    monkeypatch.setattr(sqlserver, "resolve_secret", lambda ref: "p;w")
    return db


CS = "Driver={ODBC Driver 18 for SQL Server};Server=tcp:contoso.database.windows.net;Database=crm"


def test_connection_auth_modes(fakedb):
    src = SqlServerSource.model_validate(
        {
            "type": "sqlserver",
            "connection": CS,
            "auth": "sql",
            "user": "loader",
            "password": "keychain:d365tool/sql",
            "query": "SELECT 1",
        }
    )
    assert sqlserver.connection_string(src).endswith(";UID=loader;PWD={p;w}")
    sqlserver.connect(src)
    assert fakedb.connects[0][1] == {"timeout": 30, "autocommit": False}
    entra = SqlServerSource.model_validate(
        {"type": "sqlserver", "connection": CS, "auth": "entra", "query": "SELECT 1"}
    )
    sqlserver.connect(entra, "tok")
    attrs = fakedb.connects[1][1]["attrs_before"]
    raw = "tok".encode("utf-16-le")
    assert attrs[sqlserver.SQL_COPT_SS_ACCESS_TOKEN] == struct.pack("<I6s", len(raw), raw)
    with pytest.raises(ValueError, match="keyring reference"):
        SqlServerSource.model_validate(
            {"type": "sqlserver", "connection": CS, "query": "x", "password": "plain"}
        )


def test_read_query_converts_values(fakedb):
    from datetime import datetime
    from decimal import Decimal

    fakedb.result_cols = ["id", "amount", "when", "ratio"]
    fakedb.result_rows = [(1, Decimal("10"), datetime(2024, 1, 2, 3, 4), Decimal("0.5"))]
    cols, rows = sqlserver.read_query(FakeConn(fakedb), "SELECT * FROM t WHERE a = ?", [5])
    assert cols == ["id", "amount", "when", "ratio"]
    assert rows == [{"id": 1, "amount": 10, "when": "2024-01-02T03:04:00", "ratio": 0.5}]
    assert fakedb.log[0][2] == (5,)


def test_merge_sql():
    sql = sqlserver.merge_sql("dbo.Contacts", ["Id", "Name"], ["Id"])
    assert sql.startswith("MERGE INTO [dbo].[Contacts] WITH (HOLDLOCK) AS t")
    assert "USING (SELECT ? AS [Id], ? AS [Name]) AS s ON t.[Id] = s.[Id]" in sql
    assert "WHEN MATCHED THEN UPDATE SET t.[Name] = s.[Name]" in sql
    assert sql.endswith("INSERT ([Id], [Name]) VALUES (s.[Id], s.[Name]);")
    assert "WHEN MATCHED" not in sqlserver.merge_sql("t", ["Id"], ["Id"])
    assert sqlserver.quote_table("[x].[y]") == "[x].[y]"


def test_write_batches_and_rollback(fakedb):
    conn = FakeConn(fakedb)
    n = sqlserver.write_rows(
        conn,
        table="dbo.T",
        columns=["a"],
        rows=[[1], [2], [3]],
        mode="truncate_insert",
        keys=[],
        batch_size=2,
    )
    assert n == 3 and fakedb.committed == 1
    kinds = [x[0] for x in fakedb.log]
    assert kinds == ["execute", "executemany", "executemany"]
    assert fakedb.log[0][1] == "TRUNCATE TABLE [dbo].[T]"
    fakedb.fail_on = "TRUNCATE"
    with pytest.raises(sqlserver.SqlServerError, match="rolled back"):
        sqlserver.write_rows(
            conn,
            table="T",
            columns=["a"],
            rows=[[1]],
            mode="truncate_insert",
            keys=[],
            batch_size=10,
        )
    assert fakedb.rolled_back == 1


def test_upsert_needs_keys():
    with pytest.raises(ValueError, match="needs `keys`"):
        SqlServerDestination.model_validate(
            {"type": "sqlserver", "from": "t", "connection": CS, "table": "T", "mode": "upsert"}
        )


def test_missing_driver_message(monkeypatch):
    import builtins

    real = builtins.__import__

    def fake_import(name, *a, **kw):
        if name == "pyodbc":
            raise ImportError("libodbc not found")
        return real(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(sqlserver.SqlServerError, match="'tds' extra"):
        sqlserver._pyodbc()
