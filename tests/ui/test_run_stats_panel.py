"""The Running stats panel: designer and flow tasks, the run page, and its rendering."""

from __future__ import annotations

import time

import pytest
from conftest import TOKEN
from designer_fixtures import wait_task, write

from d365tool.jobs.control import StoreRunControl
from d365tool.jobs.execution import RunEvent, RunState
from d365tool.jobs.runstats import RunStats, present
from d365tool.store import open_store
from d365tool.ui.flowdesigner import FlowTask
from d365tool.ui.tasks import Task

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}

LOCAL_JOB = """\
job: contoso-copy
profile: dev
sources:
  people:
    type: csv
    path: data/people.csv
steps:
- name: clean
  sql: SELECT id, trim(name) AS name FROM people
destinations:
- type: csv
  name: copy
  from: clean
  path: out/people.csv
"""


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


def feed_running(stats: RunStats, run_id: int = 0) -> None:
    now = time.time()

    def e(kind: str, dt: float, node: str | None = None, **kw) -> RunEvent:
        return RunEvent(run_id=run_id, kind=kind, ts=now - 5 + dt, node=node, **kw)

    stats.feed_all(
        [
            e("run_started", 0, data={"nodes": ["source:people", "step:clean", "dest:copy"]}),
            e("node_started", 0, "source:people"),
            e("node_progress", 1, "source:people", rows=10_000, total=500_000,
              data={"phase": "read", "estimate": True}),
            e("node_progress", 4, "source:people", rows=40_000, total=500_000,
              data={"phase": "read", "estimate": True}),
        ]
    )  # fmt: skip


def running_task(client, n_log: int = 0) -> Task:
    t = Task(id="t0ad", kind="run", ref="big.yaml", job_name="big", profile="dev", text_hash="")
    feed_running(t.stats)
    for i in range(n_log):
        t.event(f"line {i}")
    client.app.state.designer.tasks._tasks[t.id] = t
    return t


def test_running_task_stats_fragment(client):
    running_task(client)
    r = client.get("/jobs/task/t0ad/stats", headers=HX)
    assert r.status_code == 200
    html = r.text
    assert "Running stats" in html and "Reading source people" in html
    assert 'hx-get="/jobs/task/t0ad/stats"' in html and 'hx-trigger="every 1s"' in html
    assert html.count('aria-live="polite"') == 1
    assert "40,000" in html and "≈ 500,000" in html and "rstats-bar" in html
    assert html.index("source") < html.index("step") < html.index("dest")
    assert "HX-Retarget" not in r.headers


def test_running_task_stats_json(client):
    running_task(client)
    j = client.get("/jobs/task/t0ad/stats?format=json").json()
    assert j["done"] is False and j["live"] is True and j["state"] == "running"
    assert j["rows_read"] == 40_000 and j["stage"] == "Reading source people"
    assert [n["status"] for n in j["nodes"]] == ["running", "waiting", "waiting"]
    assert j["nodes"][0]["estimate"] is True and j["nodes"][0]["total"] == 500_000
    assert j["rate"] == pytest.approx(30_000 / 4, rel=0.3)
    assert j["eta"] and j["eta_text"].startswith("≈ ")


def test_task_card_keeps_the_log_collapsed_and_short(client):
    running_task(client, n_log=120)
    html = client.get("/jobs/task/t0ad").text
    assert "Running stats" in html
    assert '<details class="runlog" aria-live="off">' in html and "last 50 lines" in html
    assert "line 119" in html and "line 69" not in html
    assert "every 2s [this.closest('details').open]" in html
    log = client.get("/jobs/task/t0ad/log").text
    assert log.count("\n") == 50 and log.startswith("line 70")


def test_finished_task_replaces_its_card(client):
    t = running_task(client)
    t.status, t.error = "error", "RuntimeError: boom"
    r = client.get("/jobs/task/t0ad/stats", headers=HX)
    assert r.headers["HX-Retarget"] == "#task-t0ad" and r.headers["HX-Reswap"] == "outerHTML"
    assert 'id="task-t0ad"' in r.text and "boom" in r.text
    assert 'hx-trigger="every 1s"' not in r.text


def test_designer_run_ends_with_a_summary_above_the_results(client, jobs_dir):
    rows = "\n".join(f"{i}, Person {i}" for i in range(300))
    write(jobs_dir, "data/people.csv", "id,name\n" + rows + "\n")
    write(jobs_dir, "copy.yaml", LOCAL_JOB)
    r = client.post("/jobs/dryrun?job=copy.yaml", headers=H)
    assert r.status_code == 200
    task_id = r.text.split('id="task-', 1)[1].split('"', 1)[0]
    html = wait_task(client, task_id)
    assert "Run summary" in html and "Running stats" not in html
    assert html.index("Run summary") < html.index("<th>Destination</th>")
    assert "Average" in html and 'aria-live="polite"' not in html
    j = client.get(f"/jobs/task/{task_id}/stats?format=json").json()
    assert j["done"] and j["finished"] and j["rows_read"] == 300
    assert [n["id"] for n in j["nodes"]] == ["source:people", "step:clean", "dest:copy"]
    assert {n["status"] for n in j["nodes"]} == {"done"} and j["avg_rate"] > 0


