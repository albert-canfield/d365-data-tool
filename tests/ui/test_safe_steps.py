"""The four steps on job and flow pages (Validate, Dry run, Run, Revert): their states
before any run, after a validation, a dry run and a real run, the suggested next step, the
run page's copy, and the plain first sentence of every write confirmation."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

import httpx
import pytest
from conftest import BASE, TOKEN
from designer_fixtures import SIMPLE, wait_task, write
from engine.fixtures import ENTITY_LIST, mock_contact_metadata

from d365tool.config import AuthMode, Profile, save_profiles
from d365tool.store import open_store

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}
URL = "https://org.crm.dynamics.com"
JOB = SIMPLE.replace("columns: {}", "columns:\n    lastname: LastName")


@pytest.fixture(autouse=True)
def world(offline):
    offline.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    mock_contact_metadata(offline, BASE)
    return offline


@pytest.fixture
def sent(world):
    got: list[dict] = []

    def create(request: httpx.Request) -> httpx.Response:
        targets = json.loads(request.content)["Targets"]
        got.extend(targets)
        return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})

    world.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(side_effect=create)
    return got


def profile(writes: bool) -> None:
    save_profiles({"dev": Profile(url=URL, auth=AuthMode.AZCLI, allow_writes=writes)})


@pytest.fixture
def job(jobs_dir):
    write(jobs_dir, "data/load.csv", "LastName\nLovelace\nHopper\n")
    return write(jobs_dir, "load.yaml", JOB)


def steps(client, q="job=load.yaml&profile=dev") -> dict:
    r = client.get(f"/jobs/steps?{q}&format=json")
    assert r.status_code == 200
    return r.json()


def by_key(g: dict) -> dict:
    return {s["key"]: s for s in g["steps"]}


def task_id(html: str) -> str:
    return re.search(r'id="task-([0-9a-f]+)"', html).group(1)


def dry_run(client) -> tuple[str, int]:
    r = client.post("/jobs/dryrun?job=load.yaml&profile=dev", headers=H)
    html = wait_task(client, task_id(r.text))
    return html, int(re.search(r'href="/runs/(\d+)\?', html).group(1))


def first_sentence(html: str) -> str:
    """The text of a write confirmation's first paragraph (its lead sentence)."""
    box = html.split('role="alertdialog"', 1)[1]
    first = re.search(r"<p[^>]*>(.*?)</p>", box, re.S).group(0)
    assert "data-confirm-lead" in first
    return re.sub(r"<[^>]+>", "", first).strip()


def touch_later(path: Path) -> None:
    later = time.time() + 5
    os.utime(path, (later, later))


def test_a_job_with_no_runs_suggests_validate(client, job):
    profile(True)
    g = steps(client)
    s = by_key(g)
    assert [x["key"] for x in g["steps"]] == ["validate", "dryrun", "run", "revert"]
    assert g["next"] == "validate" and s["validate"]["next"]
    assert s["validate"]["badge"] == "not run" and s["validate"]["status"] == "Not validated yet."
    assert "never writes" in s["validate"]["line"]
    assert s["dryrun"]["badge"] == "not run"
    assert "nothing is written anywhere" in s["dryrun"]["line"]
    assert s["run"]["status"] == "No real run yet." and "confirmation" in s["run"]["line"]
    assert s["revert"]["badge"] == "nothing to revert"

    # The designer shows them at the top, the suggestion marked.
    page = client.get("/jobs/edit?job=load.yaml&profile=dev").text
    assert 'id="steps"' in page
    assert 'aria-label="Safe process: validate, dry run, run, revert"' in page
    m = re.search(r'<li class="step [^"]*is-next[^"]*" data-step="(\w+)"', page)
    assert m and m.group(1) == "validate"
    assert 'aria-current="step"' in page
    assert 'hx-trigger="steps-changed from:body"' in page
    assert 'hx-post="/jobs/dryrun?job=load.yaml&amp;profile=dev"' in page
    # The fragment on its own.
    frag = client.get("/jobs/steps?job=load.yaml&profile=dev").text
    assert frag.startswith('<section class="steps steps-page" id="steps"') or 'id="steps"' in frag


def test_a_clean_validation_suggests_a_dry_run(client, job):
    profile(True)
    r = client.post("/jobs/validate?job=load.yaml&profile=dev", headers=H)
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "steps-changed"
    s = by_key(g := steps(client))
    assert s["validate"]["state"] in ("ok", "warn"), s["validate"]
    assert s["validate"]["status"].endswith("just now")
    assert g["next"] == "dryrun" and s["dryrun"]["next"]

    # Remembered in the profile's store: still there for a new app.
    with open_store("dev") as store:
        saved = json.loads(store.kv_get("steps.validate.job:load.yaml"))
    assert saved["errors"] == 0 and saved["hash"]

    # Editing the job makes the validation out of date.
    job.write_text(JOB.replace("contoso-load", "contoso-load2"), encoding="utf-8")
    s = by_key(g := steps(client))
    assert s["validate"]["state"] == "stale" and s["validate"]["badge"] == "out of date"
    assert s["validate"]["status"].startswith("The job changed since")
    assert g["next"] == "validate"


