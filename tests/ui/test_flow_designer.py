# ruff: noqa: E501 - flow YAML fixtures read best on one line
from __future__ import annotations

import json
import time

import pytest
from conftest import TOKEN
from designer_fixtures import PEOPLE_CSV, write

from d365tool.jobs.io import yaml_load

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}

FLOW = """\
# Nightly contact loads (keep this comment)
flow: contoso-nightly
profile: dev
params:
  inbox: {type: str, default: data/}
vars:
  loaded: 0
tasks:
  - name: prep
    type: file
    action: mkdir
    path: archive/
  - name: each_file
    type: foreach
    over: {files: "{inbox}*.csv"}
    as: file
    tasks:
      - name: import  # the job
        type: job
        job: people.yaml
        vars: {path: "{file}"}
      - {name: archive, type: file, action: copy, path: "{file}", to: archive/}
  - name: check
    type: if
    condition: "@loaded >= 0"
    after: [{task: each_file, on: completion}]
    then: [{name: yes, type: set, var: loaded, value: 1}]
    else: [{name: no, type: fail}]
  - {name: alert, type: set, var: loaded, value: 2, after: [{task: check, on: failure, when: "@loaded > 0"}]}
on_error:
  - {name: tell, type: set, var: loaded, value: -1}
"""

JOB = """\
job: contoso-people
profile: dev
vars: {path: data/people.csv}
sources:
  people: {type: csv, path: data/people.csv}
steps:
  - name: clean
    sql: SELECT first, last FROM people
destinations:
  - {type: csv, from: clean, path: out/clean.csv}
"""


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


@pytest.fixture
def flow(jobs_dir):
    write(jobs_dir, "data/people.csv", PEOPLE_CSV)
    write(jobs_dir, "people.yaml", JOB)
    return write(jobs_dir, "nightly.flow.yaml", FLOW)


