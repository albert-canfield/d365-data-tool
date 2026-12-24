"""File stores: URL parsing, globbing, each backend against an in-memory fake, and the
file actions that move files between them. No network."""

from __future__ import annotations

import httpx
import pytest
import respx
from storagefakes import (
    FakeClientError,
    Store,
    fake_blob_module,
    fake_boto3,
    fake_datalake_module,
    fake_ftp_class,
    fake_paramiko,
)

from d365tool.config import DataConnection, save_data_connections
from d365tool.connectors import storage
from d365tool.connectors.storage import (
    StorageContext,
    StorageError,
    glob_regex,
    open_location,
    parse,
    split_glob,
)
from d365tool.connectors.storage import azure as azmod
from d365tool.connectors.storage import ftp as ftpmod
from d365tool.connectors.storage import s3 as s3mod
from d365tool.connectors.storage import sftp as sftpmod
from d365tool.connectors.storage.transfer import TransferError, run_action
from d365tool.jobs.models import FileAction


def conns(**kw: dict) -> None:
    save_data_connections(
        {k: DataConnection.model_validate({"allow_writes": True, **v}) for k, v in kw.items()}
    )


class FakeCred:
    def __init__(self) -> None:
        self.scopes: list[str] = []

    def get_token(self, scope: str):
        self.scopes.append(scope)
        return type("T", (), {"token": "graph-token", "expires_on": 4102444800})()


@pytest.fixture
def ctx(tmp_path):
    cred = FakeCred()
    c = StorageContext(base_dir=tmp_path, credential_for=lambda name: cred)
    c.cred = cred  # type: ignore[attr-defined]
    yield c
    c.close()


def test_glob_patterns():
    rx = glob_regex("in/*.csv")
    assert rx.match("in/a.csv") and not rx.match("in/sub/a.csv")
    assert glob_regex("in/**/*.csv").match("in/x/y/a.csv")
    assert glob_regex("in/**/*.csv").match("in/a.csv")
    assert glob_regex("in/[ab].csv").match("in/b.csv")
    assert not glob_regex("in/[!ab].csv").match("in/a.csv")
    assert split_glob("in/2024/*.csv") == ("in/2024", False)
    assert split_glob("in/*/x.csv") == ("in", True)
    assert split_glob("*.csv") == ("", False)


def test_parse_urls_and_refuse_passwords():
    loc = parse("sftp://deploy@files.contoso.com:2222/in/a.csv")
    assert (loc.kind, loc.host, loc.port, loc.user, loc.path) == (
        "sftp",
        "files.contoso.com",
        2222,
        "deploy",
        "/in/a.csv",
    )
    assert parse("ftps://ftp.contoso.com/x").tls
    az = parse("azure://landing@contosodata/in/a.csv")
    assert (az.kind, az.container, az.account, az.path) == (
        "azure_blob",
        "landing",
        "contosodata",
        "in/a.csv",
    )
    ad = parse("abfss://raw@contosolake.dfs.core.windows.net/sales/x.parquet")
    assert (ad.kind, ad.container, ad.account, ad.path) == (
        "adls",
        "raw",
        "contosolake",
        "sales/x.parquet",
    )
    s3 = parse("s3://contoso-bucket/exports/a.csv")
    assert (s3.kind, s3.container, s3.path) == ("s3", "contoso-bucket", "exports/a.csv")
    with pytest.raises(StorageError, match="password"):
        parse("sftp://u:secret@files.contoso.com/x")
    assert not storage.is_remote("C:/data/a.csv") and not storage.is_remote("in/a.csv")


def test_connection_root_and_kind_mismatch():
    conns(
        box={
            "type": "sftp",
            "host": "files.contoso.com",
            "auth": "agent",
            "user": "u",
            "path": "/home/u",
        },
        api={"kind": "http", "base_url": "https://api.contoso.com"},
    )
    loc = parse("in/a.csv", "box")
    assert loc.kind == "sftp" and loc.path == "/home/u/in/a.csv"
    with pytest.raises(StorageError, match="not a file store"):
        parse("in/a.csv", "api")
    with pytest.raises(StorageError, match="is sftp, not s3"):
        parse("s3://b/k", "box")


def test_data_connection_validation(monkeypatch):
    with pytest.raises(ValueError, match="needs user, password"):
        DataConnection.model_validate({"type": "sftp", "host": "h"})
    with pytest.raises(ValueError, match="secret reference|keyring reference"):
        DataConnection.model_validate(
            {"type": "postgres", "host": "h", "user": "u", "password": "plain"}
        )
    dc = DataConnection.model_validate(
        {"type": "s3", "auth": "keys", "user": "AKIA", "password": "env:S3_SECRET"}
    )
    assert dc.kind.value == "s3"
    assert DataConnection(kind="smtp", host="mail.contoso.com", auth="none").auth == "none"
    assert DataConnection(kind="sharepoint", site="contoso.sharepoint.com/sites/x").auth == "entra"
    from d365tool.config import ConfigError, resolve_secret

    monkeypatch.setenv("CONTOSO_TOKEN", "abc")
    assert resolve_secret("env:CONTOSO_TOKEN") == "abc"
    with pytest.raises(ConfigError, match="not set"):
        resolve_secret("env:NOT_THERE_12345")


