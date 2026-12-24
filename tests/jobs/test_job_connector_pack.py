"""Jobs that read and write remote files, archives, XML, PostgreSQL / MySQL / Oracle and
email, and run file actions. Every remote service is an in-memory fake."""

from __future__ import annotations

import gzip
import sys
import zipfile
from email import message_from_bytes
from pathlib import Path
from types import SimpleNamespace

import pytest
from connfixtures import go, table

sys.path.insert(0, str(Path(__file__).parent.parent / "connectors"))

from storagefakes import FakeClientError, Store, fake_boto3, fake_paramiko  # noqa: E402

from d365tool.config import DataConnection, save_data_connections  # noqa: E402
from d365tool.connectors import email, sqldb  # noqa: E402
from d365tool.connectors.storage import s3 as s3mod  # noqa: E402
from d365tool.connectors.storage import sftp as sftpmod  # noqa: E402
from d365tool.jobs import load_job  # noqa: E402
from d365tool.jobs.validate import check_structure  # noqa: E402


@pytest.fixture
def workdir(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    return d


@pytest.fixture
def remotes(monkeypatch):
    sftp, s3 = Store(), Store()
    monkeypatch.setattr(
        sftpmod, "_paramiko", lambda: fake_paramiko(sftp, known={"files.contoso.com"})
    )
    monkeypatch.setattr(s3mod, "_boto3", lambda: fake_boto3(s3))
    monkeypatch.setattr(s3mod, "_errors", lambda: (FakeClientError,))
    monkeypatch.setenv("SFTP_PW", "pw")
    monkeypatch.setenv("DB_PW", "pw-db")
    monkeypatch.setenv("SMTP_PW", "pw-mail")
    save_data_connections(
        {
            name: DataConnection.model_validate({**v, "allow_writes": True})
            for name, v in {
                "contoso_sftp": {
                    "type": "sftp",
                    "host": "files.contoso.com",
                    "user": "etl",
                    "password": "env:SFTP_PW",
                    "path": "/outbound",
                },
                "contoso_s3": {"type": "s3", "region": "eu-west-1"},
                "contoso_pg": {
                    "type": "postgres",
                    "host": "pg.contoso.com",
                    "database": "crm",
                    "user": "etl",
                    "password": "env:DB_PW",
                },
                "contoso_mail": {
                    "type": "smtp",
                    "host": "smtp.contoso.com",
                    "user": "robot@contoso.com",
                    "password": "env:SMTP_PW",
                    "from_address": "robot@contoso.com",
                },
            }.items()
        }
    )
    return SimpleNamespace(sftp=sftp, s3=s3)


async def test_remote_zip_xml_sources_and_remote_compressed_destinations(
    remotes, store, client, workdir, tmp_path
):
    remotes.sftp.files["/outbound/customers/a.csv"] = b"id,name\n1,Contoso\n"
    remotes.sftp.files["/outbound/customers/b.csv"] = b"id,name\n2,Fabrikam\n"
    remotes.sftp.files["/outbound/customers/readme.txt"] = b"ignore"
    with zipfile.ZipFile(workdir / "orders.zip", "w") as zf:
        zf.writestr("export/orders.csv", "order,customer\n10,1\n11,2\n")
    (workdir / "stock.xml").write_text(
        '<Stock><Item sku="A"><Qty>3</Qty></Item><Item sku="B"><Qty>0</Qty></Item></Stock>'
    )
    job = """
job: pack
sources:
  customers: {type: csv, connection: contoso_sftp, files: "customers/*.csv"}
  orders: {type: csv, path: orders.zip, types: {order: integer}}
  stock: {type: xml, path: stock.xml, records: Item}
steps:
  - name: joined
    sql: SELECT o."order", c.name FROM orders o JOIN customers c ON c.id = o.customer
destinations:
  - type: csv
    from: joined
    path: "s3://contoso-bucket/exports/joined.csv.gz"
    connection: contoso_s3
  - {type: xml, from: stock, path: out/stock.xml, root: Stock, record: Item, attributes: [sku]}
  - {type: csv, from: customers, path: archive/customers.zip, connection: contoso_sftp}
"""
    rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    assert table(rep, "customers") == [
        {"id": "1", "name": "Contoso", "_file": "a.csv"},
        {"id": "2", "name": "Fabrikam", "_file": "b.csv"},
    ]
    assert table(rep, "orders") == [{"order": 10, "customer": "1"}, {"order": 11, "customer": "2"}]
    gz = remotes.s3.files["exports/joined.csv.gz"]
    assert gzip.decompress(gz).decode("utf-8-sig").splitlines() == [
        "order,name",
        "10,Contoso",
        "11,Fabrikam",
    ]
    xml = (workdir / "out" / "stock.xml").read_text()
    assert '<Item sku="A">' in xml and "<Qty>3</Qty>" in xml
    z = remotes.sftp.files["/outbound/archive/customers.zip"]
    import io

    with zipfile.ZipFile(io.BytesIO(z)) as zf:
        assert zf.namelist() == ["customers.csv"]
    assert rep.destinations[0].target == "contoso_s3:s3://contoso-bucket/exports/joined.csv.gz"


async def test_dry_run_never_uploads(remotes, store, client, workdir, tmp_path):
    (workdir / "a.csv").write_text("id\n1\n")
    job = """
job: dry
sources:
  a: {type: csv, path: a.csv}
destinations:
  - {type: csv, from: a, path: drop/a.csv.gz, connection: contoso_sftp}
post:
  - {action: move, from: a.csv, to: "s3://contoso-bucket/done/", connection: null}
"""
    rep = await go(job, store, client, workdir, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert not remotes.sftp.files and not remotes.s3.files
    assert (workdir / "a.csv").exists()
    assert rep.post == [f"would move {workdir / 'a.csv'} -> s3://contoso-bucket/done/a.csv"]
    assert (Path(rep.log_dir) / "files" / "a.csv").exists()


async def test_post_actions_after_success(remotes, store, client, workdir, tmp_path):
    (workdir / "in").mkdir()
    (workdir / "in" / "a.csv").write_text("id\n1\n")
    job = """
job: post
sources:
  a: {type: csv, files: "in/*.csv"}
destinations:
  - {type: csv, from: a, path: out/a.csv}
post:
  - {action: copy, from: out/a.csv, to: reports/, connection: null, to_connection: contoso_sftp}
  - {action: move, from: "in/*.csv", to: processed/}
  - {action: delete, from: "nothing/*.tmp"}
"""
    rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    assert remotes.sftp.files["/outbound/reports/a.csv"].startswith(b"\xef\xbb\xbfid")
    assert (workdir / "processed" / "a.csv").exists() and not (workdir / "in" / "a.csv").exists()
    assert len(rep.post) == 3 and "nothing to do" in rep.post[2]


class FakeDb:
    def __init__(self):
        self.log = []
        self.connects = []
        self.committed = 0


@pytest.fixture
def pg(monkeypatch):
    db = FakeDb()

    class Cur:
        description = None

        def execute(self, sql, params=None):
            db.log.append(("execute", sql, params))
            self.description = [("id",), ("email",)]

        def executemany(self, sql, rows):
            db.log.append(("executemany", sql, rows))

        def fetchall(self):
            return [(1, "ann@contoso.com"), (2, "bob@fabrikam.com")]

        def close(self):
            pass

    class Conn:
        def cursor(self):
            return Cur()

        def commit(self):
            db.committed += 1

        def rollback(self):
            pass

        def close(self):
            pass

    def connect(*a, **kw):
        db.connects.append(kw)
        return Conn()

    monkeypatch.setattr(
        sqldb, "driver", lambda kind: SimpleNamespace(connect=connect, Error=OSError)
    )
    return db


async def test_postgres_source_to_mysql_upsert(remotes, pg, store, client, workdir, tmp_path):
    job = """
job: db
vars: {since: 0}
sources:
  people:
    type: postgres
    connection: contoso_pg
    query: "SELECT id, email FROM people WHERE id > %s"
    params: [":since"]
destinations:
  - name: written
    type: mysql
    host: my.contoso.com
    user: etl
    password: env:DB_PW
    from: people
    table: crm.people
    mode: upsert
    keys: [id]
"""
    dry = await go(job, store, client, workdir, tmp_path, dry_run=True)
    assert dry.status == "planned" and dry.destinations[0].counts == {"upsert": 2}
    assert len(pg.connects) == 1  # the source only
    rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    assert ("execute", "SELECT id, email FROM people WHERE id > %s", [0]) in pg.log
    many = [x for x in pg.log if x[0] == "executemany"][0]
    assert many[1].startswith("INSERT INTO `crm`.`people`") and "ON DUPLICATE KEY UPDATE" in many[1]
    assert many[2] == [[1, "ann@contoso.com"], [2, "bob@fabrikam.com"]]
    assert pg.committed == 1 and len(table(rep, "written")) == 2


class FakeSMTP:
    sent: list = []

    def __init__(self, host, port, timeout=None, context=None):
        pass

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def login(self, u, p):
        pass

    def send_message(self, msg, from_addr=None, to_addrs=None):
        FakeSMTP.sent.append((to_addrs, msg))

    def quit(self):
        pass


async def test_email_summary_and_per_row(remotes, store, client, workdir, tmp_path, monkeypatch):
    FakeSMTP.sent = []
    monkeypatch.setattr(email.smtplib, "SMTP", FakeSMTP)
    (workdir / "people.csv").write_text(
        "id,name,email\n1,Ann,ann@contoso.com\n2,Bob,bob@fabrikam.com\n"
    )
    job = """
job: mail
sources:
  people: {type: csv, path: people.csv}
destinations:
  - type: email
    from: people
    connection: contoso_mail
    to: ops@contoso.com; lead@contoso.com
    subject: "{job}: {rows} people"
    body: "See attached."
    attach: xlsx
  - type: email
    from: people
    connection: contoso_mail
    mode: per_row
    to: ["{email}"]
    subject: "Hello {Name}"
    body: "Your id is {id}."
"""
    dry = await go(job, store, client, workdir, tmp_path, dry_run=True)
    assert dry.status == "planned", dry.errors
    assert FakeSMTP.sent == []
    assert dry.destinations[0].samples == [
        {"to": "ops@contoso.com, lead@contoso.com", "subject": "mail: 2 people"}
    ]
    assert [s["subject"] for s in dry.destinations[1].samples] == ["Hello Ann", "Hello Bob"]
    rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    assert [d.counts for d in rep.destinations] == [{"email": 1}, {"email": 2}]
    to, msg = FakeSMTP.sent[0]
    assert to == ["ops@contoso.com", "lead@contoso.com"]
    raw = message_from_bytes(msg.as_bytes())
    assert [p.get_filename() for p in raw.walk() if p.get_filename()] == ["people.xlsx"]
    assert FakeSMTP.sent[2][0] == ["bob@fabrikam.com"]


def test_validate_reports_connector_problems(remotes, tmp_path):
    job = load_job(
        """
job: v
profile: dev
sources:
  a: {type: csv, connection: nope, path: x.csv, columns: [id, name]}
  b: {type: csv, connection: contoso_pg, path: y.csv}
  c: {type: postgres, connection: contoso_pg, query: "SELECT id FROM t WHERE a = %s"}
destinations:
  - {type: csv, from: a, path: out.zip, mode: append}
  - type: email
    from: a
    connection: contoso_sftp
    to: x@contoso.com
    subject: "{nosuch}"
    mode: per_row
  - {type: postgres, from: a, connection: contoso_pg, table: t, mode: upsert, keys: [email]}
post:
  - {action: copy, from: out.zip}
"""
    )
    findings, _ = check_structure(job, base_dir=tmp_path)
    msgs = [(f.level, f.where, f.message) for f in findings]
    text = "\n".join(f"{lvl} {w}: {m}" for lvl, w, m in msgs)
    assert "error source a: no data connection named 'nope'" in text
    assert "error source b: data connection 'contoso_pg' is postgres, not a file store" in text
    assert "warning source c: 1 placeholders, 0 params" in text
    assert "can't append to a zip archive" in text
    assert "unknown placeholder(s) {nosuch}" in text
    assert "data connection 'contoso_sftp' is sftp, not smtp" in text
    assert "upsert key column(s) not written: email" in text
    assert "error post[0]: copy needs `to`" in text


def test_xml_destination_must_overwrite():
    with pytest.raises(ValueError, match="mode: overwrite"):
        load_job(
            """
job: x
sources:
  a: {type: csv, path: a.csv}
destinations:
  - {type: xml, from: a, path: a.xml, mode: append}
"""
        )


def test_connection_cli_test_and_list(remotes, monkeypatch):
    from typer.testing import CliRunner

    from d365tool.cli import app

    monkeypatch.setattr(email.smtplib, "SMTP", FakeSMTP)
    remotes.sftp.files["/outbound/a.csv"] = b"x"
    r = CliRunner().invoke(app, ["connection", "test", "contoso_mail"])
    assert r.exit_code == 0, r.output
    assert "OK" in r.output and "logged in" in r.output
    r = CliRunner().invoke(app, ["connection", "test", "contoso_sftp"])
    assert r.exit_code == 0 and "1 file(s)" in r.output, r.output
    r = CliRunner().invoke(app, ["connection", "test", "missing"])
    assert r.exit_code == 1
    r = CliRunner().invoke(app, ["connection", "list"])
    assert "contoso_pg" in r.output and "postgres" in r.output
