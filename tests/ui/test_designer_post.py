from __future__ import annotations

import pytest
import yaml
from conftest import TOKEN
from designer_fixtures import PEOPLE_CSV, wait_task, write

from d365tool.config import DataConnection, save_data_connections
from d365tool.ui import dag
from d365tool.ui.designer import DEST_TYPES, SOURCE_MODELS

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}

FILE_JOB = """\
job: files
profile: dev
sources:
  people:
    type: csv
    path: data/people.csv
destinations:
- type: csv
  from: people
  path: out/people.csv
post:
- action: copy
  from: out/*.csv
  to: archive/
  if_exists: overwrite
"""


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


def test_post_actions_in_the_graph():
    g = dag.build_graph(yaml.safe_load(FILE_JOB))
    post = g.nodes["post:0"]
    assert post.kind == "post" and post.title == "1. Copy files"
    assert post.subtitle == "out/*.csv → archive/"
    assert post.layer == max(n.layer for n in g.real_nodes())
    assert any(e.src == "dest:0" and e.dst == "post:0" and e.kind == "after" for e in g.edges)
    svg = str(dag.render_svg(g, "/x?node="))
    assert 'data-node="post:0"' in svg and "e-after" in svg and "icons.svg#copy" in svg


def test_add_edit_and_remove_a_post_action(client, jobs_dir):
    write(jobs_dir, "data/people.csv", PEOPLE_CSV)
    path = write(jobs_dir, "files.yaml", FILE_JOB)
    page = client.get("/jobs/edit?job=files.yaml").text
    assert "kind=post&action=move" in page and "After the job" in page
    r = client.post("/jobs/add?job=files.yaml&kind=post&action=move", headers=HX)
    assert r.headers["HX-Redirect"].endswith("node=post%3A1")
    posts = yaml.safe_load(path.read_text())["post"]
    assert posts[1] == {"action": "move", "from": "out/*.csv", "to": "archive/"}
    assert (
        client.post("/jobs/add?job=files.yaml&kind=post&action=nuke", headers=H).status_code == 400
    )

    save_data_connections(
        {"box": DataConnection(kind="sftp", host="h", user="u", auth="agent"),
         "db": DataConnection(kind="postgres", host="h", user="u", password="env:X")}
    )  # fmt: skip
    p = client.get("/jobs/edit?job=files.yaml&node=post:1&panel=1", headers={"HX-Request": "1"})
    assert p.status_code == 200 and "After the job: move" in p.text
    assert '<option value="box" >box (sftp)</option>' in p.text.replace("  ", " ")
    assert "db (postgres)" not in p.text  # only file stores
    assert 'class="loc-scheme"' in p.text and 'name="f.from"' in p.text
    form = {
        "csrf": TOKEN,
        "f.action": "move",
        "f.from": "sftp://h/in/*.csv",
        "f.to": "done/",
        "f.if_exists": "skip",
        "f.if_missing": "ignore",
        "f.connection": "",
        "f.to_connection": "box",
        "f.description": "",
    }
    r = client.post("/jobs/node?job=files.yaml&node=post:1", data=form)
    assert "Saved." in r.text, r.text[:2000]
    saved = yaml.safe_load(path.read_text())["post"][1]
    assert saved == {
        "action": "move",
        "from": "sftp://h/in/*.csv",
        "to": "done/",
        "if_exists": "skip",
        "if_missing": "ignore",
        "to_connection": "box",
    }
    assert 'value="sftp://" selected' in r.text
    r = client.post("/jobs/remove?job=files.yaml&node=post:0", headers=HX)
    assert len(yaml.safe_load(path.read_text())["post"]) == 1


def test_dry_run_lists_post_actions(client, jobs_dir):
    write(jobs_dir, "data/people.csv", PEOPLE_CSV)
    write(jobs_dir, "files.yaml", FILE_JOB.replace("from: out/*.csv", "from: data/*.csv"))
    r = client.post("/jobs/dryrun?job=files.yaml", headers=H)
    task_id = r.text.split('id="task-', 1)[1].split('"', 1)[0]
    html = wait_task(client, task_id)
    assert "After the job" in html and "planned, nothing moved yet" in html
    assert "copy" in html and "archive" in html


@pytest.mark.parametrize("typ", sorted(SOURCE_MODELS))
def test_every_source_type_has_a_form(client, jobs_dir, typ):
    write(jobs_dir, "files.yaml", FILE_JOB)
    r = client.get(f"/jobs/node/form?job=files.yaml&node=source:people&type={typ}", headers=HX)
    assert r.status_code == 200 and 'id="node-form"' in r.text


@pytest.mark.parametrize("typ", DEST_TYPES)
def test_every_destination_type_has_a_form(client, jobs_dir, typ):
    write(jobs_dir, "files.yaml", FILE_JOB)
    r = client.get(f"/jobs/node/form?job=files.yaml&node=dest:0&type={typ}", headers=HX)
    assert r.status_code == 200 and 'id="node-form"' in r.text


def test_file_source_has_connection_picker_and_location_builder(client, jobs_dir):
    write(jobs_dir, "files.yaml", FILE_JOB)
    save_data_connections({"lake": DataConnection(kind="s3", container="b")})
    r = client.get("/jobs/edit?job=files.yaml&node=source:people&panel=1", headers=HX)
    assert "lake (s3)" in r.text and 'data-loc-for="fld-f-path"' in r.text
    r = client.get("/jobs/node/form?job=files.yaml&node=source:people&type=postgres", headers=HX)
    assert 'list="fld-f-connection-dl"' in r.text