def test_local_glob_copy_move(ctx, tmp_path):
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "a.csv").write_text("x")
    (tmp_path / "in" / "b.txt").write_text("y")
    fs, path = open_location("in/*.csv", None, ctx)
    assert [p.split("/")[-1] for p in fs.glob(path)] == ["a.csv"]
    lines = run_action(
        FileAction.model_validate({"action": "move", "from": "in/*.csv", "to": "done/"}), ctx
    )
    assert (tmp_path / "done" / "a.csv").read_text() == "x"
    assert not (tmp_path / "in" / "a.csv").exists()
    assert lines[0].startswith("move ")


# SFTP


@pytest.fixture
def sftp_store(monkeypatch):
    st = Store()
    monkeypatch.setattr(
        sftpmod, "_paramiko", lambda: fake_paramiko(st, known={"files.contoso.com"})
    )
    monkeypatch.setenv("SFTP_PW", "pw-1")
    return st


def test_sftp_password_known_hosts_and_ops(sftp_store, ctx, tmp_path):
    conns(
        box={
            "type": "sftp",
            "host": "files.contoso.com",
            "user": "deploy",
            "password": "env:SFTP_PW",
        }
    )
    sftp_store.files["/in/a.csv"] = b"id\n1\n"
    sftp_store.files["/in/sub/b.csv"] = b"id\n2\n"
    fs, path = open_location("/in/**/*.csv", "box", ctx)
    assert fs.glob(path) == ["/in/a.csv", "/in/sub/b.csv"]
    _, kw, policy, hostfiles = sftp_store.calls[0]
    assert kw["password"] == "pw-1" and kw["username"] == "deploy" and kw["port"] == 22
    assert policy == "reject" and hostfiles == ["~/.ssh/known_hosts"]
    local = tmp_path / "dl.csv"
    fs.download("/in/a.csv", local)
    assert local.read_bytes() == b"id\n1\n"
    fs.upload(local, "/out/new/c.csv")
    assert sftp_store.files["/out/new/c.csv"] == b"id\n1\n"
    fs.move("/out/new/c.csv", "/archive/c.csv")
    assert "/archive/c.csv" in sftp_store.files and "/out/new/c.csv" not in sftp_store.files
    assert ctx.warnings == []


def test_sftp_unknown_host_rejected_unless_insecure(sftp_store, ctx):
    with pytest.raises(StorageError, match="known_hosts"):
        open_location("sftp://other.contoso.com/x.csv", None, ctx)
    conns(
        lab={
            "type": "sftp",
            "host": "lab.contoso.com",
            "auth": "key",
            "user": "u",
            "key_file": "~/.ssh/id_lab",
            "passphrase": "env:SFTP_PW",
            "insecure_host_key": True,
        }
    )
    fs, _ = open_location("x.csv", "lab", ctx)
    _, kw, policy, _ = sftp_store.calls[-1]
    assert policy == "autoadd" and kw["passphrase"] == "pw-1"
    assert kw["key_filename"].endswith("id_lab")
    assert any("host key not checked" in w for w in ctx.warnings)


def test_missing_library_names_the_extra(monkeypatch):
    import builtins

    real = builtins.__import__

    def no_paramiko(name, *a, **kw):
        if name == "paramiko":
            raise ImportError("No module named 'paramiko'")
        return real(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_paramiko)
    with pytest.raises(StorageError, match=r"sftp extra: uv sync --extra sftp"):
        sftpmod._paramiko()
    assert "uv sync --extra sftp" in (storage.available("sftp") or "")


# FTP


def test_ftps_list_download_upload_rename(monkeypatch, ctx, tmp_path):
    st = Store()
    monkeypatch.setattr(ftpmod.ftplib, "FTP_TLS", fake_ftp_class(st, tls=True))
    monkeypatch.setenv("FTP_PW", "pw-2")
    conns(
        ftp={
            "type": "ftp",
            "host": "ftp.contoso.com",
            "user": "u",
            "password": "env:FTP_PW",
            "tls": "explicit",
        }
    )
    st.files["/drop/a.csv"] = b"a"
    st.files["/drop/old/b.csv"] = b"b"
    fs, path = open_location("/drop/*.csv", "ftp", ctx)
    assert fs.glob(path) == ["/drop/a.csv"]
    assert ("login", "u", "pw-2") in st.calls and ("prot_p",) in st.calls
    local = tmp_path / "a.csv"
    fs.download("/drop/a.csv", local)
    fs.upload(local, "/up/a.csv")
    fs.move("/up/a.csv", "/up/b.csv")
    assert st.files["/up/b.csv"] == b"a"
    assert fs.exists("/up/b.csv") and not fs.exists("/up/a.csv")
    assert ctx.warnings == []