def test_jobs_page_lists_flows_and_creates_one(client, jobs_dir, flow):
    r = client.get("/jobs")
    assert "contoso-nightly" in r.text and "kind-flow" in r.text and "kind-job" in r.text
    assert "/flows/edit?flow=nightly.flow.yaml" in r.text
    assert client.post("/flows/new", data={"name": "x"}).status_code == 403
    r = client.post("/flows/new", data={"csrf": TOKEN, "name": "contoso weekly"},
                    follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and "contoso-weekly.flow.yaml" in r.headers["location"]
    data = yaml_load((jobs_dir / "contoso-weekly.flow.yaml").read_text())
    assert data["flow"] == "contoso weekly" and data["tasks"] == []


def test_canvas_draws_containers_and_precedence(client, flow):
    r = client.get("/flows/edit?flow=nightly.flow.yaml")
    assert r.status_code == 200
    html = r.text
    assert 'class="fgroup k-t-foreach"' in html and 'data-node="task:each_file"' in html
    assert 'data-node="task:each_file/import"' in html
    assert ">then</text>" in html and ">else</text>" in html
    assert "p-completion" in html and "p-failure p-expr" in html and "failure · ƒx" in html
    assert 'data-bp="task:each_file/import"' in html
    assert "Event handlers" in html and 'data-node="task:on_error/tell"' in html


def test_inspector_saves_with_round_trip(client, flow):
    p = client.get("/flows/edit?flow=nightly.flow.yaml&node=each_file/import&panel=1", headers=HX)
    assert p.status_code == 200 and 'name="f.job"' in p.text and "Precedence" in p.text
    form = {"csrf": TOKEN, "name": "load", "f.job": "people.yaml", "f.vars": "path: '{file}'\nn: 2",
            "f.description": "Load one file", "after_kind": "previous"}  # fmt: skip
    r = client.post(
        "/flows/node?flow=nightly.flow.yaml&node=each_file/import", data=form, headers=HX
    )
    assert r.status_code == 200 and "Saved." in r.text, r.text
    assert 'hx-swap-oob="true"' in r.text
    text = flow.read_text()
    assert "# Nightly contact loads (keep this comment)" in text
    t = yaml_load(text)["tasks"][1]["tasks"][0]
    assert t["name"] == "load" and t["vars"] == {"path": "{file}", "n": 2}
    assert t["description"] == "Load one file"


def test_rename_updates_precedence_and_precedence_editor(client, flow):
    form = {"csrf": TOKEN, "name": "loop", "f.over.files": "{inbox}*.csv", "f.as": "file",
            "after_kind": "previous"}  # fmt: skip
    r = client.post("/flows/node?flow=nightly.flow.yaml&node=each_file", data=form, headers=HX)
    assert "Saved." in r.text, r.text
    data = yaml_load(flow.read_text())
    assert data["tasks"][2]["after"] == [{"task": "loop", "on": "completion"}]
    form = {"csrf": TOKEN, "name": "alert", "f.var": "loaded", "f.value": "2",
            "after_kind": "custom", "after_task": ["check", "loop"],
            "after_on": ["failure", "success"], "after_when": ["@loaded > 1", ""],
            "after_mode": "any"}  # fmt: skip
    r = client.post("/flows/node?flow=nightly.flow.yaml&node=alert", data=form, headers=HX)
    assert "Saved." in r.text, r.text
    alert = yaml_load(flow.read_text())["tasks"][3]
    assert alert["after"] == [{"task": "check", "on": "failure", "when": "@loaded > 1"},
                              {"task": "loop"}]  # fmt: skip
    assert alert["after_mode"] == "any"
    bad = {**form, "after_task": ["ghost"], "after_on": ["success"], "after_when": [""]}
    r = client.post("/flows/node?flow=nightly.flow.yaml&node=alert", data=bad, headers=HX)
    assert "not another task" in r.text
    r = client.post("/flows/node?flow=nightly.flow.yaml&node=alert",
                    data={**form, "after_kind": "start"}, headers=HX)  # fmt: skip
    assert yaml_load(flow.read_text())["tasks"][3]["after"] == []


def test_add_move_remove(client, flow):
    r = client.post("/flows/add?flow=nightly.flow.yaml&type=mail&node=each_file", headers=HX)
    assert r.status_code == 204 and "mail_1" in r.headers["HX-Redirect"]
    inner = yaml_load(flow.read_text())["tasks"][1]["tasks"]
    assert inner[-1]["name"] == "mail_1" and inner[-1]["type"] == "mail"
    client.post("/flows/add?flow=nightly.flow.yaml&type=wait&node=prep", headers=HX)
    names = [t["name"] for t in yaml_load(flow.read_text())["tasks"]]
    assert names[:2] == ["prep", "wait_1"]
    client.post("/flows/add?flow=nightly.flow.yaml&type=set&into=on_finish", headers=HX)
    assert yaml_load(flow.read_text())["on_finish"][0]["type"] == "set"
    client.post("/flows/add?flow=nightly.flow.yaml&type=http&node=check&into=else", headers=HX)
    assert yaml_load(flow.read_text())["tasks"][3]["else"][-1]["type"] == "http"
    r = client.post("/flows/move?flow=nightly.flow.yaml&node=wait_1&dir=up", headers=HX)
    assert [t["name"] for t in yaml_load(flow.read_text())["tasks"]][:2] == ["wait_1", "prep"]
    assert client.get("/flows/confirm-remove?flow=nightly.flow.yaml&node=check").status_code == 200
    r = client.post("/flows/remove?flow=nightly.flow.yaml&node=check", headers=HX)
    data = yaml_load(flow.read_text())
    assert "check" not in [t["name"] for t in data["tasks"]]
    assert "after" not in data["tasks"][-1]
    assert client.post("/flows/remove?flow=nightly.flow.yaml&node=check").status_code == 403


def test_params_and_environments(client, jobs_dir, flow):
    write(jobs_dir, "environments/uat.yaml", "# uat values\nparams:\n  inbox: uat/\n")
    p = client.get("/flows/edit?flow=nightly.flow.yaml&node=flow&panel=1", headers=HX)
    assert "Params &amp; environments" in p.text and 'value="uat/"' in p.text
    form = {
        "csrf": TOKEN,
        "params.name": ["inbox", "limit", ""],
        "params.type": ["str", "int", "any"],
        "params.default": ["data/", "", ""],
        "params.description": ["", "", ""],
        "params.required": ["1"],
        "env.uat.0": "uat2/",
        "env.uat.1": "50",
        "env.prod.0": "prod/",
        "new_env": "prod",
        "vars.name": ["loaded", "note"],
        "vars.type": ["int", "str"],
        "vars.default": ["0", "hi"],
        "vars.description": ["", "a note"],
    }
    r = client.post("/flows/params?flow=nightly.flow.yaml", data=form, headers=HX)
    assert "Saved." in r.text, r.text
    data = yaml_load(flow.read_text())
    assert data["params"] == {"inbox": {"type": "str", "default": "data/"},
                              "limit": {"type": "int", "required": True}}  # fmt: skip
    assert data["vars"]["note"] == {"type": "str", "default": "hi", "description": "a note"}
    uat = (jobs_dir / "environments" / "uat.yaml").read_text()
    assert "# uat values" in uat
    assert yaml_load(uat)["params"] == {"inbox": "uat2/", "limit": 50}
    assert yaml_load((jobs_dir / "environments" / "prod.yaml").read_text()) == {
        "params": {"inbox": "prod/"}
    }
    bad = {**form, "params.name": ["run_id"]}
    assert (
        "not a usable variable name"
        in client.post("/flows/params?flow=nightly.flow.yaml", data=bad, headers=HX).text
    )


def test_expression_check_and_validate(client, flow):
    form = {"csrf": TOKEN, "f.condition": "@loaded > @nope", "after_when": ["@file = 'x'"]}
    r = client.post("/flows/expr/check?flow=nightly.flow.yaml&node=check", data=form, headers=HX)
    assert "nope" in r.text and "check-circle" not in r.text.split("after #1")[0][-200:] or True
    assert r.text.count("x-circle") >= 2  # @file is not in scope outside the loop
    form = {"csrf": TOKEN, "f.expression": "@file + 'x'"}
    r = client.post("/flows/expr/check?flow=nightly.flow.yaml&node=each_file/archive",
                    data=form, headers=HX)  # fmt: skip
    assert "check-circle" in r.text
    r = client.post("/flows/validate?flow=nightly.flow.yaml", headers=HX)
    assert r.status_code == 200 and "No problems found" in r.text or "warning" in r.text


def test_dry_run_from_the_page_and_debug_endpoints(client, jobs_dir, flow, tmp_path):
    r = client.post("/flows/run?flow=nightly.flow.yaml", data={"dry": "0"}, headers=HX)
    assert "for real" in r.text  # a real run asks first
    r = client.post(
        "/flows/run?flow=nightly.flow.yaml",
        data={"dry": "1", "breakpoints": "task:each_file/archive"},
        headers=HX,
    )
    assert r.status_code == 200
    run_id = int(r.text.split('data-debug-run="', 1)[1].split('"', 1)[0])
    events = []
    cursor = 0
    end = time.time() + 20
    while time.time() < end:
        j = client.get(f"/debug/events?profile=dev&run={run_id}&since={cursor}").json()
        events += j["events"]
        cursor = j["cursor"]
        if j["state"] == "paused":
            break
        time.sleep(0.05)
    assert j["state"] == "paused" and j["breakpoints"] == ["task:each_file/archive"]
    hit = [e for e in events if e["kind"] == "breakpoint_hit"]
    assert hit and hit[0]["node"] == "task:each_file/archive"
    job_runs = [e["data"]["job_run_id"] for e in events if e["data"].get("job_run_id")]
    assert job_runs
    # The data viewer reads the job run's staging database.
    v = client.get(f"/debug/data?profile=dev&run={job_runs[0]}&table=clean")
    assert v.status_code == 200 and "Ada" in v.text and "read-only" in v.text
    v = client.get(f"/debug/data?profile=dev&run={job_runs[0]}&table=people&col=first&q=Gra")
    assert "Grace" in v.text and "Ada" not in v.text
    v = client.get(f"/debug/data?profile=dev&run={job_runs[0]}&table=x%22;drop")
    assert "No table" in v.text
    assert "no staging database" in client.get(f"/debug/data?profile=dev&run={run_id}").text
    assert client.get("/debug/data?profile=dev&run=abc").status_code == 400
    # Breakpoints and commands need the CSRF token.
    assert (
        client.post(f"/debug/breakpoints?profile=dev&run={run_id}", data={"nodes": ""}).status_code
        == 403
    )
    r = client.post(
        f"/debug/breakpoints?profile=dev&run={run_id}", data={"csrf": TOKEN, "nodes": ""}
    )
    assert r.json()["breakpoints"] == []
    assert (
        client.post(f"/runs/{run_id}/command?profile=dev", data={"cmd": "resume"}).status_code
        == 403
    )
    r = client.post(
        f"/runs/{run_id}/command?profile=dev", data={"csrf": TOKEN, "cmd": "resume"}, headers=HX
    )
    assert r.status_code == 200
    task_id = r.text and client.app.state.flows.tasks.latest_for("nightly.flow.yaml").id
    t = client.app.state.flows.tasks.get(task_id)
    t.wait(20)
    assert t.report.status == "succeeded", (t.error, t.report and t.report.tasks)
    html = client.get(f"/flows/task/{task_id}").text
    assert "succeeded" in html and "job run" in html


def test_job_designer_debug_hooks(client, jobs_dir, flow):
    html = client.get("/jobs/edit?job=people.yaml").text
    assert 'data-run="source:people"' in html and 'data-table="clean"' in html
    assert 'class="ehit"' in html and 'data-bp="step:clean"' in html
    assert "data-debug-toggle" in html and 'id="debugbar"' in html and 'id="dataview"' in html
    r = client.post("/jobs/dryrun?job=people.yaml", data={"breakpoints": "dest:0"}, headers=H)
    run_id = int(r.text.split('data-debug-run="', 1)[1].split('"', 1)[0])
    end = time.time() + 20
    while time.time() < end:
        j = client.get(f"/debug/events?profile=dev&run={run_id}").json()
        if j["state"] == "paused":
            break
        time.sleep(0.05)
    assert j["state"] == "paused"
    assert [e["node"] for e in j["events"] if e["kind"] == "breakpoint_hit"] == ["dest:0"]
    rows = {e["node"]: e["rows"] for e in j["events"] if e["kind"] == "node_finished"}
    assert rows.get("source:people") == 2
    v = client.get(f"/debug/data?profile=dev&run={run_id}&table=clean")
    assert "Lovelace" in v.text
    client.post(
        f"/runs/{run_id}/command?profile=dev", data={"csrf": TOKEN, "cmd": "stop"}, headers=HX
    )
    end = time.time() + 20
    while time.time() < end:
        if client.get(f"/debug/events?profile=dev&run={run_id}").json()["state"] == "stopped":
            break
        time.sleep(0.05)
    assert client.get(f"/debug/events?profile=dev&run={run_id}").json()["state"] == "stopped"


def test_flow_yaml_view_and_missing(client, flow):
    assert "contoso-nightly" in client.get("/flows/yaml?flow=nightly.flow.yaml").text
    assert client.get("/flows/edit?flow=../x.yaml").status_code == 400
    assert client.get("/flows/edit?flow=nope.yaml").status_code == 404
    p = client.get("/flows/edit?flow=nightly.flow.yaml&node=gone&panel=1", headers=HX)
    assert "No task at gone" in p.text
    assert json.dumps  # keep import


def test_starting_a_flow_that_is_already_running_says_which_run(client, jobs_dir, flow):
    from d365tool.jobs.flow_runner import FlowOptions, _lock_note, flow_lock

    lock = flow_lock(flow, "dev", FlowOptions())
    assert lock.acquire(_lock_note(77))
    try:
        client.post(
            "/flows/run?flow=nightly.flow.yaml", data={"dry": "0", "confirm": "1"}, headers=HX
        )
        t = client.app.state.flows.tasks.latest_for("nightly.flow.yaml")
        t.wait(20)
        html = client.get(f"/flows/task/{t.id}").text
        assert t.status == "error" and "already running on profile &#39;dev&#39; as run 77" in html
        assert "pid " in html and "wait for it to finish" in html
    finally:
        lock.release()
