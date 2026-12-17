"""The write confirmation in the app names what will be written and where; change files of
dry runs and real runs are listed and downloadable."""

from __future__ import annotations

import json
import re
import uuid

import httpx
import pytest
from conftest import BASE, TOKEN
from designer_fixtures import SIMPLE, wait_task, write
from engine.fixtures import ENTITY_LIST, mock_contact_metadata

from d365tool.config import AuthMode, Profile, save_profiles

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}
URL = "https://org.crm.dynamics.com"
WRITES = {"POST", "PATCH", "PUT", "DELETE"}


@pytest.fixture(autouse=True)
def world(offline):
    offline.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    mock_contact_metadata(offline, BASE)
    return offline


def writable(name: str = "dev") -> None:
    save_profiles({name: Profile(url=URL, auth=AuthMode.AZCLI, allow_writes=True)})


def task_id(html: str) -> str:
    return re.search(r'id="task-([0-9a-f]+)"', html).group(1)


def test_job_confirm_names_the_writes_and_change_files_are_listed(client, jobs_dir, world):
    writable()
    write(jobs_dir, "data/load.csv", "LastName\nLovelace\nHopper\n")
    job = SIMPLE.replace("columns: {}", "columns:\n    lastname: LastName")
    write(
        jobs_dir, "load.yaml", job.replace("profile: dev\n", "profile: dev\nchange_files: true\n")
    )
    sent: list[dict] = []

    def create(request: httpx.Request) -> httpx.Response:
        targets = json.loads(request.content)["Targets"]
        sent.extend(targets)
        return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})

    world.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(side_effect=create)
    r = client.post("/jobs/run?job=load.yaml", headers=H)
    plan = task_id(r.text)
    html = wait_task(client, plan)
    assert not sent and not [c for c in world.calls if c.request.method in WRITES]
    assert "This run will write to Dataverse:" in html
    assert (
        "<code>contact</code>: 2 creates &mdash; environment org.crm.dynamics.com, profile dev"
    ) in html
    assert "Yes, run it" in html
    # The plan's proposed changes, downloadable.
    assert "Proposed changes" in html and "nothing was written" in html
    assert "contoso-load - Load contacts (dry run).csv" in html
    plan_run = re.search(r'href="/runs/(\d+)\?', html).group(1)
    got = client.get(f"/runs/{plan_run}/changes/0?profile=dev")
    assert got.status_code == 200
    assert got.text.splitlines()[0] == "action,table,contactid,lastname,note"

    r = client.post(f"/jobs/run/confirm?job=load.yaml&task={plan}", headers=H)
    html = wait_task(client, task_id(r.text))
    assert ">ok<" in html and len(sent) == 2, html
    assert "Changes sent" in html and "contoso-load - Load contacts.csv" in html
    run_id = re.search(r'href="/runs/(\d+)\?', html).group(1)
    got = client.get(f"/runs/{run_id}/changes/0?profile=dev")
    lines = got.text.splitlines()
    assert lines[0] == "action,table,contactid,lastname,note,result,error"
    assert lines[1].startswith("create,contact,") and lines[1].endswith(",ok,")
    page = client.get(f"/runs/{run_id}?profile=dev")
    assert "Changes sent" in page.text and f"/runs/{run_id}/changes/0?" in page.text
    # The dry run's file is still there for its own run.
    assert client.get(f"/runs/{plan_run}/changes/0?profile=dev").status_code == 200


