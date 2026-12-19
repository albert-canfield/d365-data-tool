"""The four steps on job and flow pages (Validate, Dry run, Run, Revert): their states
before any run, after a validation, a dry run and a real run, the next step the JSON names
(the page marks none), the run page's copy, and the plain first sentence of every write
confirmation."""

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

import d365tool.ui as ui_pkg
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


def toolbar(page: str) -> str:
    """A designer's toolbar: from its `role="toolbar"` card to the debug bar after it."""
    return page.split('role="toolbar"', 1)[1].split('id="debugbar"', 1)[0]


def segments(html: str) -> list[str]:
    """The steps of the stepper, in order."""
    return re.findall(r'<li class="sp [^"]*" data-step="(\w+)"', html)


def segment(html: str, key: str) -> str:
    """The markup of one stepper segment."""
    return re.search(rf'<li class="sp [^"]*" data-step="{key}".*?</li>', html, re.S).group(0)


def details(html: str) -> str:
    """The details panel of the steps."""
    return html.split('class="steps-panel"', 1)[1]


def touch_later(path: Path) -> None:
    later = time.time() + 5
    os.utime(path, (later, later))


def test_a_job_with_no_runs_names_validate_next_in_json_only(client, job):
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

    # The designer shows them as a stepper in its toolbar, nothing marked as next.
    page = client.get("/jobs/edit?job=load.yaml&profile=dev").text
    bar = toolbar(page)
    assert 'id="safe-steps"' in bar
    # The welcome page's own step list is `ol.wsteps#steps`: the two never share an id.
    assert 'id="steps"' not in page
    assert 'aria-label="Safe process: validate, dry run, run, revert"' in bar
    # Three in the toolbar; Revert is in the details only.
    assert segments(bar) == ["validate", "dryrun", "run"]
    for unwanted in ("is-next", 'aria-current="step"', "step-next", "data-next", ">next<"):
        assert unwanted not in bar, unwanted
    # Nothing has run: no success or failure icon on any segment.
    for key in ("validate", "dryrun", "run"):
        assert "<svg" not in segment(bar, key).split('class="sp-state', 1)[1], key
    assert 'hx-trigger="steps-changed from:body"' in bar
    assert 'hx-post="/jobs/dryrun?job=load.yaml&amp;profile=dev"' in bar
    # The fragment on its own.
    frag = client.get("/jobs/steps?job=load.yaml&profile=dev").text
    assert frag.strip().startswith('<section class="steps steps-page" id="safe-steps"')


def test_the_stepper_segments_are_the_toolbar_actions_shown_once(client, job):
    profile(True)
    bar = toolbar(client.get("/jobs/edit?job=load.yaml&profile=dev").text)
    q = "job=load.yaml&amp;profile=dev"
    assert f'id="ss-validate" hx-post="/jobs/validate?{q}" hx-target="#problems"' in segment(
        bar, "validate"
    )
    assert f'id="ss-dryrun" hx-post="/jobs/dryrun?{q}" hx-target="#out"' in segment(bar, "dryrun")
    run = segment(bar, "run")
    assert f'id="ss-run" hx-post="/jobs/run?{q}" hx-target="#out"' in run
    assert "Run&hellip;" in run and 'class="sp-act writes"' in run
    assert "asks before writing to dev" in run
    # No separate Validate, Dry run or Run buttons beside the stepper.
    for action in (f"/jobs/validate?{q}", f"/jobs/dryrun?{q}", f"/jobs/run?{q}"):
        assert bar.count(f'hx-post="{action}"') == 1, action
    # The other tools stay.
    for kept in (
        "data-debug-toggle",
        "data-palette-toggle",
        'data-dialog-open="#hist-dlg"',
        'href="/scripts?job=load.yaml"',
        'title="Download YAML"',
    ):
        assert kept in bar, kept