def test_flow_task_stats(client):
    t = FlowTask("f1a", "nightly.flow.yaml", "nightly", "dev", False, None)
    t.stats.feed_all(
        [
            RunEvent(run_id=0, kind="run_started", data={"nodes": ["task:prep", "task:load"]}),
            RunEvent(run_id=0, kind="node_started", node="task:load"),
            RunEvent(run_id=0, kind="node_started", node="task:load/source:people"),
            RunEvent(run_id=0, kind="node_progress", node="task:load/source:people", rows=900),
        ]
    )
    client.app.state.flows.tasks._tasks[t.id] = t
    r = client.get("/flows/task/f1a/stats", headers=HX)
    assert r.status_code == 200
    assert "Reading source people (load)" in r.text and 'hx-get="/flows/task/f1a/stats"' in r.text
    card = client.get("/flows/task/f1a").text
    assert "Running stats" in card and 'id="ftask-f1a-stats"' in card
    t.status = "error"
    done = client.get("/flows/task/f1a/stats", headers=HX)
    assert done.headers["HX-Retarget"] == "#ftask-f1a"


def test_run_page_stats_live_then_final(client):
    with open_store("dev") as store:
        ctl = StoreRunControl.start(store, "job", "big", heartbeat=False)
        rid = int(ctl.run_id)
        now = time.time()
        for e in [
            RunEvent(run_id=rid, kind="run_started", ts=now - 3,
                     data={"nodes": ["source:people", "dest:load"]}),
            RunEvent(run_id=rid, kind="node_started", ts=now - 3, node="dest:load"),
            RunEvent(run_id=rid, kind="node_progress", ts=now - 1, node="dest:load", rows=2500,
                     total=10_000, data={"phase": "write"}),
        ]:  # fmt: skip
            ctl.emit(e)
        ctl.flush()
        try:
            r = client.get(f"/runs/{rid}/stats?profile=dev")
            assert r.status_code == 200
            assert "Running stats" in r.text and "Writing to destination load" in r.text
            assert f'hx-get="/runs/{rid}/stats?profile=dev"' in r.text
            assert 'hx-trigger="every 1s"' in r.text and "25%" in r.text
            j = client.get(f"/runs/{rid}/stats?profile=dev&format=json").json()
            assert j["written"] == 2500 and j["state"] == "running" and j["live"]
            ctl.command("pause")
            assert client.get(f"/runs/{rid}/stats?profile=dev&format=json").json()["state"] == (
                "pausing"
            )
            ctl.command("resume")
            page = client.get(f"/runs/{rid}?profile=dev").text
            assert f'id="run-{rid}-stats"' in page and "Running stats" in page
            ctl.emit(
                RunEvent(
                    run_id=rid, kind="node_finished", node="dest:load", rows=10_000,
                    data={"written": 10_000, "failed": 3},
                )
            )  # fmt: skip
            ctl.emit(RunEvent(run_id=rid, kind="run_finished", data={"status": "ok"}))
            store.finish_run(rid, "ok", rows_read=10_000, rows_written=10_000, rows_failed=3)
            ctl.finish(RunState.SUCCEEDED)
        finally:
            ctl.close()
    r = client.get(f"/runs/{rid}/stats?profile=dev")
    assert "Run summary" in r.text and "hx-trigger" not in r.text
    j = client.get(f"/runs/{rid}/stats?profile=dev&format=json").json()
    assert j["finished"] and j["written"] == 10_000 and j["failed"] == 3
    page = client.get(f"/runs/{rid}?profile=dev").text
    assert "Run summary" in page


def test_run_page_without_events_has_no_panel(client):
    with open_store("dev") as store:
        rid = store.start_run("query", "x")
        store.finish_run(rid, "ok")
    page = client.get(f"/runs/{rid}?profile=dev").text
    assert "rstats" not in page


def render(client, stats, **kw) -> str:
    env = client.app.state.ui.templates.env
    return env.get_template("_run_stats.html").render(stats=stats, **kw)


def test_template_running_and_finished_states(client):
    s = RunStats()
    feed_running(s)
    html = render(client, present(s.snapshot()), sid="x", poll="/p")
    assert 'id="x-stats"' in html and 'hx-trigger="every 1s"' in html
    assert "ETA" in html and "Throughput" in html and "spinner" in html
    assert html.count('aria-live="polite"') == 1
    s.feed(RunEvent(run_id=0, kind="node_finished", node="source:people", rows=480_000))
    s.feed(RunEvent(run_id=0, kind="run_finished", data={"status": "completed_with_errors"}))
    html = render(client, present(s.snapshot()), sid="x", poll="/p")
    assert "Run summary" in html and "hx-trigger" not in html and "polite" not in html
    assert "completed with errors" in html and "480,000" in html and "ETA" not in html
    assert "badge bad" in html