def test_a_failed_validation_asks_to_validate_again(client, job):
    profile(True)
    job.write_text(JOB.replace("from: input", "from: nowhere"), encoding="utf-8")
    client.post("/jobs/validate?job=load.yaml&profile=dev", headers=H)
    s = by_key(g := steps(client))
    assert s["validate"]["state"] == "failed" and s["validate"]["badge"] == "failed"
    assert re.match(r"\d+ errors? · just now", s["validate"]["status"])
    assert g["next"] == "validate"


def test_a_clean_dry_run_suggests_run_and_the_reviewed_plan(client, job, sent):
    profile(True)
    client.post("/jobs/validate?job=load.yaml&profile=dev", headers=H)
    html, dry = dry_run(client)
    # Every dry-run result says so first.
    assert "Dry run &mdash; nothing was written." in html and "data-dry-banner" in html
    # The review preview opens with the workbook's Read me, here and on the run page.
    for page in (html, client.get(f"/runs/{dry}?profile=dev").text):
        assert "data-readme" in page and "<strong>Read me</strong>" in page
        assert "Dry run: nothing was written anywhere." in page
        assert "Exceptions and edge cases" in page and "How to read the sheets" in page
    g = steps(client)
    s = by_key(g)
    assert s["dryrun"]["state"] == "ok" and s["dryrun"]["run_id"] == dry
    assert s["dryrun"]["status"].startswith(f"Run {dry}: planned")
    assert s["dryrun"]["status"].endswith(" · create 2")
    assert g["next"] == "run" and s["run"]["next"]
    assert g["apply"] == {"run": dry}
    assert s["run"]["notes"] == [
        f"Prefer the reviewed plan: it writes exactly what dry run {dry} planned, each record "
        "only if unchanged since."
    ]

    frag = client.get("/jobs/steps?job=load.yaml&profile=dev").text
    assert f'hx-post="/jobs/apply/confirm?job=load.yaml&amp;profile=dev&run={dry}"' in frag
    assert f'href="/runs/{dry}/review?profile=dev" download' in frag
    assert not sent

    # Editing the job after the dry run: the dry run is out of date, validate first.
    job.write_text(JOB + "# reviewed\n", encoding="utf-8")
    touch_later(job)
    s = by_key(g := steps(client))
    assert s["dryrun"]["state"] == "stale" and g["apply"] is None
    assert s["validate"]["state"] == "stale"
    assert g["next"] == "validate"
    # Validated again: the dry run is next.
    client.post("/jobs/validate?job=load.yaml&profile=dev", headers=H)
    assert steps(client)["next"] == "dryrun"


def test_after_a_real_run_nothing_is_suggested_and_revert_says_why(client, job, sent, tmp_path):
    profile(True)
    _, dry = dry_run(client)
    r = client.post(
        f"/jobs/apply?job=load.yaml&profile=dev&run={dry}", headers=H, data={"confirmed": "1"}
    )
    html = wait_task(client, task_id(r.text))
    assert "Dry run &mdash;" not in html
    real = int(re.search(r'href="/runs/(\d+)\?profile=dev">run \d+ on the Runs page', html)[1])
    assert len(sent) == 2
    s = by_key(g := steps(client))
    assert s["run"]["state"] == "ok" and s["run"]["run_id"] == real
    assert s["run"]["status"].startswith(f"Last real run {real}: ok")
    assert "written 2" in s["run"]["status"]
    assert g["next"] is None
    # The run kept no revert record: nothing to revert.
    assert s["revert"]["run_id"] == real and s["revert"]["badge"] == "nothing to revert"
    assert "kept no record" in s["revert"]["status"]

    # When the run's report has a `revert` field, the step follows it.
    with open_store("dev") as store:
        folder = Path(json.loads(store.get_run(real)["detail"])["log_dir"])
    report = json.loads((folder / "report.json").read_text("utf-8"))
    report["revert"] = {"available": True, "reason": None, "reverted_by": None}
    (folder / "report.json").write_text(json.dumps(report), "utf-8")
    s = by_key(steps(client))
    assert s["revert"]["badge"] == "available"
    assert s["revert"]["status"] == f"Run {real} can be reverted."
    frag = client.get("/jobs/steps?job=load.yaml&profile=dev").text
    assert f'href="/runs/{real}/revert?profile=dev"' in frag
    why = "the records changed since"
    report["revert"] = {"available": False, "reason": why, "reverted_by": None}
    (folder / "report.json").write_text(json.dumps(report), "utf-8")
    s = by_key(steps(client))
    assert s["revert"]["badge"] == "not available"
    assert s["revert"]["status"] == f"Run {real} can't be reverted: the records changed since."
    assert f"/runs/{real}/revert" not in client.get("/jobs/steps?job=load.yaml&profile=dev").text
    report["revert"] = {"available": False, "reason": "reverted", "reverted_by": real + 1}
    (folder / "report.json").write_text(json.dumps(report), "utf-8")
    s = by_key(steps(client))
    assert s["revert"]["badge"] == "reverted"
    assert f"reverted by run {real + 1}" in s["revert"]["status"]

    # The run page shows the steps of its job, the step it belongs to marked.
    page = client.get(f"/runs/{real}?profile=dev").text
    assert f'hx-get="/jobs/steps?run={real}&amp;profile=dev"' in page
    frag = client.get(f"/jobs/steps?run={real}&profile=dev").text
    here = re.search(r'<li class="step [^"]*is-here[^"]*" data-step="(\w+)"', frag)
    assert here and here.group(1) == "run" and "this run" in frag
    assert "/jobs/edit?job=load.yaml&amp;profile=dev" in frag
    assert 'hx-post="/jobs/run' not in frag  # links only on the run page
    dry_frag = client.get(f"/jobs/steps?run={dry}&profile=dev").text
    assert re.search(r'<li class="step [^"]*is-here[^"]*" data-step="dryrun"', dry_frag)
    assert "Dry run &mdash; nothing was written." in client.get(f"/runs/{dry}?profile=dev").text


