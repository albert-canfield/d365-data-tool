"""Local-only jobs in the app: the badge, the run button, and the change files of a run."""

from __future__ import annotations

import pytest
from conftest import TOKEN
from designer_fixtures import PEOPLE_CSV, wait_task, write

from d365tool.metadata.models import AttributeMeta, EntityMeta
from d365tool.store import open_store

H = {"X-CSRF-Token": TOKEN}

LOCAL = """\
job: contoso-people
profile: dev
local_only: true
sources:
  people:
    type: csv
    path: data/people.csv
destinations:
- name: load_contacts
  entity: contact
  from: people
  action: create
  columns:
    lastname: last
  options: {disable_plugins: true}
- type: csv
  description: Created ids
  from: load_contacts
  path: out/created.csv
"""


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


@pytest.fixture
def local_job(jobs_dir, profiles):
    write(jobs_dir, "data/people.csv", PEOPLE_CSV)
    contact = EntityMeta(
        logical_name="contact",
        entity_set_name="contacts",
        primary_id_attribute="contactid",
        attributes={
            "contactid": AttributeMeta(
                logical_name="contactid", attribute_type="Uniqueidentifier", is_primary_id=True
            ),
            "lastname": AttributeMeta(logical_name="lastname", attribute_type="String"),
        },
    )
    with open_store("dev") as s:
        s.put_meta_json("contact", "contacts", contact.model_dump_json())
    return write(jobs_dir, "people.yaml", LOCAL)


def test_designer_shows_the_badge_and_the_local_run_button(client, local_job, jobs_dir):
    r = client.get("/jobs/edit?job=people.yaml")
    assert r.status_code == 200
    assert "Local files only" in r.text and "Run (local files only)" in r.text
    assert 'class="badge local"' in r.text
    panel = client.get(
        "/jobs/edit?job=people.yaml&node=job&panel=1", headers={**H, "HX-Request": "true"}
    )
    assert panel.status_code == 200
    assert "local_only" in panel.text and "changes_folder" in panel.text
    assert "write change files (CSV) instead" in panel.text
    write(jobs_dir, "other.yaml", LOCAL.replace("local_only: true\n", ""))
    r = client.get("/jobs/edit?job=other.yaml")
    assert "Run (local files only)" not in r.text and "Run&hellip;" in r.text


def test_validate_says_local_only_without_the_logic_warning(client, local_job):
    r = client.post("/jobs/validate?job=people.yaml", data={"offline": "1"}, headers=H)
    assert r.status_code == 200
    assert "local only: Dataverse destinations write change files to" in r.text
    assert "plug-in steps" not in r.text


def test_local_run_on_a_read_only_environment_lists_its_change_files(
    client, local_job, jobs_dir, offline
):
    r = client.post("/jobs/run?job=people.yaml", headers=H)
    assert r.status_code == 200 and "read-only" not in r.text
    task_id = r.text.split('id="task-', 1)[1].split('"', 1)[0]
    html = wait_task(client, task_id)
    assert "Run (local files only)" in html and "Change files" in html, html
    assert "Yes, run it" not in html
    assert not [c for c in offline.calls if c.request.method != "GET"]
    run_id = html.split('href="/runs/', 1)[1].split("?", 1)[0]
    link = f"/runs/{run_id}/changes/0?profile=dev"
    assert link in html
    got = client.get(link)
    assert got.status_code == 200
    lines = got.text.splitlines()
    assert lines[0] == "action,table,contactid,lastname,note"
    assert lines[1].startswith("create,contact,00000000-0000-0000-dddd-")
    assert (jobs_dir / "out" / "created.csv").exists()
    assert (jobs_dir / "output" / "changes" / "contoso-people - load_contacts.csv").exists()
    assert client.get(f"/runs/{run_id}/changes/1?profile=dev").status_code == 404
    page = client.get(f"/runs/{run_id}?profile=dev")
    assert "local files only" in page.text and f"/runs/{run_id}/changes/0?" in page.text
