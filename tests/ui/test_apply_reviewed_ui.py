"""Run this reviewed plan for real, from the app: offered under a finished dry run and on its
run page, always through the confirmation; the run and run history say what it applied."""

from __future__ import annotations

import json
import re
import uuid

import httpx
import pytest
from conftest import BASE, TOKEN
from designer_fixtures import SIMPLE, wait_task, write
from engine.fixtures import ENTITY_LIST, mock_contact_metadata
from write.batchfake import BatchFake

from d365tool.config import AuthMode, Profile, save_profiles

H = {"X-CSRF-Token": TOKEN}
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


def task_id(html: str) -> str:
    return re.search(r'id="task-([0-9a-f]+)"', html).group(1)


def dry_run(client, jobs_dir) -> tuple[str, int]:
    write(jobs_dir, "data/load.csv", "LastName\nLovelace\nHopper\n")
    write(jobs_dir, "load.yaml", JOB)
    r = client.post("/jobs/dryrun?job=load.yaml", headers=H)
    html = wait_task(client, task_id(r.text))
    run = int(re.search(r'href="/runs/(\d+)\?', html).group(1))
    return html, run


def test_a_dry_run_offers_its_reviewed_plan_and_asks_before_writing(client, jobs_dir, sent):
    profile(True)
    html, dry = dry_run(client, jobs_dir)
    assert "Run this reviewed plan for real" in html
    assert f"/jobs/apply/confirm?job=load.yaml&profile=dev&run={dry}" in html
    assert not sent

    # The confirmation names what is written where, with the review workbook.
    r = client.post(f"/jobs/apply/confirm?job=load.yaml&profile=dev&run={dry}", headers=H)
    assert r.status_code == 200
    assert 'role="alertdialog"' in r.text
    assert "This run will write to Dataverse:" in r.text
    assert "<code>contact</code>: 2 creates" in r.text
    assert f"/runs/{dry}/review?profile=dev" in r.text
    assert "Yes, write the reviewed plan" in r.text and 'name="confirmed" value="1"' in r.text
    assert not sent

    # Nothing starts without the confirmation.
    r = client.post(f"/jobs/apply?job=load.yaml&profile=dev&run={dry}", headers=H)
    assert "Confirm first" in r.text and not sent

    r = client.post(
        f"/jobs/apply?job=load.yaml&profile=dev&run={dry}", headers=H, data={"confirmed": "1"}
    )
    html = wait_task(client, task_id(r.text))
    assert "Reviewed plan, written for real" in html and ">ok<" in html, html
    assert [t["lastname"] for t in sent] == ["Lovelace", "Hopper"]
    assert "written 2, failed 0, changed since review 0" in re.sub(r"<[^>]+>", "", html)
    applied = int(re.search(r'href="/runs/(\d+)\?profile=dev">run \d+ on the Runs page', html)[1])
    assert f'from the reviewed plan of dry run <a href="/runs/{dry}?profile=dev">{dry}</a>' in (
        html
    )

    # Applied once: the dialog now says why not, and the run pages link both ways.
    r = client.post(f"/jobs/apply/confirm?job=load.yaml&profile=dev&run={dry}", headers=H)
    assert f"already applied in run {applied}" in r.text
    assert "Yes, write the reviewed plan" not in r.text
    page = client.get(f"/runs/{dry}?profile=dev").text
    assert f'Applied in run <a href="/runs/{applied}?profile=dev">{applied}</a>' in page
    page = client.get(f"/runs/{applied}?profile=dev").text
    assert f'Applied from dry run <a href="/runs/{dry}?profile=dev">{dry}</a>' in page
    runs = client.get("/runs?profile=dev").text
    assert f'applied from dry run <a href="/runs/{dry}?profile=dev">{dry}</a>' in runs
    assert len(sent) == 2


def test_the_run_page_of_a_dry_run_offers_it_through_the_confirmation(client, jobs_dir, sent):
    profile(True)
    _, dry = dry_run(client, jobs_dir)
    page = client.get(f"/runs/{dry}?profile=dev").text
    assert "Run this reviewed plan for real" in page and 'id="apply-out"' in page
    assert f"/jobs/apply/confirm?run={dry}&profile=dev&target=%23apply-out" in page
    # From the run page the job is found by its name.
    r = client.post(f"/jobs/apply/confirm?run={dry}&profile=dev&target=%23apply-out", headers=H)
    assert "Yes, write the reviewed plan" in r.text and 'hx-target="#apply-out"' in r.text
    assert "job=load.yaml" in r.text
    assert not sent


def test_on_a_read_only_environment_the_offer_says_why_it_is_unavailable(client, jobs_dir, sent):
    profile(False)
    html, dry = dry_run(client, jobs_dir)
    assert "Run this reviewed plan for real isn't available" in html
    assert "read-only" in html
    assert "/jobs/apply/confirm" not in html
    page = client.get(f"/runs/{dry}?profile=dev").text
    assert "Run this reviewed plan for real isn't available" in page
    r = client.post(
        f"/jobs/apply?job=load.yaml&profile=dev&run={dry}", headers=H, data={"confirmed": "1"}
    )
    html = wait_task(client, task_id(r.text))
    assert "refused" in html and "read-only" in html
    assert not sent


