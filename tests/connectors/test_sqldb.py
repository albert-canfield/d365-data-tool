from __future__ import annotations

from types import SimpleNamespace

import pytest

from d365tool.config import DataConnection, save_data_connections
from d365tool.connectors import sqldb
from d365tool.jobs.models import DbDestination, DbSource


class FakeError(Exception):
    pass


class FakeDb:
    def __init__(self) -> None:
        self.log: list[tuple] = []
        self.connects: list[dict] = []
        self.result_cols: list[str] = []
        self.result_rows: list[tuple] = []
        self.fail_on: str | None = None
        self.committed = 0
        self.rolled_back = 0


class FakeCursor:
    def __init__(self, db: FakeDb):
        self.db = db
        self.description = None
        self._rows: list[tuple] = []

    def execute(self, sql, params=None):
        self.db.log.append(("execute", sql, params))
        if self.db.fail_on and self.db.fail_on in sql:
            raise FakeError("boom")
        if sql.lstrip().upper().startswith("SELECT"):
            self.description = [(c,) for c in self.db.result_cols]
            self._rows = list(self.db.result_rows)

    def executemany(self, sql, rows):
        self.db.log.append(("executemany", sql, [list(r) for r in rows]))
        if self.db.fail_on and self.db.fail_on in sql:
            raise FakeError("dup key")

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class FakeConn:
    def __init__(self, db: FakeDb):
        self.db = db
        self.server_version = 160000

    def cursor(self):
        return FakeCursor(self.db)

    def commit(self):
        self.db.committed += 1

    def rollback(self):
        self.db.rolled_back += 1

    def close(self):
        pass


@pytest.fixture
def fakedb(monkeypatch):
    db = FakeDb()

    def connect(*args, **kw):
        db.connects.append({"args": args, **kw})
        return FakeConn(db)

    mod = SimpleNamespace(connect=connect, Error=FakeError)
    monkeypatch.setattr(sqldb, "driver", lambda kind: mod)
    monkeypatch.setenv("DB_PW", "pw-db")
    return db


def test_upsert_sql_per_dialect():
    cols, keys = ["id", "Name", "order"], ["id"]
    pg = sqldb.upsert_sql("postgres", "public.contacts", cols, keys)
    assert pg == (
        'INSERT INTO public.contacts (id, Name, "order") VALUES (%s, %s, %s) '
        'ON CONFLICT (id) DO UPDATE SET Name = EXCLUDED.Name, "order" = EXCLUDED."order"'
    )
    # plain names stay unquoted so the database folds case; others are quoted
    assert sqldb.quote_ident("postgres", "first name") == '"first name"'
    my = sqldb.upsert_sql("mysql", "crm.contacts", cols, keys)
    assert my.endswith("ON DUPLICATE KEY UPDATE `Name` = VALUES(`Name`), `order` = VALUES(`order`)")
    assert my.startswith("INSERT INTO `crm`.`contacts` (`id`, `Name`, `order`) VALUES (%s, %s, %s)")
    ora = sqldb.upsert_sql("oracle", "SALES.CONTACTS", cols, keys)
    assert ora.startswith(
        'MERGE INTO SALES.CONTACTS t USING (SELECT :1 AS id, :2 AS Name, :3 AS "order" FROM dual) s'
    )
    assert "ON (t.id = s.id)" in ora and "WHEN NOT MATCHED THEN INSERT" in ora
    assert sqldb.upsert_sql("postgres", "t", ["id"], ["id"]).endswith("DO NOTHING")
    assert sqldb.truncate_sql("mysql", "t") == "DELETE FROM `t`"
    assert sqldb.truncate_sql("postgres", "t") == "TRUNCATE TABLE t"


def test_placeholder_count():
    assert sqldb.placeholder_count("postgres", "SELECT * FROM t WHERE a = %s AND b = %s") == 2
    assert sqldb.placeholder_count("oracle", "SELECT * FROM t WHERE a = :1 AND b = ':x'") == 1