def test_job_without_change_files_keeps_only_the_dry_runs(client, jobs_dir, world):
    writable()
    write(jobs_dir, "data/load.csv", "LastName\nLovelace\n")
    write(jobs_dir, "load.yaml", SIMPLE.replace("columns: {}", "columns:\n    lastname: LastName"))
    world.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").respond(
        200, json={"Ids": [str(uuid.uuid4())]}
    )
    r = client.post("/jobs/run?job=load.yaml", headers=H)
    plan = task_id(r.text)
    html = wait_task(client, plan)
    assert "<code>contact</code>: 1 create &mdash;" in html
    # Every dry run keeps its proposed changes and a review workbook.
    assert "Proposed changes" in html and "Review workbook" in html
    plan_run = re.search(r'href="/runs/(\d+)\?', html).group(1)
    assert client.get(f"/runs/{plan_run}/changes/0?profile=dev").status_code == 200
    r = client.post(f"/jobs/run/confirm?job=load.yaml&task={plan}", headers=H)
    html = wait_task(client, task_id(r.text))
    assert ">ok<" in html and "Changes sent" not in html
    run_id = re.search(r'href="/runs/(\d+)\?', html).group(1)
    assert client.get(f"/runs/{run_id}/changes/0?profile=dev").status_code == 404
    assert client.get(f"/runs/{run_id}/review?profile=dev").status_code == 404


FLOW = """\
flow: contoso-nightly
profile: dev
tasks:
  - {name: load, type: job, job: load.yaml}
  - {name: export, type: job, job: local.yaml}
  - {name: listing, type: job, job: list.yaml}
"""

FILES_ONLY = """\
job: contoso-list
profile: dev
sources:
  input:
    type: csv
    path: data/load.csv
destinations:
- type: csv
  from: input
  path: out/list.csv
"""


def test_flow_confirm_lists_writes_and_read_only_profiles_run_dry(client, jobs_dir, world):
    job = SIMPLE.replace("columns: {}", "columns:\n    lastname: LastName")
    write(jobs_dir, "data/load.csv", "LastName\nLovelace\n")
    write(jobs_dir, "load.yaml", job)
    write(jobs_dir, "local.yaml", job.replace("profile: dev\n", "profile: dev\nlocal_only: true\n"))
    write(jobs_dir, "list.yaml", FILES_ONLY)
    write(jobs_dir, "nightly.flow.yaml", FLOW)
    writable()
    r = client.post("/flows/run?flow=nightly.flow.yaml", data={"dry": "0"}, headers=HX)
    assert r.status_code == 200
    assert "This run will write to Dataverse:" in r.text
    assert "<code>contact</code>: create" in r.text and "(task load)" in r.text
    assert "environment org.crm.dynamics.com, profile dev" in r.text and URL in r.text
    assert "task export: local files only" in r.text
    assert "Yes, run it" in r.text and "allow-writes" not in r.text
    # dev read-only: Run starts without asking. The task writing to dev runs dry by
    # itself; the task that only writes a local file writes it.
    save_profiles({"dev": Profile(url=URL, auth=AuthMode.AZCLI)})
    r = client.post("/flows/run?flow=nightly.flow.yaml", data={"dry": "0"}, headers=HX)
    assert "Run (environment is read-only)" in r.text and "Yes, run it" not in r.text
    t = client.app.state.flows.tasks.latest_for("nightly.flow.yaml")
    t.wait(20)
    rep = t.report
    assert not rep.dry_run and rep.status == "succeeded", (t.error, rep)
    assert {k: v.status for k, v in rep.tasks.items()} == {
        "load": "succeeded",
        "export": "succeeded",
        "listing": "succeeded",
    }
    assert any("task load:" in w and "ran as a dry run" in w for w in rep.warnings)
    assert (jobs_dir / "out" / "list.csv").read_text("utf-8-sig").splitlines() == [
        "LastName",
        "Lovelace",
    ]
    assert not [c for c in world.calls if c.request.method in WRITES]
    html = client.get(f"/flows/task/{t.id}").text
    assert "ran as dry runs and wrote nothing there" in html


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


def current_contacts(world) -> None:
    world.get(BASE + "contacts").respond(
        json={
            "value": [
                {"contactid": P1, "lastname": "Lovelace"},
                {"contactid": P2, "lastname": "Hoper"},
            ]
        }
    )