# Azure


def test_blob_sas_and_entra(monkeypatch, ctx, tmp_path):
    st = Store()
    monkeypatch.setattr(azmod, "_blob", lambda: fake_blob_module(st))
    monkeypatch.setenv("SAS", "?sv=2024&sig=x")
    conns(
        landing={
            "type": "azure_blob",
            "auth": "sas",
            "account": "contosodata",
            "password": "env:SAS",
            "container": "landing",
        }
    )
    st.files["in/a.csv"] = b"1"
    st.files["in/deep/b.csv"] = b"2"
    fs, path = open_location("in/*.csv", "landing", ctx)
    assert fs.glob(path) == ["in/a.csv"]
    assert ("client", "https://contosodata.blob.core.windows.net", "sv=2024&sig=x") in st.calls
    local = tmp_path / "t.csv"
    local.write_text("id\n1\n")
    fs.upload(local, "out/t.csv")
    assert st.files["out/t.csv"] == b"id\n1\n"
    fs.move("out/t.csv", "archive/t.csv")
    assert "archive/t.csv" in st.files and "out/t.csv" not in st.files
    # Entra: the profile's credential
    fs2, p2 = open_location("azure://raw@contosodata/x.csv", None, ctx)
    assert st.calls[-2][2] is ctx.cred and p2 == "x.csv"  # type: ignore[attr-defined]


def test_adls_account_key_and_rename(monkeypatch, ctx):
    st = Store()
    monkeypatch.setattr(azmod, "_datalake", lambda: fake_datalake_module(st))
    monkeypatch.setenv("ACCOUNT_KEY", "k==")
    conns(
        lake={
            "type": "adls",
            "auth": "account_key",
            "account": "contosolake",
            "password": "env:ACCOUNT_KEY",
        }
    )
    st.files["sales/2024/a.parquet"] = b"p"
    fs, path = open_location(
        "abfss://raw@contosolake.dfs.core.windows.net/sales/**/*.parquet", "lake", ctx
    )
    assert fs.glob(path) == ["sales/2024/a.parquet"]
    assert st.calls[0][1] == "https://contosolake.dfs.core.windows.net"
    assert st.calls[0][2] == {"account_name": "contosolake", "account_key": "k=="}
    fs.move("sales/2024/a.parquet", "done/a.parquet")
    assert ("rename", "sales/2024/a.parquet", "raw/done/a.parquet") in st.calls


# S3


def test_s3_keys_endpoint_and_copy(monkeypatch, ctx, tmp_path):
    st = Store()
    monkeypatch.setattr(s3mod, "_boto3", lambda: fake_boto3(st))
    monkeypatch.setattr(s3mod, "_errors", lambda: (FakeClientError,))
    monkeypatch.setenv("S3_SECRET", "s3cr3t")
    conns(
        minio={
            "type": "s3",
            "auth": "keys",
            "user": "AKIACONTOSO",
            "password": "env:S3_SECRET",
            "region": "eu-west-1",
            "endpoint_url": "https://s3.contoso.local",
        }
    )
    st.files["exports/a.csv"] = b"a"
    st.files["exports/b.csv"] = b"b"
    st.files["exports/x/c.csv"] = b"c"
    fs, path = open_location("s3://contoso-bucket/exports/*.csv", "minio", ctx)
    assert fs.glob(path) == ["exports/a.csv", "exports/b.csv"]
    session_kw = st.calls[0][1]
    assert session_kw == {
        "region_name": "eu-west-1",
        "aws_access_key_id": "AKIACONTOSO",
        "aws_secret_access_key": "s3cr3t",
    }
    assert st.calls[1][2] == {"endpoint_url": "https://s3.contoso.local"}
    assert not fs.exists("exports/nope.csv")
    fs.move("exports/a.csv", "archive/a.csv")
    assert "archive/a.csv" in st.files and "exports/a.csv" not in st.files
    local = tmp_path / "b.csv"
    fs.download("exports/b.csv", local)
    assert local.read_bytes() == b"b"


# SharePoint

GRAPH = "https://graph.microsoft.com/v1.0"