def test_source_reads_with_params_and_named_connection(fakedb):
    save_data_connections(
        {
            "contoso_pg": DataConnection.model_validate(
                {
                    "type": "postgres",
                    "host": "pg.contoso.com",
                    "database": "sales",
                    "user": "etl",
                    "password": "env:DB_PW",
                }
            )
        }
    )
    fakedb.result_cols = ["id", "amount", "seen"]
    from decimal import Decimal

    fakedb.result_rows = [(1, Decimal("2.50"), memoryview(b"\x01"))]
    src = DbSource(
        type="postgres", connection="contoso_pg", query="SELECT * FROM t WHERE id > %s", params=[0]
    )
    conn = sqldb.connect(src)
    cols, rows = sqldb.read_query(conn, "postgres", src.query, [0])
    assert cols == ["id", "amount", "seen"]
    assert rows == [{"id": 1, "amount": 2.5, "seen": "01"}]
    c = fakedb.connects[0]
    assert (c["host"], c["port"], c["dbname"], c["user"], c["password"]) == (
        "pg.contoso.com",
        5432,
        "sales",
        "etl",
        "pw-db",
    )
    assert fakedb.log[0] == ("execute", "SELECT * FROM t WHERE id > %s", [0])


def test_wrong_kind_named_connection(fakedb):
    save_data_connections(
        {
            "contoso_my": DataConnection.model_validate(
                {"type": "mysql", "host": "h", "user": "u", "password": "env:DB_PW"}
            )
        }
    )
    with pytest.raises(sqldb.DbError, match="is mysql, not oracle"):
        sqldb.settings(DbSource(type="oracle", connection="contoso_my", query="SELECT 1 FROM dual"))
    # A name that isn't saved is a DSN / TNS alias.
    s = sqldb.settings(DbSource(type="oracle", connection="SALESPRD", query="SELECT 1 FROM dual"))
    assert s.dsn == "SALESPRD"


def test_write_batches_in_one_transaction(fakedb):
    d = DbDestination.model_validate(
        {
            "type": "mysql",
            "host": "my.contoso.com",
            "user": "u",
            "password": "env:DB_PW",
            "from": "x",
            "table": "contacts",
            "mode": "truncate_insert",
            "batch_size": 2,
        }
    )
    conn = sqldb.connect(d)
    n = sqldb.write_rows(
        conn, "mysql", table="contacts", columns=["id"], rows=[[1], [2], [3]], mode=d.mode,
        keys=[], batch_size=2,
    )  # fmt: skip
    assert n == 3 and fakedb.committed == 1
    assert fakedb.log[0] == ("execute", "DELETE FROM `contacts`", None)
    assert [len(x[2]) for x in fakedb.log[1:]] == [2, 1]
    assert fakedb.connects[0]["port"] == 3306 and fakedb.connects[0]["password"] == "pw-db"


def test_write_error_rolls_back(fakedb):
    fakedb.fail_on = "INSERT"
    conn = FakeConn(fakedb)
    with pytest.raises(sqldb.DbError, match="rolled back"):
        sqldb.write_rows(
            conn, "postgres", table="t", columns=["id"], rows=[[1]], mode="upsert",
            keys=["id"], batch_size=10,
        )  # fmt: skip
    assert fakedb.rolled_back == 1 and fakedb.committed == 0


def test_oracle_connect_dsn_and_test(fakedb):
    d = DbSource(
        type="oracle", host="ora.contoso.com", database="SALES", user="etl",
        password="env:DB_PW", query="SELECT 1 FROM dual",
    )  # fmt: skip
    msg = sqldb.test_connection(d)
    c = fakedb.connects[0]
    assert c["dsn"] == "ora.contoso.com:1521/SALES" and c["password"] == "pw-db"
    assert fakedb.log[0][1] == "SELECT 1 FROM dual"
    assert msg.startswith("Oracle connected")


def test_missing_driver_names_extra(monkeypatch):
    import builtins

    real = builtins.__import__

    def deny(name, *a, **kw):
        if name == "pymysql":
            raise ImportError("No module named 'pymysql'")
        return real(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", deny)
    with pytest.raises(sqldb.DbError, match="MySQL needs the mysql extra: uv sync --extra mysql"):
        sqldb.driver("mysql")


def test_models_require_location_and_keys():
    with pytest.raises(ValueError, match="needs `connection`"):
        DbSource(type="postgres", query="SELECT 1")
    with pytest.raises(ValueError, match="upsert needs `keys`"):
        DbDestination.model_validate(
            {"type": "postgres", "host": "h", "from": "x", "table": "t", "mode": "upsert"}
        )
    with pytest.raises(ValueError, match="keychain"):
        DbSource(type="postgres", host="h", password="hunter2", query="SELECT 1")