UPDATE = """\
job: contoso-names
profile: dev
sources:
  input:
    type: csv
    path: data/names.csv
destinations:
- description: Fix names
  entity: contact
  from: input
  action: update
  match: {primary_key: contactid}
  columns:
    contactid: Id
    lastname: LastName
"""
P1, P2 = "11111111-0000-0000-0000-000000000001", "11111111-0000-0000-0000-000000000002"


def test_rows_changed_since_the_review_are_counted_and_downloadable(client, jobs_dir, world):
    profile(True)
    write(jobs_dir, "data/names.csv", f"Id,LastName\n{P1},Lovelace\n{P2},Hopper\n")
    write(jobs_dir, "names.yaml", UPDATE)
    current = {
        P1: {"contactid": P1, "lastname": "Lovelace", "@odata.etag": 'W/"1"'},
        P2: {"contactid": P2, "lastname": "Hoper", "@odata.etag": 'W/"2"'},
    }
    world.get(BASE + "contacts").mock(
        side_effect=lambda request: httpx.Response(200, json={"value": list(current.values())})
    )

    def part(p):
        if P2 in p.path:
            return 412, {}, {"error": {"code": "0x80060882", "message": "version mismatch"}}
        return 204, {}, None

    batch = BatchFake(handler=part)
    world.post(BASE + "$batch").mock(side_effect=batch)
    r = client.post("/jobs/dryrun?job=names.yaml", headers=H)
    html = wait_task(client, task_id(r.text))
    dry = int(re.search(r'href="/runs/(\d+)\?', html).group(1))
    # Someone fixes the name by hand after the review.
    current[P2] = {"contactid": P2, "lastname": "Hopper-Smith", "@odata.etag": 'W/"3"'}
    r = client.post(
        f"/jobs/apply?job=names.yaml&profile=dev&run={dry}", headers=H, data={"confirmed": "1"}
    )
    html = wait_task(client, task_id(r.text))
    assert "completed_with_errors" in html
    assert [(p.path, p.headers["If-Match"]) for p in batch.parts] == [
        (f"contacts({P1})", 'W/"1"'),
        (f"contacts({P2})", 'W/"2"'),
    ]
    text = re.sub(r"<[^>]+>", "", html)
    assert "changed since review 1" in text and "Changed since review" in text
    run_id = int(re.search(r'href="/runs/(\d+)\?profile=dev">run \d+ on the Runs page', html)[1])
    link = f"/runs/{run_id}/changes/0?kind=changed&amp;profile=dev"
    assert link in html
    got = client.get(link.replace("&amp;", "&"))
    assert got.status_code == 200
    rows = got.text.splitlines()
    assert rows[0].startswith("action,table,contactid,lastname (reviewed),lastname (now)")
    assert P2 in rows[1] and "Hoper" in rows[1] and "Hopper-Smith" in rows[1]
    # No row failed (a changed one isn't retried), so there is nothing to write again.
    assert "Write the failed rows again" not in html
    page = client.get(f"/runs/{run_id}?profile=dev").text
    assert "1 changed since review" in page and link in page


FLOW = """\
flow: contoso-nightly
profile: dev
tasks:
  - {name: load, type: job, job: load.yaml}
"""


def test_a_flow_dry_run_offers_its_reviewed_plan(client, jobs_dir, sent):
    profile(True)
    write(jobs_dir, "data/load.csv", "LastName\nLovelace\n")
    write(jobs_dir, "load.yaml", JOB)
    write(jobs_dir, "nightly.flow.yaml", FLOW)
    client.post("/flows/run?flow=nightly.flow.yaml", data={"dry": "1"}, headers=H)
    t = client.app.state.flows.tasks.latest_for("nightly.flow.yaml")
    t.wait(20)
    assert t.report.status == "succeeded", (t.error, t.report)
    html = client.get(f"/flows/task/{t.id}").text
    assert "Run this reviewed plan for real" in html
    assert f'name="apply" value="{t.run_id}"' in html
    # It asks first.
    r = client.post(
        "/flows/run?flow=nightly.flow.yaml&profile=dev",
        data={"dry": "0", "apply": str(t.run_id)},
        headers=H,
    )
    assert "Yes, write the reviewed plan" in r.text and "This run will write" in r.text
    assert not sent
    client.post(
        "/flows/run?flow=nightly.flow.yaml&profile=dev",
        data={"dry": "0", "apply": str(t.run_id), "confirm": "1"},
        headers=H,
    )
    run = client.app.state.flows.tasks.latest_for("nightly.flow.yaml")
    run.wait(20)
    assert run.report.status == "succeeded", (run.error, run.report)
    assert run.report.applied_from == t.run_id
    assert [x["lastname"] for x in sent] == ["Lovelace"]
    r = client.post(
        "/flows/run?flow=nightly.flow.yaml&profile=dev",
        data={"dry": "0", "apply": str(t.run_id), "confirm": "1"},
        headers=H,
    )
    assert "already applied" in r.text and len(sent) == 1
