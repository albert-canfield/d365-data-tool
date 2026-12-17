"""Every route answers bad input with a clear 4xx (or a page), never a 500 or a traceback.

GET routes are called with no parameters, with junk ones (unknown refs, `..` paths, huge
strings, unknown environments) and with job / flow refs naming broken files (invalid YAML,
empty, binary, cloud-only). Form endpoints are posted with missing and garbage fields and a
valid CSRF token. Dataverse is offline: every request fails to connect.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from cloud_fixtures import pretend_dataless
from conftest import TOKEN
from engine.conftest import FakeTokens
from starlette.routing import Route
from starlette.testclient import TestClient

from d365tool.client import DataverseClient
from d365tool.ui import schedules
from d365tool.ui.app import create_app

HUGE = "x" * 20000
PATH_VALUES = {
    "run_id": "999",
    "call_id": "999",
    "task_id": "nope",
    "entity": "nosuchtable",
    "name": "nope",
    "page": "nope",
    "unique": "nope",
    "token": "nope",
    "fname": "run.log",
    "plan_id": "nope",
    "topic": "nope",
}
JUNK_PARAMS: list[dict[str, str]] = [
    {},
    {
        "job": "../../etc/passwd.yaml",
        "flow": "../outside.yaml",
        "profile": "no-such-env",
        "project": "nope",
        "path": "../../..",
        "ref": "jobs:../../x",
        "node": "step:99",
        "entity": "nosuchtable",
        "q": "%%%",
        "page": "-3",
        "ev_page": "abc",
        "ops_page": "abc",
        "rej_page": "abc",
        "run": "abc",
        "since": "abc",
        "v": "nope",
        "a": "nope",
        "b": "nope",
        "dest": "9",
        "i": "abc",
        "task": "nope",
        "scope": "project",
        "cron": "not a cron",
        "envs": "nope",
        "fmt": "nope",
        "table": "nope",
        "folder": "../../..",
        "deep": "1",
    },
    {
        "job": "/etc/passwd",
        "flow": "C:\\Windows\\x.yaml",
        "profile": HUGE,
        "q": HUGE,
        "folder": HUGE,
    },
    {"job": "\x00.yaml", "flow": "~/x.yaml", "path": "\x00", "node": HUGE},
    {"job": "@nope/x.yaml", "flow": "@nope/x.yaml", "project": "../..", "folder": "@nope/x"},
    {"folder": "@", "deep": "nope"},
]
BROKEN = {
    "invalid.yaml": "job: [unclosed\n  - : :\n",
    "empty.yaml": "",
    "list.yaml": "- just\n- a list\n",
    "scalar.yaml": "hello\n",
    "badjob.yaml": "job: bad\nsources: 5\nsteps: nope\ndestinations: {x: 1}\n",
    "badflow.yaml": "flow: bad\ntasks: 5\n",
}
GOOD_JOB = """\
job: contoso-load
profile: dev
sources:
  input: {type: csv, path: data/load.csv}
