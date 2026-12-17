from __future__ import annotations

import re

import pytest
from conftest import TOKEN
from designer_fixtures import CHAINED, PEOPLE_CSV, write

from d365tool.jobs import load_job
from d365tool.ui import dag
from d365tool.ui.dag import NODE_H, NODE_W
from d365tool.ui.workspace import PathError, Workspace

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


@pytest.fixture
def chained(jobs_dir):
    write(jobs_dir, "data/people.csv", PEOPLE_CSV)
    return write(jobs_dir, "people.yaml", CHAINED)


def test_workspace_list_create_duplicate_delete(client, jobs_dir, chained):
    write(jobs_dir, "sub/other.yml", "job: nested-job\nenabled: false\n")
    write(jobs_dir, "notes.yaml", "just: a mapping\n")
    r = client.get("/jobs")
    assert r.status_code == 200
    assert "contoso-people" in r.text and "people.yaml" in r.text
    assert "nested-job" not in r.text and 'href="/jobs?folder=sub"' in r.text
    sub = client.get("/jobs?folder=sub")
    assert "nested-job" in sub.text and "other.yml" in sub.text and "disabled" in sub.text
    assert "notes.yaml" not in r.text and "never" in r.text

    r = client.post(
        "/jobs/new", data={"csrf": TOKEN, "name": "contoso accounts"}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"] == "/jobs/edit?job=contoso-accounts.yaml"
    job = load_job(jobs_dir / "contoso-accounts.yaml")
    assert job.job == "contoso accounts" and job.profile == "dev"
    dup = client.post("/jobs/new", data={"csrf": TOKEN, "name": "contoso accounts"})
    assert dup.status_code == 400 and "already exists" in dup.text
    bad = client.post("/jobs/new", data={"csrf": TOKEN, "name": "../evil"})
    assert bad.status_code == 400 and not (jobs_dir.parent / "evil.yaml").exists()

    r = client.post(
        "/jobs/duplicate?job=people.yaml",
        data={"csrf": TOKEN, "name": "people-copy"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    copy = (jobs_dir / "people-copy.yaml").read_text()
    assert "# Contoso nightly people load" in copy and "job: people-copy" in copy

    confirm = client.get("/jobs/confirm-delete?job=people-copy.yaml")
    assert "Delete people-copy.yaml?" in confirm.text and "hx-post" in confirm.text
    assert (jobs_dir / "people-copy.yaml").exists()
    r = client.post("/jobs/delete?job=people-copy.yaml", headers=HX)
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/jobs"
    assert not (jobs_dir / "people-copy.yaml").exists()


def test_dag_layout_for_chained_job(chained):
    job = load_job(chained)
    import yaml

    g = dag.build_graph(yaml.safe_load(CHAINED), job.execution_order())
    nodes = g.real_nodes()
    assert len(nodes) == 7
    assert len(g.edges) == 7
    kinds = {(e.src, e.dst): e.kind for e in g.edges}
    assert kinds[("step:0", "source:accounts")] == "key_filter"
    assert kinds[("dest:0", "dest:1")] == "errors"
    assert kinds[("dest:0", "dest:2")] == "output"
    for e in g.edges:
        assert g.nodes[e.dst].layer > g.nodes[e.src].layer
        assert len(e.points) >= 2
    assert {n.id: n.layer for n in nodes} == {
        "source:people": 0,
        "step:0": 1,
        "source:accounts": 2,
        "step:1": 3,
        "dest:0": 4,
        "dest:1": 5,
        "dest:2": 5,
    }
    # The long edge clean -> joined is routed through a dummy point in column 2.
    assert any(n.dummy and n.layer == 2 for n in g.nodes.values())
    boxes = [(n.x, n.y, n.x + NODE_W, n.y + NODE_H) for n in g.nodes.values()]
    for i, a in enumerate(boxes):
        for b in boxes[i + 1 :]:
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1], (a, b)
        assert a[2] <= g.width and a[3] <= g.height
    svg = str(dag.render_svg(g, "/x?node="))
    assert svg.count('class="node') == 7 and svg.count('class="edge') == 7


def test_dag_handles_unknown_tables_and_cycles():
    data = {
        "job": "x",
        "steps": [
            {"name": "a", "sql": "SELECT * FROM b"},
            {"name": "b", "sql": "SELECT * FROM a JOIN nowhere ON 1=1"},
            {"name": "c", "sql": "SELECT * FROM ("},
        ],
    }
    g = dag.build_graph(data)
    assert "missing:nowhere" in g.nodes and g.nodes["missing:nowhere"].errors
    assert g.nodes["step:2"].errors
    assert len(g.real_nodes()) == 4


def test_designer_page_and_panels(client, chained):
    r = client.get("/jobs/edit?job=people.yaml")
    assert r.status_code == 200
    assert "<svg" in r.text and 'data-node="dest:0"' in r.text
    assert "Validate" in r.text and "Dry run" in r.text and "data-code-tab" in r.text
    assert 'href="/jobs/code?job=people.yaml' in r.text and 'id="hist-dlg"' in r.text
    for node in ("source:people", "source:accounts", "step:1", "dest:0", "dest:1", "job"):
        p = client.get(f"/jobs/edit?job=people.yaml&node={node}&panel=1", headers=HX)
        assert p.status_code == 200, node
        assert 'id="node-form"' in p.text and 'hx-swap-oob="true"' in p.text, node
    p = client.get("/jobs/edit?job=people.yaml&node=source:accounts&panel=1", headers=HX)
    assert "Key filter" in p.text and "Explain SQL" in p.text and "fetchxml" in p.text.lower()
    p = client.get("/jobs/edit?job=people.yaml&node=dest:0&panel=1", headers=HX)
    assert "Open mapping editor" in p.text and "Batch size" in p.text
    # A full page with a node selected renders the panel server-side.
    full = client.get("/jobs/edit?job=people.yaml&node=step:0")
    assert "Step clean" in full.text and "<html" in full.text
    assert (
        client.get("/jobs/edit?job=people.yaml&node=step:9&panel=1", headers=HX).status_code == 404
    )
    # Type switch re-renders the form for the other model.
    sw = client.get("/jobs/node/form?job=people.yaml&node=source:people&type=xlsx", headers=HX)
    assert "Header row" in sw.text and "Delimiter" not in sw.text


def test_save_node_keeps_comments_and_order(client, jobs_dir, chained):
    form = {
        "csrf": TOKEN,
        "type": "csv",
        "name": "people",
        "f.path": "data/people.csv",
        "f.delimiter": ";",
        "f.encoding": "utf-8",
        "f.header": ["0", "1"],
        "f.trim": ["0", "1"],
        "f.skip_rows": "0",
        "f.empty_as_null": "0",
        "f.skip_empty_rows": ["0", "1"],
        "f.quote": '"',
    }
    r = client.post("/jobs/node?job=people.yaml&node=source:people", data=form, headers=HX)
    assert r.status_code == 200 and "Saved." in r.text, r.text
    text = chained.read_text()
    assert text.splitlines()[0] == "# Contoso nightly people load"
    assert "profile: dev   # the dev profile" in text
    assert "  # existing accounts, only those the file mentions" in text
    assert "key_filter: {attribute: accountnumber, from: clean, column: company_no}" in text
    src = text[text.index("  people:") : text.index("  # existing")]
    assert src.splitlines() == [
        "  people:",
        "    type: csv",
        "    path: data/people.csv",
        "    delimiter: ;",
        "    trim: true",
    ]
    old = CHAINED.splitlines()
    new = text.splitlines()
    assert [x for x in new if x not in old] == ["    delimiter: ;", "    trim: true"]
    assert (jobs_dir / "people.yaml.bak").read_text() == CHAINED
    assert load_job(chained).sources["people"].delimiter == ";"


def test_save_step_and_rename_source(client, chained):
    r = client.post(
        "/jobs/node?job=people.yaml&node=step:0",
        data={
            "csrf": TOKEN,
            "f.name": "clean",
            "f.sql": (
                "SELECT trim(first) AS firstname,\r\n"
                "  trim(last) AS lastname, company_no\r\nFROM people"
            ),
            "f.description": "Trim names",
            "f.todo": "",
        },
        headers=HX,
    )
    assert "Saved." in r.text
    text = chained.read_text()
    assert "  sql: |-\n    SELECT trim(first) AS firstname,\n      trim(last)" in text
    assert "  description: Trim names" in text
    form = {"csrf": TOKEN, "type": "csv", "name": "staff", "f.path": "data/people.csv"}
    r = client.post("/jobs/node?job=people.yaml&node=source:people", data=form, headers=HX)
    assert "Saved." in r.text and "Source staff" in r.text
    assert "  staff:\n    type: csv" in chained.read_text()
    # The step still reads `people`: the diagram shows the unknown table.
    assert 'data-node="missing:people"' in r.text


def test_invalid_save_is_refused(client, chained):
    before = chained.read_text()
    r = client.post(
        "/jobs/node?job=people.yaml&node=dest:0",
        data={
            "csrf": TOKEN,
            "type": "dataverse",
            "f.entity": "contact",
            "f.from": "joined",
            "f.action": "create",
            "f.options.batch_size": "5000",
        },
        headers=HX,
    )
    assert "msg err" in r.text and "batch_size" in r.text
    assert chained.read_text() == before
    r = client.post(
        "/jobs/node?job=people.yaml&node=dest:0",
        data={"csrf": TOKEN, "type": "dataverse", "f.options.batch_size": "lots"},
        headers=HX,
    )
    assert "msg err" in r.text and chained.read_text() == before


def test_add_and_remove_nodes(client, jobs_dir):
    client.post("/jobs/new", data={"csrf": TOKEN, "name": "blank"})
    p = jobs_dir / "blank.yaml"
    for kind in ("source", "step", "dest", "file"):
        r = client.post(f"/jobs/add?job=blank.yaml&kind={kind}", headers=HX)
        assert r.status_code == 204 and "node=" in r.headers["hx-redirect"]
    job = load_job(p)
    assert list(job.sources) == ["source1"]
    assert job.steps[0].sql == 'SELECT * FROM "source1"'
    assert [d.from_ for d in job.destinations] == ["step1", "step1"]
    assert "sources:\n  source1:\n" in p.read_text()
    confirm = client.get("/jobs/confirm-remove?job=blank.yaml&node=dest:1")
    assert "Remove this node" in confirm.text
    r = client.post("/jobs/remove?job=blank.yaml&node=dest:1", headers=HX)
    assert r.status_code == 204
    assert len(load_job(p).destinations) == 1


def test_previews(client, chained):
    r = client.post("/jobs/preview?job=people.yaml&node=source:people", headers=H)
    assert "Lovelace" in r.text and "2 of 2 rows" in r.text
    r = client.post("/jobs/preview?job=people.yaml&node=step:0", headers=H)
    assert "<th>firstname</th>" in r.text and ">Ada<" in r.text
    # `joined` reads a Dataverse source; without a reachable profile it is empty but the
    # step still runs, and the key filter is noted.
    r = client.post("/jobs/preview?job=people.yaml&node=dest:0", headers=H)
    assert "<th>accountid</th>" in r.text and "Hopper" in r.text
    assert "key filter not applied" in r.text


def test_validate_highlights_nodes(client, chained):
    text = CHAINED.replace("SELECT c.*, a.accountid", "SELECT c.*, a.accountid, c.nope")
    chained.write_text(text, newline="\n")
    r = client.post("/jobs/validate?job=people.yaml", data={"offline": "1"}, headers=H)
    assert r.status_code == 200
    assert "no such column" in r.text and "badge bad" in r.text
    oob = r.text[r.text.index('hx-swap-oob="true"') :]
    node = re.search(r'<g class="([^"]*)" data-node="step:1"', oob)
    assert node and "has-err" in node.group(1)
    other = re.search(r'<g class="([^"]*)" data-node="step:0"', oob)
    assert other and "has-err" not in other.group(1)


def test_yaml_view_and_download(client, chained):
    r = client.get("/jobs/yaml?job=people.yaml", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/jobs/code?job=people.yaml"
    r = client.get("/jobs/yaml?job=people.yaml")
    assert r.status_code == 200 and 'id="cv-text"' in r.text and "Contoso nightly" in r.text
    d = client.get("/jobs/download?job=people.yaml")
    assert d.headers["content-disposition"] == 'attachment; filename="people.yaml"'
    assert d.text == CHAINED


def test_paths_are_confined(client, jobs_dir, tmp_path, chained):
    secret = tmp_path / "secret.yaml"
    secret.write_text("job: secret\n")
    (jobs_dir / "link.yaml").symlink_to(secret)
    (jobs_dir / "linkdir").symlink_to(tmp_path)
    for ref in (
        "../secret.yaml",
        "/etc/hosts.yaml",
        "link.yaml",
        "linkdir/secret.yaml",
        "..%2Fsecret.yaml",
        "people.txt",
        "sub\\..\\..\\secret.yaml",
    ):
        r = client.get(f"/jobs/edit?job={ref}")
        assert r.status_code in (400, 404), ref
        assert "job: secret" not in client.get(f"/jobs/download?job={ref}").text
    assert "link.yaml" not in client.get("/jobs").text
    ws = Workspace(jobs_dir)
    with pytest.raises(PathError):
        ws.resolve("../secret.yaml")
    # Previews read files inside the jobs folder only.
    (tmp_path / "outside.csv").write_text("a\nsecret-value\n")
    chained.write_text(
        CHAINED.replace("path: data/people.csv", "path: ../outside.csv"), newline="\n"
    )
    r = client.post("/jobs/preview?job=people.yaml&node=source:people", headers=H)
    assert "inside the jobs folder" in r.text and "secret-value" not in r.text
    # Uploads keep only a safe base name and stay under data/.
    r = client.post(
        "/jobs/upload",
        data={"csrf": TOKEN},
        files={"file": ("../../evil name.csv", b"a,b\n1,2\n", "text/csv")},
    )
    assert "data/evil_name.csv" in r.text and (jobs_dir / "data" / "evil_name.csv").exists()
    r = client.post(
        "/jobs/upload", data={"csrf": TOKEN}, files={"file": ("x.sh", b"#!", "text/plain")}
    )
    assert "msg err" in r.text


def test_post_routes_require_csrf(client, jobs_dir, chained):
    before = chained.read_text()
    q = "job=people.yaml"
    cases = [
        "/jobs/new",
        f"/jobs/duplicate?{q}",
        f"/jobs/delete?{q}",
        f"/jobs/node?{q}&node=source:people",
        f"/jobs/add?{q}&kind=step",
        f"/jobs/remove?{q}&node=step:0",
        f"/jobs/preview?{q}&node=source:people",
        f"/jobs/explain?{q}&node=source:accounts",
        f"/jobs/validate?{q}",
        f"/jobs/dryrun?{q}",
        f"/jobs/run?{q}",
        f"/jobs/run/confirm?{q}&task=x",
        f"/jobs/mapping/save?{q}&dest=0",
        "/jobs/upload",
        "/wizard/start",
        "/wizard/save?job=.drafts/abc.yaml",
    ]
    for path in cases:
        assert client.post(path, data={"name": "x"}).status_code == 403, path
        assert client.post(path, data={"name": "x", "csrf": "nope"}).status_code == 403, path
    assert chained.read_text() == before
    assert sorted(p.name for p in jobs_dir.iterdir()) == ["data", "people.yaml"]


def test_run_refuses_read_only_profile(client, chained):
    r = client.post("/jobs/run?job=people.yaml", headers=H)
    assert "read-only" in r.text and "d365 profile set dev --allow-writes" in r.text
    assert "Yes, run it" not in r.text
    r = client.post("/jobs/run/confirm?job=people.yaml&task=nope", headers=H)
    assert "dry run first" in r.text
