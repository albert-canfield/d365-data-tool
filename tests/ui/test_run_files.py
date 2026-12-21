"""A flow run's Files list: every file its job tasks left, with the task that wrote it, a
download link and Show in folder, on the designer's Run card and on the run page."""

from __future__ import annotations

import html as htmllib
import re

import pytest
from conftest import BASE, TOKEN
from designer_fixtures import SIMPLE, write
from engine.fixtures import ENTITY_LIST, mock_contact_metadata

from d365tool.config import AuthMode, Profile, save_profiles
from d365tool.store import open_store
from d365tool.ui.runview import flow_files

H = {"X-CSRF-Token": TOKEN}
URL = "https://org.crm.dynamics.com"

EXPORT = """\
job: contoso-export
profile: dev
sources:
  people:
    type: csv
    path: data/people.csv
destinations:
- type: csv
  name: copy
  description: People list
  from: people
  path: out/people.csv
  dry_run_copy: true
"""

FLOW = """\
flow: contoso-nightly
profile: dev
tasks:
  - {name: load, type: job, job: load.yaml}
  - {name: export, type: job, job: export.yaml, after: [load]}
"""


@pytest.fixture(autouse=True)
def world(offline):
    offline.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    mock_contact_metadata(offline, BASE)
    return offline


def dry_flow(client, jobs_dir):
    save_profiles({"dev": Profile(url=URL, auth=AuthMode.AZCLI, allow_writes=True)})
    write(jobs_dir, "data/load.csv", "LastName\nLovelace\nHopper\n")
    write(jobs_dir, "data/people.csv", "name\nLovelace\n")
    job = SIMPLE.replace("columns: {}", "columns:\n    lastname: LastName")
    write(
        jobs_dir, "load.yaml", job.replace("profile: dev\n", "profile: dev\nchange_files: true\n")
    )
    write(jobs_dir, "export.yaml", EXPORT)
    write(jobs_dir, "nightly.flow.yaml", FLOW)
    client.post("/flows/run?flow=nightly.flow.yaml", data={"dry": "1"}, headers=H)
    t = client.app.state.flows.tasks.latest_for("nightly.flow.yaml")
    t.wait(20)
    assert t.report.status == "succeeded", (t.error, t.report)
    return t


def rows(page: str) -> list[str]:
    table = re.search(r"<table class=\"runfiles\".*?<tbody>(.*?)</tbody>", page, re.S)
    assert table, page
    return [htmllib.unescape(r) for r in re.findall(r"<tr>(.*?)</tr>", table.group(1), re.S)]


def test_a_flow_run_lists_every_file_of_its_job_tasks(client, jobs_dir):
    t = dry_flow(client, jobs_dir)
    with open_store("dev") as store:
        files = flow_files(store, t.report)
    by_kind = [(f["task"], f["kind"]) for f in files]
    assert by_kind == [
        (None, "review workbook"),
        ("load", "review workbook"),
        ("load", "proposed changes"),
        ("export", "dry-run file"),
    ]
    load_run, export_run = (t.report.tasks[k].job_runs[0] for k in ("load", "export"))
    assert files[0]["url"] == f"/runs/{t.run_id}/review"
    assert files[2]["url"] == f"/runs/{load_run}/changes/0" and files[2]["rows"] == 2
    export = files[3]
    assert export["url"] == f"/runs/{export_run}/output/0" and export["rows"] == 1
    # The file to show in the folder is the '(dry run)' copy next to the real file.
    assert export["path"] == str(jobs_dir / "out" / "people (dry run).csv")

    for page in (
        client.get(f"/flows/task/{t.id}").text,
        client.get(f"/runs/{t.run_id}?profile=dev").text,
    ):
        assert "Files" in page and "4 written by this run" in page
        got = rows(page)
        assert len(got) == 4
        assert "<code>load</code>" in got[2] and "proposed changes" in got[2]
        assert f'href="/runs/{load_run}/changes/0?profile=dev" download' in got[2]
        assert f'data-reveal="{export["path"]}"' in got[3] and "Show in folder" in got[3]
    got = client.get(f"/runs/{export_run}/output/0?profile=dev")
    assert got.status_code == 200 and "Lovelace" in got.text


def test_a_job_run_of_another_store_gets_no_download_link(client, jobs_dir):
    t = dry_flow(client, jobs_dir)
    rep = t.report.model_copy(deep=True)
    for j in rep.job_logs:
        j["run_id"] = 99999
    with open_store("dev") as store:
        files = flow_files(store, rep)
    assert [f["url"] for f in files[1:]] == [None, None, None]
    assert all(f["path"] for f in files)
