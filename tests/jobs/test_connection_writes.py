"""Data connections are read-only until writes are allowed on them: a real run sends nothing
that could change data through a read-only one, a dry run is unaffected."""

from __future__ import annotations

import httpx
import pytest
import respx
import yaml
from connfixtures import go

from d365tool import writeguard
from d365tool.config import (
    DataConnection,
    DataConnectionKind,
    data_connections_path,
    load_data_connections,
    save_data_connections,
)
from d365tool.connectors import http as httpconn
from d365tool.connectors.storage import (
    LocalFileSystem,
    ReadOnlyFileSystem,
    StorageContext,
    StorageError,
)
from d365tool.connectors.storage.transfer import TransferError, run_action
from d365tool.jobs import load_job
from d365tool.jobs.models import FileAction
from d365tool.jobs.runner import JobRefused
from d365tool.jobs.validate import check_structure
from d365tool.jobs.writesummary import job_summary

API = "https://api.contoso.com/v1/"

JOB = """
job: send-orders
sources:
  orders: {type: csv, path: orders.csv}
destinations:
  - type: http
    name: sent
    from: orders
    connection: contoso_api
    url: orders
    retries: 0
"""


def _api(allow_writes: bool = False) -> None:
    save_data_connections(
        {
            "contoso_api": DataConnection(
                kind=DataConnectionKind.HTTP, base_url=API, allow_writes=allow_writes
            )
        }
    )


@pytest.fixture
def orders(workdir):
    (workdir / "orders.csv").write_text("id,total\n1,10\n2,20\n", encoding="utf-8")


def test_saving_leaves_the_key_out_while_writes_are_off(home):
    _api()
    raw = yaml.safe_load(data_connections_path().read_text(encoding="utf-8"))
    assert "allow_writes" not in raw["connections"]["contoso_api"]
    assert load_data_connections()["contoso_api"].allow_writes is False
    _api(allow_writes=True)
    raw = yaml.safe_load(data_connections_path().read_text(encoding="utf-8"))
    assert raw["connections"]["contoso_api"]["allow_writes"] is True
    assert load_data_connections()["contoso_api"].allow_writes is True


async def test_a_read_only_connection_refuses_a_real_run_and_sends_nothing(
    orders, store, client, workdir, tmp_path
):
    _api()
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        route = router.post(API + "orders").mock(return_value=httpx.Response(201))
        with pytest.raises(JobRefused) as err:
            await go(JOB, store, client, workdir, tmp_path)
    assert route.call_count == 0
    assert "data connection 'contoso_api' is read-only" in str(err.value)
    assert "d365 connection set contoso_api --allow-writes" in str(err.value)


async def test_a_real_run_made_dry_by_a_read_only_environment_is_still_refused(
    orders, store, client, workdir, tmp_path
):
    _api()
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        route = router.post(API + "orders").mock(return_value=httpx.Response(201))
        with pytest.raises(JobRefused, match="contoso_api' is read-only"):
            await go(JOB, store, client, workdir, tmp_path, dry_run=True, dry_reason="read_only")
    assert route.call_count == 0


async def test_the_refusal_comes_before_any_destination_writes(
    orders, store, client, workdir, tmp_path
):
    _api()
    job = JOB.replace(
        "destinations:\n",
        "destinations:\n  - {type: csv, from: orders, path: out/written-first.csv}\n",
    )
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        route = router.post(API + "orders").mock(return_value=httpx.Response(201))
        with pytest.raises(JobRefused, match="read-only"):
            await go(job, store, client, workdir, tmp_path)
    assert route.call_count == 0
    assert not (workdir / "out" / "written-first.csv").exists()