def test_on_a_read_only_environment_run_says_why(client, job):
    profile(False)
    _, dry = dry_run(client)
    s = by_key(g := steps(client))
    assert s["dryrun"]["state"] == "ok"
    assert s["run"]["badge"] == "read-only"
    assert any("dev is read-only: Run does a dry run instead" in n for n in s["run"]["notes"])
    assert g["next"] is None and g["apply"] == {"why": "dev doesn't allow writes (read-only)"}


def test_write_confirmations_open_with_one_plain_sentence(client, job, sent):
    profile(True)
    # Run...: a dry run first, then the confirmation.
    r = client.post("/jobs/run?job=load.yaml&profile=dev", headers=H)
    html = wait_task(client, task_id(r.text))
    assert first_sentence(html) == "This writes to environment dev: contact (2 creates)."
    dry = int(re.search(r'href="/runs/(\d+)\?', html).group(1))

    # Run this reviewed plan for real.
    r = client.post(f"/jobs/apply/confirm?job=load.yaml&profile=dev&run={dry}", headers=H)
    assert first_sentence(r.text) == "This writes to environment dev: contact (2 creates)."
    assert not sent


FLOW = """\
flow: contoso-nightly
profile: dev
tasks:
  - name: load
    type: job
    job: load.yaml
"""


def test_flow_steps_and_confirmation(client, jobs_dir, job, sent):
    profile(True)
    write(jobs_dir, "nightly.flow.yaml", FLOW)
    g = client.get("/flows/steps?flow=nightly.flow.yaml&profile=dev&format=json").json()
    s = by_key(g)
    assert g["kind"] == "flow" and g["next"] == "validate"
    assert "its job files" in s["validate"]["line"]
    page = client.get("/flows/edit?flow=nightly.flow.yaml&profile=dev").text
    assert 'id="steps"' in page and 'form="run-form" name="dry" value="1"' in page

    r = client.post("/flows/validate?flow=nightly.flow.yaml&profile=dev", headers=H)
    assert r.headers["HX-Trigger"] == "steps-changed"
    g = client.get("/flows/steps?flow=nightly.flow.yaml&profile=dev&format=json").json()
    assert by_key(g)["validate"]["state"] == "ok" and g["next"] == "dryrun"

    r = client.post("/flows/run?flow=nightly.flow.yaml&profile=dev", data={"dry": "1"}, headers=HX)
    assert "Dry run &mdash;" in r.text
    t = client.app.state.flows.tasks.latest_for("nightly.flow.yaml")
    t.wait(20)
    assert t.report.status == "succeeded", (t.error, t.report and t.report.tasks)
    assert "Dry run &mdash; nothing was written." in client.get(f"/flows/task/{t.id}").text
    g = client.get("/flows/steps?flow=nightly.flow.yaml&profile=dev&format=json").json()
    s = by_key(g)
    assert s["dryrun"]["state"] == "ok" and s["dryrun"]["run_id"] == t.run_id
    assert g["next"] == "run" and g["apply"] == {"run": t.run_id}
    assert (
        'form="run-form" name="apply"'
        in client.get("/flows/steps?flow=nightly.flow.yaml&profile=dev").text
    )
    # The flow run's page shows the flow's steps; a flow workbook's preview has a Read me.
    frag = client.get(f"/jobs/steps?run={t.run_id}&profile=dev").text
    assert re.search(r'<li class="step [^"]*is-here[^"]*" data-step="dryrun"', frag)
    assert "/flows/edit?flow=nightly.flow.yaml&amp;profile=dev" in frag
    run_page = client.get(f"/runs/{t.run_id}?profile=dev").text
    assert "data-readme" in run_page and "What the flow does" in run_page

    # The flow's run confirmation opens with what will be written where.
    r = client.post("/flows/run?flow=nightly.flow.yaml&profile=dev", data={"dry": "0"}, headers=HX)
    assert first_sentence(r.text).startswith("This writes to environment dev: contact")
    assert not sent