@pytest.fixture
def graph():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as r:
        r.get(f"{GRAPH}/sites/contoso.sharepoint.com:/sites/Finance:").respond(
            json={"id": "site-1"}
        )
        r.get(f"{GRAPH}/sites/site-1/drives").respond(
            json={
                "value": [
                    {"id": "drv-x", "name": "Other", "webUrl": "https://x/Other"},
                    {
                        "id": "drv-1",
                        "name": "Documents",
                        "webUrl": "https://contoso.sharepoint.com/sites/Finance/Shared%20Documents",
                    },
                ]
            }
        )
        yield r


def test_sharepoint_list_download_upload_move(graph, ctx, tmp_path):
    root = f"{GRAPH}/drives/drv-1/root"
    graph.get(f"{root}:/in:/children", params={"page": "2"}).respond(
        json={"value": [{"name": "b.txt", "file": {}}]}
    )
    graph.get(f"{root}:/in:/children").respond(
        json={
            "value": [{"name": "a.csv", "file": {}}, {"name": "old", "folder": {}}],
            "@odata.nextLink": f"{root}:/in:/children?page=2",
        }
    )
    graph.get(f"{root}:/in/a.csv:/content").respond(content=b"id\n1\n")
    put = graph.put(f"{root}:/out/r.csv:/content").respond(201, json={})
    patch = graph.patch(f"{root}:/in/a.csv:").respond(200, json={})
    fs, path = open_location(
        "sharepoint://contoso.sharepoint.com/sites/Finance/Shared Documents/in/*.csv", None, ctx
    )
    assert path == "in/*.csv"
    assert fs.glob(path) == ["in/a.csv"]
    local = tmp_path / "a.csv"
    fs.download("in/a.csv", local)
    assert local.read_bytes() == b"id\n1\n"
    fs.upload(local, "out/r.csv")
    assert put.calls.last.request.content == b"id\n1\n"
    assert put.calls.last.request.headers["Authorization"] == "Bearer graph-token"
    fs.move("in/a.csv", "done/a.csv")
    body = patch.calls.last.request.read()
    assert b'"name":"a.csv"' in body.replace(b" ", b"") and b"root:/done" in body
    assert ctx.cred.scopes[0] == "https://graph.microsoft.com/.default"  # type: ignore[attr-defined]


def test_sharepoint_connection_with_site_name_url(graph, ctx):
    conns(fin={"type": "sharepoint", "site": "contoso.sharepoint.com/sites/Finance"})
    graph.get(f"{GRAPH}/drives/drv-1/root:/x.csv:").respond(404, json={"error": {"message": "nf"}})
    fs, path = open_location("x.csv", "fin", ctx)
    assert not fs.exists(path)
    fs2, p2 = open_location("sharepoint://Finance/Documents/x.csv", "fin", ctx)
    assert p2 == "x.csv" and not fs2.exists(p2)


# File actions


def test_transfer_between_stores_with_policies(monkeypatch, ctx, tmp_path):
    st = Store()
    monkeypatch.setattr(s3mod, "_boto3", lambda: fake_boto3(st))
    monkeypatch.setattr(s3mod, "_errors", lambda: (FakeClientError,))
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "a.csv").write_text("a")
    (tmp_path / "out" / "b.csv").write_text("b")
    st.files["drop/b.csv"] = b"old"
    act = FileAction.model_validate(
        {"action": "copy", "from": "out/*.csv", "to": "s3://contoso-bucket/drop/"}
    )
    plan = run_action(act, ctx, dry_run=True)
    assert plan[0].startswith("would copy") and plan[1].startswith("would fail")
    assert "drop/a.csv" not in st.files
    with pytest.raises(TransferError, match="exists"):
        run_action(act, ctx)
    skip = act.model_copy(update={"if_exists": "skip"})
    lines = run_action(skip, ctx)
    assert st.files["drop/b.csv"] == b"old" and lines[1].startswith("skip")
    move = act.model_copy(update={"action": "move", "if_exists": "overwrite"})
    run_action(move, ctx)
    assert st.files["drop/b.csv"] == b"b" and not (tmp_path / "out" / "a.csv").exists()
    gone = FileAction.model_validate({"action": "copy", "from": "nothing/*.csv", "to": "x/"})
    with pytest.raises(TransferError, match="nothing matches"):
        run_action(gone, ctx)
    assert "nothing to do" in run_action(gone.model_copy(update={"if_missing": "ignore"}), ctx)[0]
    delete = FileAction.model_validate(
        {"action": "delete", "from": "s3://contoso-bucket/drop/*.csv"}
    )
    assert len(run_action(delete, ctx)) == 2 and not st.files


def test_http_transport_unused_for_storage():
    # SharePoint uses httpx; make sure the fake transport hook exists for embedding callers.
    assert StorageContext(
        http_transport=httpx.MockTransport(lambda r: httpx.Response(200))
    ).http_transport