async def test_writes_allowed_send(orders, store, client, workdir, tmp_path):
    _api(allow_writes=True)
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(API + "orders").mock(return_value=httpx.Response(201))
        rep = await go(JOB, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    assert route.call_count == 2 and rep.destinations[0].written == 2


async def test_a_dry_run_is_unaffected_and_says_a_real_run_would_be_refused(
    orders, store, client, workdir, tmp_path
):
    _api()
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        route = router.post(API + "orders").mock(return_value=httpx.Response(201))
        rep = await go(JOB, store, client, workdir, tmp_path, dry_run=True)
    assert rep.status == "planned" and route.call_count == 0
    assert any("contoso_api' is read-only" in w for w in rep.destinations[0].warnings)


async def test_send_http_refuses_on_its_own(home):
    _api()
    dest = load_job(JOB).destinations[0]
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        route = router.post(API + "orders").mock(return_value=httpx.Response(201))
        with pytest.raises(httpconn.HttpError, match="read-only"):
            await httpconn.send_http(dest, [{"id": 1}])
        assert route.call_count == 0


async def test_reads_still_go_through_a_read_only_connection(home):
    _api()
    src = load_job(
        "job: j\nsources:\n  o: {type: http, connection: contoso_api, url: orders}\n"
    ).sources["o"]
    with respx.mock(assert_all_mocked=True) as router:
        router.get(API + "orders").mock(return_value=httpx.Response(200, json=[{"id": 1}]))
        res = await httpconn.read_http(src)
    assert res.rows == [{"id": 1}]


def test_validation_and_the_run_summary_warn_before_a_real_run(home, workdir):
    _api()
    job = load_job(JOB)
    findings, _ = check_structure(job, base_dir=workdir)
    assert any(f.level == "warning" and "contoso_api' is read-only" in f.message for f in findings)
    s = job_summary(job, "dev", None)
    assert s.connections == ["contoso_api"]
    assert any("d365 connection set contoso_api --allow-writes" in p for p in s.problems)
    _api(allow_writes=True)
    findings, _ = check_structure(job, base_dir=workdir)
    assert not any("read-only" in f.message for f in findings)
    assert job_summary(job, "dev", None).connections == []


def test_storage_writes_through_a_read_only_connection_are_refused(home, tmp_path):
    save_data_connections(
        {
            "contoso_sftp": DataConnection(
                kind=DataConnectionKind.SFTP, host="sftp.contoso.com", auth="agent", user="u"
            )
        }
    )
    move = FileAction.model_validate(
        {"action": "move", "from": "a.csv", "to": "done/", "connection": "contoso_sftp"}
    )
    with pytest.raises(TransferError, match="contoso_sftp' is read-only"):
        run_action(move, StorageContext(base_dir=tmp_path))

    root = tmp_path / "store"
    root.mkdir()
    (root / "a.csv").write_text("x", encoding="utf-8")
    fs = ReadOnlyFileSystem(LocalFileSystem(root), "refused")
    assert fs.exists("a.csv") and len(fs.glob("*.csv")) == 1
    for call in (
        lambda: fs.upload(root / "a.csv", "b.csv"),
        lambda: fs.delete("a.csv"),
        lambda: fs.move("a.csv", "b.csv"),
        lambda: fs.copy("a.csv", "b.csv"),
        lambda: fs.mkdir("sub"),
    ):
        with pytest.raises(StorageError, match="refused"):
            call()
    assert sorted(p.name for p in root.iterdir()) == ["a.csv"]


def test_what_counts_as_a_write():
    from d365tool.jobs.flow_models import FileTask, HttpTask, SqlTask

    assert writeguard.sql_is_read_only("SELECT id FROM t WHERE note = 'delete me' -- update")
    assert writeguard.sql_is_read_only("with x as (select 1 as n) select n from x;")
    for q in (
        "DELETE FROM t",
        "SELECT * INTO t2 FROM t",
        "SELECT 1; DROP TABLE t",
        "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d",
        "EXEC dbo.refresh",
        "SELECT id FROM t FOR UPDATE",
    ):
        assert not writeguard.sql_is_read_only(q), q
    sql = SqlTask(name="q", type="sql", connection="db", query="UPDATE t SET a = 1")
    assert writeguard.write_connections(sql) == ["db"]
    assert writeguard.write_connections(sql.model_copy(update={"query": "SELECT 1"})) == []
    get = HttpTask(name="h", type="http", url="connection:contoso_api/orders")
    assert writeguard.write_connections(get) == []
    post = get.model_copy(update={"method": "POST"})
    assert writeguard.write_connections(post) == ["contoso_api"]
    copy = FileTask(
        name="f", type="file", action="copy", path="in/a.csv", to="out/", connection="src"
    )
    assert writeguard.write_connections(copy) == ["src"]
    assert writeguard.write_connections(copy.model_copy(update={"to_connection": "dst"})) == ["dst"]
    move = copy.model_copy(update={"action": "move", "to_connection": "dst"})
    assert writeguard.write_connections(move) == ["src", "dst"]


def test_the_cli_switches_writes(home):
    from typer.testing import CliRunner

    from d365tool.cli import app

    _api()
    res = CliRunner().invoke(app, ["connection", "set", "contoso_api", "--allow-writes"])
    assert res.exit_code == 0, res.output
    assert load_data_connections()["contoso_api"].allow_writes is True
    res = CliRunner().invoke(app, ["connection", "set", "contoso_api", "--read-only"])
    assert res.exit_code == 0 and load_data_connections()["contoso_api"].allow_writes is False
    assert CliRunner().invoke(app, ["connection", "set", "nope", "--read-only"]).exit_code != 0