def test_the_details_open_from_the_stepper_and_start_closed(client, job):
    profile(True)
    bar = toolbar(client.get("/jobs/edit?job=load.yaml&profile=dev").text)
    toggle = re.search(r"<button [^>]*data-steps-toggle[^>]*>", bar).group(0)
    assert 'id="steps-toggle"' in toggle and 'aria-controls="steps-panel"' in toggle
    assert 'aria-expanded="false"' in toggle
    assert (
        '<div class="steps-panel" id="steps-panel" role="region" '
        'aria-label="The steps in detail" hidden>' in bar
    )
    assert 'data-steps="page"' in bar
    # One card per step: what it does, its last result, notes and secondary actions.
    d = details(bar)
    assert re.findall(r'<li class="step [^"]*" data-step="(\w+)"', d) == [
        "validate",
        "dryrun",
        "run",
        "revert",
    ]
    assert "never writes." in d and "Not validated yet." in d and "No real run yet." in d
    assert "Check environments" in d and 'id="steps-close" data-steps-close' in d
    # The refreshed fragment comes closed too; app.js restores each viewer's choice.
    frag = client.get("/jobs/steps?job=load.yaml&profile=dev").text
    assert 'aria-expanded="false"' in frag and 'id="steps-panel"' in frag
    js = (Path(ui_pkg.__file__).parent / "static" / "app.js").read_text("utf-8")
    assert 'KEY = "d365.steps"' in js and '"htmx:afterSwap"' in js
    assert 'document.getElementById("safe-steps")' in js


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
    # The toolbar marks it with the failure icon only; the wording is in the tooltip.
    v = segment(client.get("/jobs/steps?job=load.yaml&profile=dev").text, "validate")
    assert 'class="sp-state bad"' in v and "#x-circle" in v and "#alert" not in v
    assert "Last: " in v and "error" in v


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
    # Run's segment runs the reviewed plan; the details offer a new dry run instead.
    run = segment(frag, "run")
    assert 'id="ss-run"' in run
    assert f"/jobs/apply/confirm?job=load.yaml&amp;profile=dev&run={dry}" in run
    assert 'hx-swap="beforeend"' in run and "this reviewed plan" in run
    assert 'hx-post="/jobs/run?job=load.yaml&amp;profile=dev"' not in run
    assert 'hx-post="/jobs/run?job=load.yaml&amp;profile=dev"' in details(frag)
    assert f'href="/runs/{dry}/review?profile=dev" download' in details(frag)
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


def test_after_a_real_run_nothing_is_suggested_and_revert_follows_the_run(
    client, job, sent, tmp_path
):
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
    # The real run kept its revert data, so it can be reverted.
    assert s["revert"]["run_id"] == real and s["revert"]["badge"] == "available"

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
    # Revert is in the details, not in the toolbar's stepper.
    assert segments(frag) == ["validate", "dryrun", "run"]
    revert = details(frag).split('data-step="revert"', 1)[1]
    assert f'id="ss-revert" href="/runs/{real}/revert?profile=dev"' in revert
    # Run's segment shows success only: a check, nothing else.
    run = segment(frag, "run")
    assert 'class="sp-state ok"' in run and "#check" in run
    assert "#alert" not in run and "#refresh" not in run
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
    assert "hx-post" not in frag  # links only on the run page
    assert 'class="steps steps-run" id="safe-steps" data-steps="run"' in frag
    # The same stepper, its details open in the page (no close button: nothing to cover).
    assert re.search(r'<button [^>]*data-steps-toggle [^>]*aria-expanded="true"', frag)
    assert 'id="steps-panel" role="region" aria-label="The steps in detail">' in frag
    assert "data-steps-close" not in frag
    # Same rules as the designers: three in the stepper, four cards, nothing marked next.
    assert segments(frag) == ["validate", "dryrun", "run"]
    assert re.findall(r'<li class="step [^"]*" data-step="(\w+)"', details(frag)) == [
        "validate",
        "dryrun",
        "run",
        "revert",
    ]
    assert "is-next" not in frag and ">next<" not in frag
    run = segment(frag, "run")
    assert f'href="/runs/{real}?profile=dev"' in run and "this run" in run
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
    bar = toolbar(page)
    assert segments(bar) == ["validate", "dryrun", "run"]
    assert 'form="run-form" name="dry" value="1"' in segment(bar, "dryrun")
    assert 'form="run-form" name="dry" value="0"' in segment(bar, "run")
    assert 'data-show-tab="problems"' in segment(bar, "validate")
    # The stepper is the flow's Validate, Dry run and Run; the run form keeps Debug.
    assert bar.count('hx-post="/flows/validate?') == 1
    assert bar.count('name="dry" value="1"') == 1 and bar.count('name="dry" value="0"') == 1
    assert 'id="run-form"' in bar and "data-bp-field" in bar and "data-debug-toggle" in bar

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
    frag = client.get("/flows/steps?flow=nightly.flow.yaml&profile=dev").text
    assert f'form="run-form" name="apply" value="{t.run_id}"' in segment(frag, "run")
    assert 'form="run-form" name="dry" value="0"' in details(frag)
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


def test_a_flow_run_that_wrote_through_its_jobs_is_the_one_to_revert(tmp_path):
    from d365tool.store.db import Store
    from d365tool.ui import safesteps

    store = Store(tmp_path / "s.sqlite")
    job_dir, flow_dir = tmp_path / "job", tmp_path / "flow"
    job_dir.mkdir()
    flow_dir.mkdir()
    job = store.start_run("job", "load")
    store.finish_run(job, "ok", rows_written=2, detail=json.dumps({"log_dir": str(job_dir)}))
    (flow_dir / "report.json").write_text(json.dumps({"tasks": {"t": {"job_runs": [job]}}}))
    flow = store.start_run("flow", "nightly")
    store.finish_run(flow, "ok", detail=json.dumps({"log_dir": str(flow_dir)}))
    # the flow run counts no rows itself; its job run wrote them
    _, real, wrote = safesteps.latest_runs(store, "flow", "nightly")
    assert real["id"] == flow and wrote is not None and wrote["id"] == flow