def test_run_on_a_read_only_environment_is_a_dry_run_with_a_review(client, jobs_dir, world):
    write(jobs_dir, "data/names.csv", f"Id,LastName\n{P1},Lovelace\n{P2},Hopper\n")
    write(jobs_dir, "names.yaml", UPDATE)
    current_contacts(world)
    r = client.post("/jobs/run?job=names.yaml", headers=H)
    assert "Dry run (environment is read-only)" in r.text
    html = wait_task(client, task_id(r.text))
    assert not [c for c in world.calls if c.request.method in WRITES]
    assert "is read-only, so this ran as a dry run. Nothing was written." in html
    assert "Yes, run it" not in html
    # The review: download, summary and the first rows, a changed value emphasised.
    run_id = re.search(r'href="/runs/(\d+)/review\?profile=dev"', html).group(1)
    assert "Review workbook" in html and "Fix names" in html
    assert (
        '<td class="chg"><span class="was">Hoper</span> &rarr; <span class="will">Hopper</span>'
        in html
    )
    assert '<span class="same">Lovelace</span>' in html
    got = client.get(f"/runs/{run_id}/review?profile=dev")
    assert got.status_code == 200 and got.content[:2] == b"PK"
    page = client.get(f"/runs/{run_id}?profile=dev").text
    assert "read-only, dry run" in page and "ran as a dry run. Nothing was written." in page
    assert "Review workbook" in page and 'class="chg"' in page


def test_a_real_run_needs_the_confirm_post(client, jobs_dir, world):
    writable()
    write(jobs_dir, "data/names.csv", f"Id,LastName\n{P1},Lovelace\n{P2},Hopper\n")
    write(jobs_dir, "names.yaml", UPDATE)
    current_contacts(world)
    update = world.post(BASE + "contacts/Microsoft.Dynamics.CRM.UpdateMultiple").respond(204)
    # Run plans (a dry run) and asks; nothing is written yet.
    r = client.post("/jobs/run?job=names.yaml", headers=H)
    plan = task_id(r.text)
    html = wait_task(client, plan)
    assert not update.called and "Yes, run it" in html
    assert "(1 changed, 1 unchanged)" in html and URL in html
    assert "Download review workbook" in html
    # Without a finished plan of this job the confirm POST refuses.
    for bad in ("nope", ""):
        r = client.post(f"/jobs/run/confirm?job=names.yaml&task={bad}", headers=H)
        assert "dry run first" in r.text
    dry = task_id(client.post("/jobs/dryrun?job=names.yaml", headers=H).text)
    wait_task(client, dry)
    r = client.post(f"/jobs/run/confirm?job=names.yaml&task={dry}", headers=H)
    assert "dry run first" in r.text and not update.called
    # The confirm POST of the plan writes.
    r = client.post(f"/jobs/run/confirm?job=names.yaml&task={plan}", headers=H)
    html = wait_task(client, task_id(r.text))
    assert update.called and ">ok<" in html


def test_a_real_flow_run_needs_the_confirm_post(client, jobs_dir, world):
    writable()
    write(jobs_dir, "data/names.csv", f"Id,LastName\n{P1},Lovelace\n")
    write(jobs_dir, "names.yaml", UPDATE)
    write(
        jobs_dir,
        "names.flow.yaml",
        "flow: contoso-names\nprofile: dev\ntasks:\n  - {name: load, type: job, job: names.yaml}\n",
    )
    current_contacts(world)
    update = world.post(BASE + "contacts/Microsoft.Dynamics.CRM.UpdateMultiple").respond(204)
    for data in ({"dry": "0"}, {"dry": "0", "confirm": "0"}, {}):
        r = client.post("/flows/run?flow=names.flow.yaml", data=data, headers=HX)
        assert "Yes, run it" in r.text and 'name="confirm" value="1"' in r.text
    assert client.app.state.flows.tasks.latest_for("names.flow.yaml") is None
    assert not update.called
    assert "No dry run of this flow yet" in r.text
    # A dry run, then the dialog links its review workbook.
    client.post("/flows/run?flow=names.flow.yaml", data={"dry": "1"}, headers=HX)
    t = client.app.state.flows.tasks.latest_for("names.flow.yaml")
    t.wait(20)
    assert t.report.review_file and not update.called
    r = client.post("/flows/run?flow=names.flow.yaml", data={"dry": "0"}, headers=HX)
    assert f"/runs/{t.run_id}/review?profile=dev" in r.text
    r = client.post(
        "/flows/run?flow=names.flow.yaml", data={"dry": "0", "confirm": "1"}, headers=HX
    )
    t = client.app.state.flows.tasks.latest_for("names.flow.yaml")
    t.wait(20)
    assert update.called and t.report.status == "succeeded", (t.error, t.report)


