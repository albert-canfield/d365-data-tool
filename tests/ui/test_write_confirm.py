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


def test_job_without_change_files_lists_none(client, jobs_dir, world):
    writable()
    write(jobs_dir, "data/load.csv", "LastName\nLovelace\n")
    write(jobs_dir, "load.yaml", SIMPLE.replace("columns: {}", "columns:\n    lastname: LastName"))
    html = wait_task(client, task_id(client.post("/jobs/run?job=load.yaml", headers=H).text))
    assert "<code>contact</code>: 1 create &mdash;" in html
    assert "Proposed changes" not in html
    run_id = re.search(r'href="/runs/(\d+)\?', html).group(1)
    assert client.get(f"/runs/{run_id}/changes/0?profile=dev").status_code == 404


FLOW = """\
flow: contoso-nightly
profile: dev
tasks:
  - {name: load, type: job, job: load.yaml}
  - {name: export, type: job, job: local.yaml}
"""


def test_flow_confirm_lists_writes_and_refuses_read_only_profiles(client, jobs_dir):
    job = SIMPLE.replace("columns: {}", "columns:\n    lastname: LastName")
    write(jobs_dir, "load.yaml", job)
    write(jobs_dir, "local.yaml", job.replace("profile: dev\n", "profile: dev\nlocal_only: true\n"))
    write(jobs_dir, "nightly.flow.yaml", FLOW)
    r = client.post("/flows/run?flow=nightly.flow.yaml", data={"dry": "0"}, headers=HX)
    assert r.status_code == 200
    assert "This run will write to Dataverse:" in r.text
    assert "<code>contact</code>: create" in r.text and "(task load)" in r.text
    assert "environment org.crm.dynamics.com, profile dev" in r.text
    assert "task export: local files only" in r.text
    # dev is read-only: no way to run it for real from here.
    assert "d365 profile set dev --allow-writes" in r.text
    assert "Yes, run it" not in r.text
    writable()
    r = client.post("/flows/run?flow=nightly.flow.yaml", data={"dry": "0"}, headers=HX)
    assert "Yes, run it" in r.text and "allow-writes" not in r.text
