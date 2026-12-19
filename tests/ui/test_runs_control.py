"""Runs page under run control: live state, pause / resume / stop, resume from checkpoint,
and the run detail (events, checks, reconciliation, accounting, flow tasks)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import TOKEN

from d365tool.jobs.control import _HOST, StoreRunControl
from d365tool.jobs.execution import RunEvent
from d365tool.store import open_store

H = {"x-csrf-token": TOKEN, "hx-request": "true"}


@pytest.fixture
def owned():
    """Controls made in this process (a live engine) that are closed after the test."""
    made: list[StoreRunControl] = []
    yield made
    for c in made:
        c.close()


def start(kind: str, target: str, owned, detail: dict | None = None) -> StoreRunControl:
    with open_store("dev") as s:
        ctl = StoreRunControl.start(s, kind, target, detail=detail, heartbeat=False)
    ctl.store = open_store("dev")
    owned.append(ctl)
    return ctl


def state_of(run_id) -> str:
    with open_store("dev") as s:
        return s.control_get(int(run_id))["state"]


def interrupted(kind: str, target: str, detail: dict | None = None) -> int:
    """A run whose engine is gone (control left INTERRUPTED)."""
    with open_store("dev") as s:
        ctl = StoreRunControl.start(s, kind, target, detail=detail, heartbeat=False)
        if detail is not None:
            s.set_run_detail(int(ctl.run_id), json.dumps(detail))
        ctl.close()
        return int(ctl.run_id)


def test_paused_run_shows_controls_and_polls(client, owned):
    ctl = start("job", "contoso-accounts", owned)
    ctl.command("pause")
    with open_store("dev") as s:
        s.control_update(int(ctl.run_id), state="paused")
    t = client.get("/runs?profile=dev").text
    assert 'id="runs-live"' in t and 'hx-trigger="every 2s [' in t
    row = t.split(f'href="/runs/{ctl.run_id}?profile=dev"', 1)[1].split("</tr>", 1)[0]
    assert "badge kind kind-job" in row and '<span class="badge warn">' in row and "paused" in row
    assert f'action="/runs/{ctl.run_id}/command?profile=dev"' in t
    assert 'name="cmd" value="resume"' in t and 'name="cmd" value="stop"' in t
    assert 'name="cmd" value="pause"' not in t


def test_commands_need_csrf_and_change_state(client, owned):
    ctl = start("job", "contoso-accounts", owned)
    rid = ctl.run_id
    r = client.post(f"/runs/{rid}/command?profile=dev", data={"cmd": "pause", "view": "list"})
    assert r.status_code == 403
    r = client.post(
        f"/runs/{rid}/command?profile=dev", data={"cmd": "pause", "view": "list"}, headers=H
    )
    assert r.status_code == 200 and r.text.lstrip().startswith('<div id="runs-live"')
    assert state_of(rid) == "pausing"
    r = client.post(
        f"/runs/{rid}/command?profile=dev",
        data={"cmd": "stop", "view": "detail", "csrf": TOKEN},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == f"/runs/{rid}?profile=dev"
    assert state_of(rid) == "stopping"
    r = client.post(f"/runs/{rid}/command?profile=dev", data={"cmd": "bogus"}, headers=H)
    assert r.status_code == 400


def test_command_on_a_run_without_control(client):
    with open_store("dev") as s:
        rid = s.start_run("query", "contact")
    r = client.post(f"/runs/{rid}/command?profile=dev", data={"cmd": "stop"}, headers=H)
    assert r.status_code == 200 and "has no run control" in r.text


def test_dead_engine_is_marked_interrupted_on_load(client):
    with open_store("dev") as s:
        rid = s.start_run("job", "contoso-accounts")
        s.control_init(rid, kind="job", state="running", pid=2**22 + 7, host=_HOST)
        s.control_update(rid, heartbeat=time.time() - 3600)
    t = client.get("/runs?profile=dev").text
    with open_store("dev") as s:
        assert s.control_get(rid)["state"] == "interrupted"
        assert s.get_run(rid)["status"] == "interrupted"
    assert "Resume from checkpoint" in t and "hx-trigger" not in t


def test_interrupted_run_offers_resume_and_force(client):
    rid = interrupted("job", "contoso-accounts")
    t = client.get("/runs?profile=dev").text
    assert f'hx-post="/runs/{rid}/resume?profile=dev"' in t
    assert "Redo changed work and resume" in t and 'name="force" value="1"' in t
    assert "changed since run" in t


def test_flow_runs_have_no_force_and_dry_runs_no_resume(client):
    fid = interrupted("flow", "contoso-nightly")
    did = interrupted("job", "contoso-plan", detail={"dry_run": True})
    t = client.get("/runs?profile=dev").text
    assert f'action="/runs/{fid}/resume?profile=dev"' in t
    assert t.count('name="force" value="1"') == 0
    assert f'action="/runs/{did}/resume' not in t


JOB = "job: contoso-accounts\nsources:\n  a:\n    type: csv\n    path: a.csv\n"


def fake_job_engine(monkeypatch, calls, status="ok", refuse=None):
    from d365tool.jobs import runner as jr

    async def run_job(job, *, options, resume_from, **kw):
        calls.append((job.job, resume_from, options.force))
        if refuse:
            raise jr.JobRefused(refuse)
        return SimpleNamespace(status=status)

    monkeypatch.setattr(jr, "run_job", run_job)
    monkeypatch.setattr(jr, "preflight", lambda *a, **k: [])


def wait_resume(client, rid):
    task = client.app.state.run_actions.resumes.get("dev", rid)
    task.wait(5)
    return task


def test_resume_job_from_checkpoint_in_background(client, jobs_dir, monkeypatch):
    (jobs_dir / "accounts.yaml").write_text(JOB, encoding="utf-8")
    calls: list = []
    fake_job_engine(monkeypatch, calls)
    rid = interrupted("job", "contoso-accounts")
    r = client.post(f"/runs/{rid}/resume?profile=dev", data={"view": "list"})
    assert r.status_code == 403 and not calls
    r = client.post(f"/runs/{rid}/resume?profile=dev", data={"view": "list"}, headers=H)
    assert r.status_code == 200
    task = wait_resume(client, rid)
    assert task.status == "done" and task.message == "ok"
    assert calls == [("contoso-accounts", rid, False)]
    assert "Resumed run" in client.get("/runs?profile=dev").text


def test_resume_with_force(client, jobs_dir, monkeypatch):
    (jobs_dir / "accounts.yaml").write_text(JOB, encoding="utf-8")
    calls: list = []
    fake_job_engine(monkeypatch, calls)
    rid = interrupted("job", "contoso-accounts")
    client.post(f"/runs/{rid}/resume?profile=dev", data={"force": "1"}, headers=H)
    wait_resume(client, rid)
    assert calls == [("contoso-accounts", rid, True)]


def test_resume_refusal_is_shown(client, jobs_dir, monkeypatch):
    (jobs_dir / "accounts.yaml").write_text(JOB, encoding="utf-8")
    calls: list = []
    fake_job_engine(monkeypatch, calls, refuse="the job changed since run 1")
    rid = interrupted("job", "contoso-accounts")
    r = client.post(f"/runs/{rid}/resume?profile=dev", data={"view": "detail"}, headers=H)
    assert 'id="run-live"' in r.text
    assert "Resume refused: the job changed" in r.text


def test_resume_job_missing_from_folder(client):
    rid = interrupted("job", "contoso-elsewhere")
    r = client.post(f"/runs/{rid}/resume?profile=dev", data={}, headers=H)
    assert "No job named &#39;contoso-elsewhere&#39;" in r.text
    assert f"--resume {rid}" in r.text


def test_resume_finished_run_is_refused(client):
    with open_store("dev") as s:
        rid = s.start_run("job", "contoso-accounts")
        s.finish_run(rid, "ok")
    r = client.post(f"/runs/{rid}/resume?profile=dev", data={}, headers=H)
    assert "can&#39;t be resumed" in r.text


def test_resume_flow(client, tmp_path, monkeypatch):
    from d365tool.jobs import flow_runner

    flow = tmp_path / "nightly.yaml"
    flow.write_text("flow: contoso-nightly\ntasks: []\n", encoding="utf-8")
    seen: list = []

    async def execute_flow(fl, run):
        seen.append((fl.flow, run.resume, run.profile_name, run.path))
        return SimpleNamespace(status="succeeded")

    monkeypatch.setattr(flow_runner, "execute_flow", execute_flow)
    rid = interrupted("flow", "contoso-nightly", detail={"file": str(flow), "flow": "x"})
    client.post(f"/runs/{rid}/resume?profile=dev", data={}, headers=H)
    task = wait_resume(client, rid)
    assert task.status == "done", task.message
    assert seen == [("contoso-nightly", rid, "dev", flow)]


def test_resume_orchestration(client, monkeypatch):
    from d365tool.cli import runall

    seen: list = []

    def execute_run_all(sources, **kw):
        seen.append((sources, kw["resume"], kw["force"], kw["yes"], kw["profile"]))
        return 0

    monkeypatch.setattr(runall, "execute_run_all", execute_run_all)
    rid = interrupted("orchestration", "2 jobs")
    client.post(f"/runs/{rid}/resume?profile=dev", data={"force": "1"}, headers=H)
    task = wait_resume(client, rid)
    assert task.status == "done" and task.message == "ok"
    assert seen == [([], rid, True, True, "dev")]


REPORT = {
    "job": "contoso-accounts",
    "status": "failed",
    "checks": [
        {"node": "source:a", "table": "a", "check": "rows", "type": "row_count",
         "severity": "error", "passed": True, "failing": 0, "message": "12 rows"},
        {"node": "step:clean", "table": "clean", "check": "emails", "type": "not_null",
         "severity": "error", "passed": False, "failing": 3, "message": "3 rows without email"},
    ],
    "destinations": [
        {"index": 0, "label": "load", "type": "dataverse", "target": "account",
         "status": "completed_with_errors", "rows_in": 10, "rows_selected": 9,
         "reconciliation": {"input": 10, "filtered": 1, "written": 5, "unchanged": 2,
                            "skipped": 1, "rejected": 1, "not_sent": 0},
         "reconciled": True},
    ],
}  # fmt: skip


def job_run_with_report(tmp_path, report, events=0):
    log_dir = tmp_path / "logs" / "contoso-accounts" / "1"
    log_dir.mkdir(parents=True)
    (log_dir / "report.json").write_text(json.dumps(report), encoding="utf-8")
    with open_store("dev") as s:
        ctl = StoreRunControl.start(s, "job", "contoso-accounts", heartbeat=False)
        for i in range(events):
            ctl.emit(RunEvent(run_id=ctl.run_id, kind="node_progress", node="source:a", rows=i))
        ctl.emit(RunEvent(run_id=ctl.run_id, kind="check_failed", node="step:clean"))
        ctl.finish(ctl.state.FAILED)
        s.finish_run(
            int(ctl.run_id), "failed", detail=json.dumps({"log_dir": str(log_dir), "errors": ["x"]})
        )
        return int(ctl.run_id)


def test_run_detail_checks_reconciliation_and_accounting(client, tmp_path):
    rid = job_run_with_report(tmp_path, REPORT)
    t = client.get(f"/runs/{rid}?profile=dev").text
    assert 'id="run-live"' in t and "hx-trigger" not in t.split('id="run-live"')[1][:200]
    assert "Reconciled ✓" in t
    assert "1 passed, 1 failed" in t and "3 rows without email" in t
    row = t.split("<td>load", 1)[1].split("</tr>", 1)[0]
    nums = [c.split(">")[-1] for c in row.split("</td>") if 'class="num' in c]
    assert nums == ["10", "1", "5", "2", "1", "1", "0"]
    assert "check failed" in t and "Resume from checkpoint" in t


def test_run_detail_shows_rows_not_used(client, tmp_path):
    rep = json.loads(json.dumps(REPORT))
    rep["row_usage"] = {
        "lines": {"read": 5, "reached": 5, "unused": 0, "key": "x_lineid", "flagged": False,
                  "expect_unused": False, "note": ""},
        "frozen_lines": {"read": 26, "reached": 0, "unused": 26, "key": "x_lineid",
                         "flagged": True, "expect_unused": False, "note": ""},
        "products": {"read": 40, "reached": 3, "unused": 37, "key": "productid",
                     "flagged": False, "expect_unused": True, "note": ""},
        "idle": {"read": 2, "reached": None, "unused": None, "key": None, "flagged": False,
                 "expect_unused": False, "note": "no destination reads it"},
    }  # fmt: skip
    rep["review_file"] = "review.xlsx"
    rid = job_run_with_report(tmp_path, rep)
    log_dir = tmp_path / "logs" / "contoso-accounts" / "1"
    (log_dir / "review.xlsx").write_bytes(b"")
    unused = [["frozen_lines", 26, 0, 26, "Warning: check the steps that read it"]]
    preview = {
        "mode": "Dry run: nothing was written",
        "summary": {
            "columns": ["Destination"],
            "rows": [],
            "unused": {"columns": [], "rows": unused, "flagged": ["frozen_lines"]},
        },
        "sheets": [],
    }
    (log_dir / "review.json").write_text(json.dumps(preview), encoding="utf-8")
    t = client.get(f"/runs/{rid}?profile=dev").text
    card = t.split("Rows not used", 1)[1].split("</table>", 1)[0]
    assert "1 source flagged" in card and "expect_unused: true" in card
    assert card.index("frozen_lines") < card.index("<td>lines")
    assert "expected (expect_unused)" in card and "idle" not in card
    # The review workbook's preview names the flagged source too.
    assert "<strong>frozen_lines</strong> 0 of 26 rows reached an output" in t


def test_run_detail_shows_records_stored_differently(client, tmp_path):
    rep = json.loads(json.dumps(REPORT))
    rep["destinations"][0]["read_back"] = {
        "verified": 760, "differ": 3, "not_found": 0, "error": None, "file": "x.csv",
        "examples": [],
    }  # fmt: skip
    rid = job_run_with_report(tmp_path, rep)
    t = client.get(f"/runs/{rid}?profile=dev").text
    assert "3 records stored differently than sent" in t
    assert "verified 760, differ 3" in t


def test_reconciliation_failure_shows_cross(client, tmp_path):
    rep = json.loads(json.dumps(REPORT))
    rep["destinations"][0]["reconciled"] = False
    rid = job_run_with_report(tmp_path, rep)
    assert "Reconciled ✗" in client.get(f"/runs/{rid}?profile=dev").text


def test_event_timeline_is_paged_newest_last(client, tmp_path):
    rid = job_run_with_report(tmp_path, REPORT, events=150)
    t = client.get(f"/runs/{rid}?profile=dev").text
    assert "Page 1 of 2" in t and "ev_page=2" in t
    ev = t.split("run-events", 1)[1]
    assert ev.index("check failed") > ev.index("node progress")
    t2 = client.get(f"/runs/{rid}?profile=dev&ev_page=2").text
    assert "Page 2 of 2" in t2 and "check failed" not in t2.split("run-events", 1)[1]


def test_flow_run_detail_lists_tasks(client, tmp_path):
    log_dir = tmp_path / "flowlogs"
    log_dir.mkdir()
    (log_dir / "report.json").write_text(
        json.dumps(
            {
                "flow": "contoso-nightly",
                "run_id": 1,
                "tasks": {
                    "prepare/count": {"path": "prepare/count", "type": "sql",
                                      "status": "succeeded", "attempts": 1},
                    "load": {"path": "load", "type": "job", "status": "failed",
                             "message": "boom", "job_runs": [41]},
                },
            }
        ),
        encoding="utf-8",
    )  # fmt: skip
    rid = interrupted("flow", "contoso-nightly", detail={"log_dir": str(log_dir)})
    t = client.get(f"/runs/{rid}?profile=dev").text
    assert "<code>prepare/count</code>" in t and "boom" in t
    assert 'href="/runs/41?profile=dev"' in t


def test_orchestration_detail_lists_entries(client):
    detail = {
        "jobs": [],
        "results": {
            "contoso-prepare": {"status": "ok", "run_id": 3, "profile": "dev", "message": "",
                                "seconds": 1.5, "totals": {}},
            "load-contacts": {"status": "skipped", "run_id": None, "profile": None,
                              "message": "stopped", "seconds": 0, "totals": {}},
        },
    }  # fmt: skip
    rid = interrupted("orchestration", "1 jobs, 1 flows", detail=detail)
    t = client.get(f"/runs/{rid}?profile=dev").text
    assert "Jobs and flows" in t and 'href="/runs/3?profile=dev"' in t and "1.5" in t


def test_live_fragments(client, owned):
    ctl = start("orchestration", "2 jobs", owned)
    t = client.get("/runs/live?profile=dev").text
    assert t.lstrip().startswith('<div id="runs-live"') and "kind-orchestration" in t
    d = client.get(f"/runs/{ctl.run_id}/live?profile=dev").text
    assert d.lstrip().startswith('<div id="run-live"') and 'hx-trigger="every 2s [' in d
    assert client.get("/runs/999/live?profile=dev").status_code == 404


def test_report_json_outside_log_dir_is_not_required(client, tmp_path):
    rid = interrupted("job", "contoso-accounts", detail={"log_dir": str(Path(tmp_path, "nope"))})
    assert client.get(f"/runs/{rid}?profile=dev").status_code == 200


def test_run_page_shows_the_trace_and_serves_its_files(client, tmp_path):
    from d365tool.jobs import journal

    folder = tmp_path / "run"
    folder.mkdir()
    run_id = interrupted("job", "contoso-accounts", {"log_dir": str(folder)})
    j = journal.Journal(folder, run_id, job="contoso-accounts", profile="dev")
    j.at("source:accounts/page:37")
    j.checkpoint("source:accounts", {"done": False, "rows": 180000, "page": 36})
    j.record(
        "retry",
        what="GET accounts",
        attempt=1,
        max=10,
        delay_s=7.0,
        status=429,
        request_id="req-77",
    )
    try:
        raise KeyError("name")
    except KeyError as e:
        j.error("source accounts", e)
    j.close("failed")

    t = client.get(f"/runs/{run_id}?profile=dev").text
    trace = t.split('id="trace"', 1)[1]
    assert "source:accounts/page:37" in trace and "rows 180000, page 36" in trace
    assert "req-77" in trace and "Traceback" in trace and "KeyError" in trace
    assert f'href="/runs/{run_id}/trace/events.jsonl?profile=dev"' in trace
    errs = client.get(f"/runs/{run_id}?profile=dev&trace=errors").text.split('id="trace"', 1)[1]
    assert "2 errors, retries and warnings" in errs and ">checkpoint<" not in errs

    r = client.get(f"/runs/{run_id}/trace/events.jsonl?profile=dev")
    assert r.status_code == 200 and r.text.count("\n") == 3
    assert client.get(f"/runs/{run_id}/trace/progress.json?profile=dev").json()["retries"] == 1
    assert client.get(f"/runs/{run_id}/trace/run.log?profile=dev").status_code == 404


def test_flow_run_page_shows_the_trace(client, tmp_path):
    from d365tool.jobs import journal

    folder = tmp_path / "flow-run"
    folder.mkdir()
    run_id = interrupted("flow", "contoso-nightly", {"log_dir": str(folder)})
    j = journal.Journal(folder, run_id, job="contoso-nightly", profile="dev")
    j.extra = lambda: {
        "kind": "flow",
        "tasks": {"total": 3, "done": 1, "failed": 0, "skipped": 0, "pending": 1,
                  "running": ["load"]},
    }  # fmt: skip
    j.note("job_run", node="task:load", job_run_id=77)
    try:
        raise ValueError("contoso is down")
    except ValueError as e:
        j.error("task load", e, "task:load")
    j.close("interrupted")

    t = client.get(f"/runs/{run_id}?profile=dev").text
    trace = t.split('id="trace"', 1)[1]
    assert "1 of 3 done" in trace and "1 not started" in trace and "<code>load</code>" in trace
    assert "contoso is down" in trace and "job run" in trace and "Traceback" in trace
    r = client.get(f"/runs/{run_id}/trace/progress.json?profile=dev")
    assert r.status_code == 200 and r.json()["tasks"]["done"] == 1


def test_run_detail_says_a_source_read_a_dry_run_copy(client, tmp_path):
    rep = json.loads(json.dumps(REPORT))
    note = (
        "source cohort: read the dry-run copy 'out/list (dry run).csv' made by task export "
        "earlier in this flow dry run"
    )
    rep["dry_run_inputs"] = [{"source": "cohort", "task": "export", "note": note}]
    rid = job_run_with_report(tmp_path, rep)
    t = client.get(f"/runs/{rid}?profile=dev").text
    assert "Read dry-run files made earlier in this flow dry run" in t
    assert "made by task export earlier in this flow dry run" in t