destinations:
- {entity: contact, from: input, action: create, columns: {}}
"""
GOOD_FLOW = "flow: contoso-flow\ntasks:\n- {name: one, type: job, job: good.yaml}\n"
# Posting to these would start an interactive Microsoft sign-in.
POST_SKIP = {"/welcome/signin"}


@pytest.fixture
def app_client(profiles, jobs_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(schedules, "RUNNER", _no_process)
    monkeypatch.setattr(schedules, "LAUNCHER", lambda argv, out: 4242)
    monkeypatch.setattr(schedules, "OS_NAME", "linux")
    _write_files(jobs_dir)
    pretend_dataless(monkeypatch, {jobs_dir / "cloud.yaml"})
    app = create_app(
        client_factory=lambda p: DataverseClient(
            p, token_provider=FakeTokens(), http2=False, max_retries=0
        ),
        token=TOKEN,
        jobs_dir=jobs_dir,
        logs_dir=tmp_path / "logs",
    )
    import respx

    with respx.mock(assert_all_called=False) as router:
        router.route().mock(side_effect=httpx.ConnectError("offline"))
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c, app, lambda: _write_files(jobs_dir)


def _write_files(jobs_dir: Path) -> None:
    for name, text in BROKEN.items():
        (jobs_dir / name).write_text(text, encoding="utf-8")
    (jobs_dir / "binary.yaml").write_bytes(b"\xff\xfe\x00\x81binary\x00\x9c")
    (jobs_dir / "good.yaml").write_text(GOOD_JOB, encoding="utf-8")
    (jobs_dir / "flow.yaml").write_text(GOOD_FLOW, encoding="utf-8")
    (jobs_dir / "cloud.yaml").write_text(GOOD_JOB, encoding="utf-8")
    (jobs_dir / "data").mkdir(exist_ok=True)
    (jobs_dir / "data" / "load.csv").write_text("a,b\n1,2\n", encoding="utf-8")


def _no_process(*a: Any, **kw: Any) -> Any:
    raise OSError("no scheduler in tests")


def _routes(app: Any, method: str) -> list[Route]:
    return [r for r in app.routes if isinstance(r, Route) and method in (r.methods or ())]


def _url(path: str) -> str:
    return re.sub(r"\{(\w+)(?::\w+)?\}", lambda m: PATH_VALUES.get(m.group(1), "nope"), path)


def _problem(r: httpx.Response) -> str | None:
    if r.status_code >= 500 and r.status_code not in (503, 504):
        return f"status {r.status_code}"
    if "Traceback (most recent call last)" in r.text:
        return "traceback in body"
    return None


FILE_REFS = [
    *BROKEN,
    "binary.yaml",
    "cloud.yaml",
    "good.yaml",
    "flow.yaml",
    "missing.yaml",
]


def test_every_get_route_survives_bad_input(app_client):
    c, app, reset = app_client
    bad: list[str] = []
    for r in _routes(app, "GET"):
        url = _url(r.path)
        variants = [*JUNK_PARAMS, *({"job": f, "flow": f} for f in FILE_REFS)]
        for params in variants:
            for headers in ({}, {"HX-Request": "true"}):
                resp = c.get(url, params=params, headers=headers, follow_redirects=False)
                if why := _problem(resp):
                    shown = {k: v[:40] for k, v in list(params.items())[:2]}
                    bad.append(f"GET {url} {shown} hx={bool(headers)}: {why}")
    assert not bad, "\n".join(bad[:40])


GARBAGE_FORMS: list[dict[str, str]] = [
    {},
    {
        "name": "../../evil",
        "path": "../../..",
        "sql": "SELECT FROM WHERE",
        "fetchxml": "<fetch><entity",
        "text": "job: [",
        "profile": "no-such-env",
        "source": "1 bad",
        "job": "../x.yaml",
        "node": "step:99",
        "type": "nope",
        "cron": "nope",
        "jobs": "../x.yaml",
        "pos": "abc",
        "page": "abc",
        "count": "abc",
        "cmd": "nope",
        "token": "nope",
        "mode": "nope",
        "version": "nope",
        "keep": "abc",
        "entity": "nosuchtable",
        "state": "maybe",
        "url": "not a url",
        "retention_days": "abc",
        "i": "abc",
        "at": "abc",
        "f.name": HUGE,
    },
]


POST_PARAMS: list[dict[str, str]] = [
    {},
    {"job": "good.yaml", "flow": "flow.yaml"},
    {"job": "good.yaml", "node": "source:input", "kind": "step", "type": "csv"},
    {"job": "good.yaml", "node": "dest:0", "i": "0", "kind": "transform", "type": "derive"},
    {"job": "good.yaml", "node": "step:7", "i": "9", "kind": "nope"},
    {"flow": "flow.yaml", "node": "one", "type": "job"},
    {"job": "invalid.yaml", "flow": "badflow.yaml"},
    {"job": "badjob.yaml", "flow": "empty.yaml"},
    {"job": "cloud.yaml", "flow": "cloud.yaml"},
    {"job": "binary.yaml", "flow": "binary.yaml", "profile": "no-such-env"},
    {"folder": "../..", "project": "nope"},
    {"folder": "@nope/x"},
]


def test_every_form_endpoint_survives_garbage(app_client):
    c, app, reset = app_client
    bad: list[str] = []
    for r in _routes(app, "POST"):
        if r.path in POST_SKIP:
            continue
        url = _url(r.path)
        for params in POST_PARAMS:
            for form in GARBAGE_FORMS:
                reset()
                resp = c.post(
                    url,
                    params=params,
                    data={**form, "csrf": TOKEN},
                    headers={"X-CSRF-Token": TOKEN, "HX-Request": "true"},
                    follow_redirects=False,
                )
                if why := _problem(resp):
                    bad.append(f"POST {url} {params} {len(form)} fields: {why}")
    assert not bad, "\n".join(bad[:40])


def test_cloud_only_job_answers_with_a_waiting_page(app_client):
    c, _, _ = app_client
    for url in ("/jobs/edit", "/jobs/code", "/jobs/mapping", "/jobs/history"):
        r = c.get(url, params={"job": "cloud.yaml"})
        assert r.status_code in (503, 200), url
        assert "still downloading" in r.text.lower() or "downloading" in r.text.lower(), url


def test_post_to_missing_paths_is_4xx(app_client):
    c, _, _ = app_client
    r = c.post("/jobs/node", params={"job": "../../x.yaml"}, data={"csrf": TOKEN})
    assert 400 <= r.status_code < 500


def test_sweep_covers_the_routes(app_client):
    _, app, _ = app_client
    assert len(_routes(app, "GET")) > 80
    assert len(_routes(app, "POST")) > 80


def test_url_fills_path_params():
    assert _url("/runs/{run_id:int}/files/{fname}") == "/runs/999/files/run.log"
    assert Path(_url("/x/{other}")).name == "nope"
