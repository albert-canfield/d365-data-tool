"""Flow tasks send nothing that could change data through a read-only data connection."""

from __future__ import annotations

import httpx
import pytest
from flowfixtures import FakeServices, run

from d365tool.config import DataConnection, DataConnectionKind, save_data_connections
from d365tool.jobs.flow_models import Flow
from d365tool.jobs.flow_validate import validate_flow


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))


def _conns(allow_writes: bool = False) -> None:
    save_data_connections(
        {
            "contoso_api": DataConnection(
                kind=DataConnectionKind.HTTP,
                base_url="https://api.contoso.com/",
                allow_writes=allow_writes,
            ),
            "contoso_smtp": DataConnection(
                kind=DataConnectionKind.SMTP, host="smtp.contoso.com", auth="none"
            ),
            "contoso_sql": DataConnection(
                kind=DataConnectionKind.SQLSERVER, connection="Driver=x;Server=y"
            ),
            "contoso_sftp": DataConnection(
                kind=DataConnectionKind.SFTP, host="sftp.contoso.com", auth="agent", user="u"
            ),
        }
    )


def _services(tmp_path, seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        return httpx.Response(200, json={"ok": True})

    svc = FakeServices(tmp_path)
    svc.http_transport = httpx.MockTransport(handler)
    return svc


FLOW = """
flow: x
tasks:
  - {name: post, type: http, method: POST, connection: contoso_api, url: load, json: {a: 1}}
"""


def test_a_post_through_a_read_only_connection_fails_and_sends_nothing(tmp_path):
    _conns()
    seen: list[str] = []
    rep = run(FLOW, tmp_path, services=_services(tmp_path, seen))
    assert seen == []
    assert rep.status == "failed" and rep.tasks["post"].status == "failed"
    assert "data connection 'contoso_api' is read-only" in rep.tasks["post"].message


def test_a_post_goes_through_once_writes_are_allowed(tmp_path):
    _conns(allow_writes=True)
    seen: list[str] = []
    rep = run(FLOW, tmp_path, services=_services(tmp_path, seen))
    assert rep.status == "succeeded", rep.tasks
    assert seen == ["POST"]


def test_a_get_and_a_dry_run_are_unaffected(tmp_path):
    _conns()
    seen: list[str] = []
    svc = _services(tmp_path, seen)
    rep = run(FLOW, tmp_path, services=svc, dry_run=True)
    assert rep.status == "succeeded" and seen == []
    rep = run(
        "flow: x\ntasks: [{name: get, type: http, connection: contoso_api, url: status}]",
        tmp_path,
        services=svc,
    )
    assert rep.status == "succeeded" and seen == ["GET"]


def test_mail_sql_and_file_tasks_are_refused(tmp_path):
    _conns()
    (tmp_path / "a.csv").write_text("x", encoding="utf-8")
    svc = FakeServices(tmp_path)
    svc.kinds["contoso_sql"] = "sqlserver"
    rep = run(
        """
flow: x
tasks:
  - {name: mail, type: mail, connection: contoso_smtp, to: ops@contoso.com, subject: s}
  - {name: update, type: sql, connection: contoso_sql, query: "UPDATE t SET a = 1", after: []}
  - {name: select, type: sql, connection: contoso_sql, query: "SELECT count(*) FROM t", after: []}
  - name: upload
    type: file
    action: copy
    path: a.csv
    to: in/
    to_connection: contoso_sftp
    after: []
""",
        tmp_path,
        services=svc,
    )
    tasks = rep.tasks
    assert svc.mails == [] and "contoso_smtp' is read-only" in tasks["mail"].message
    assert "contoso_sql' is read-only" in tasks["update"].message
    assert tasks["select"].status == "succeeded"
    assert [q[2] for q in svc.sql] == ["SELECT count(*) FROM t"]
    assert "contoso_sftp' is read-only" in tasks["upload"].message


def test_validation_warns_about_tasks_on_read_only_connections(tmp_path):
    _conns()
    flow = Flow.model_validate(
        {
            "flow": "x",
            "tasks": [
                {"name": "post", "type": "http", "method": "POST", "connection": "contoso_api",
                 "url": "load"},
                {"name": "get", "type": "http", "connection": "contoso_api", "url": "status"},
            ],
        }
    )  # fmt: skip
    found = validate_flow(flow, base_dir=tmp_path, connections={"contoso_api": "http"})
    warned = [f.where for f in found if "is read-only" in f.message]
    assert warned == ["post"]