FILE_JOB = """\
job: contoso-export
profile: dev
sources:
  people:
    type: csv
    path: data/people.csv
destinations:
- type: csv
  name: copy
  from: people
  path: out/people.csv
"""


def test_file_outputs_are_listed_and_downloadable(client, jobs_dir):
    write(jobs_dir, "data/people.csv", "name\nLovelace\nHopper\n")
    write(jobs_dir, "export.yaml", FILE_JOB)
    r = client.post("/jobs/dryrun?job=export.yaml&profile=dev", headers=H)
    html = wait_task(client, task_id(r.text))
    assert "File previews" in html and "Files written" not in html
    assert not (jobs_dir / "out" / "people.csv").exists()
    dry_run = re.search(r'href="/runs/(\d+)\?', html).group(1)
    assert f'href="/runs/{dry_run}/output/0?profile=dev"' in html
    got = client.get(f"/runs/{dry_run}/output/0?profile=dev")
    assert got.status_code == 200 and got.text.lstrip("\ufeff").splitlines() == [
        "name",
        "Lovelace",
        "Hopper",
    ]

    # A local-only run writes its files for real (on a read-only environment too).
    write(
        jobs_dir,
        "export.yaml",
        FILE_JOB.replace("profile: dev\n", "profile: dev\nlocal_only: true\n"),
    )
    r = client.post("/jobs/run?job=export.yaml&profile=dev", headers=H)
    html = wait_task(client, task_id(r.text))
    assert "Files written" in html and "File previews" not in html, html
    run_id = re.search(r'href="/runs/(\d+)\?', html).group(1)
    got = client.get(f"/runs/{run_id}/output/0?profile=dev")
    assert got.status_code == 200 and got.text.splitlines()[1:] == ["Lovelace", "Hopper"]
    assert str(jobs_dir / "out" / "people.csv") in html
    page = client.get(f"/runs/{run_id}?profile=dev").text
    assert "Files written" in page and f"/runs/{run_id}/output/0?" in page
    assert client.get(f"/runs/{run_id}/output/7?profile=dev").status_code == 404


def test_a_job_that_only_writes_files_runs_on_a_read_only_environment(client, jobs_dir, world):
    save_profiles({"dev": Profile(url=URL, auth=AuthMode.AZCLI)})
    write(jobs_dir, "data/load.csv", "LastName\nLovelace\n")
    write(jobs_dir, "list.yaml", FILES_ONLY)
    r = client.post("/jobs/run?job=list.yaml", headers=H)
    html = wait_task(client, task_id(r.text))
    assert "read-only" not in html and "Yes, run it" not in html
    assert (jobs_dir / "out" / "list.csv").read_text("utf-8-sig").splitlines() == [
        "LastName",
        "Lovelace",
    ]
    # A job that writes to the read-only environment still only dry-runs.
    job = SIMPLE.replace("columns: {}", "columns:\n    lastname: LastName")
    write(jobs_dir, "load.yaml", job)
    r = client.post("/jobs/run?job=load.yaml", headers=H)
    html = wait_task(client, task_id(r.text))
    assert "Dry run (environment is read-only)" in html
    assert not [c for c in world.calls if c.request.method in WRITES]
