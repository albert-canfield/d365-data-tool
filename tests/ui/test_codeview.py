from __future__ import annotations

import io
import json
import zipfile

import pytest
from conftest import BASE, TOKEN
from designer_fixtures import CHAINED, LOAD_CSV, PEOPLE_CSV, SIMPLE, write
from engine.fixtures import ENTITY_LIST, mock_contact_metadata

from d365tool.jobs.history import FileHistory
from d365tool.ui.codeview import text_hash

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}

FLOW = """\
# nightly (keep this comment)
flow: contoso-nightly
tasks:
  - name: load
    type: job
    job: people.yaml
  - name: count
    type: sql
    connection: warehouse
    query: SELECT COUNT(*) FROM staging.people
  - name: tidy
    type: script
    code: |
      def main(vars, ctx):
          return {}
"""

SCRIPTED = """\
job: contoso-scripted
sources:
  people: {type: csv, path: data/people.csv}
steps:
  - name: clean
    sql: SELECT first, last FROM people
  - name: upper
    transform:
      type: derived_column
      input: people
      columns: {shout: "UPPER(last)"}
  - name: py
    script:
      language: python
      mode: table
      inputs: [clean]
      code: |
        def process(rows, ctx):
            return rows
destinations:
  - {type: csv, from: py, path: out/x.csv}
"""


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


@pytest.fixture
def chained(jobs_dir):
    write(jobs_dir, "data/people.csv", PEOPLE_CSV)
    return write(jobs_dir, "people.yaml", CHAINED)


def check(client, text, ref="people.yaml", kind="job"):
    r = client.post(f"/jobs/code/check?{kind}={ref}", data={"text": text}, headers=H)
    assert r.status_code == 200
    return r.json()


def save(client, text, ref="people.yaml", kind="job", **extra):
    r = client.post(f"/jobs/code/save?{kind}={ref}", data={"text": text, **extra}, headers=H)
    assert r.status_code == 200
    return r.json()


def test_code_page_renders_the_file_and_the_switch(client, chained):
    r = client.get("/jobs/code?job=people.yaml")
    assert r.status_code == 200
    t = r.text
    assert 'id="cv-text"' in t and "# Contoso nightly people load" in t
    assert 'href="/jobs/edit?job=people.yaml"' in t and 'aria-current="page"' in t
    assert "yaml.min.js" in t and "lint.min.js" in t and "foldgutter.min.js" in t
    assert f'data-base="{text_hash(CHAINED)}"' in t
    assert 'hx-get="/jobs/history?job=people.yaml"' in t
    assert client.get("/flows/code?job=people.yaml", follow_redirects=False).status_code == 303
    assert client.get("/jobs/code?job=../x.yaml").status_code == 400
    assert client.get("/jobs/code?job=nope.yaml").status_code == 404


def test_a_broken_file_opens_in_the_code_view(client, jobs_dir):
    write(jobs_dir, "broken.yaml", "job: broken\nsources: [\n")
    write(jobs_dir, "broken.flow.yaml", "flow: broken\ntasks: [\n")
    r = client.get("/jobs/edit?job=broken.yaml", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/jobs/code?job=broken.yaml"
    assert "sources: [" in client.get(r.headers["location"]).text
    r = client.get("/flows/edit?flow=broken.flow.yaml", follow_redirects=False)
    assert r.headers["location"] == "/flows/code?flow=broken.flow.yaml"
    assert client.get("/jobs/edit?job=broken.yaml&node=job&panel=1", headers=HX).status_code == 400


def test_check_reports_syntax_model_and_validator_problems_with_lines(client, chained):
    ok = check(client, CHAINED)
    assert ok["errors"] == 0 and not ok["syntax"]

    bad = check(client, "job: x\nsources:\n  a: [unclosed\n")
    assert bad["syntax"] and bad["problems"][0]["line"] is not None
    assert bad["problems"][0]["message"].startswith("YAML:")

    dup = check(client, "job: x\njob: y\n")
    assert dup["syntax"]

    model = CHAINED.replace("action: create", "action: explode")
    m = check(client, model)
    p = m["problems"][0]
    assert not m["syntax"] and p["level"] == "error" and p["where"] == "destinations.0.action"
    assert p["line"] == model.splitlines().index("  action: explode")

    unknown = CHAINED.replace("from: joined", "from: nowhere")
    u = check(client, unknown)
    hit = [p for p in u["problems"] if "nowhere" in p["message"]]
    assert hit and hit[0]["line"] == unknown.splitlines().index("- name: load_contacts")

    wrong = check(client, "flow: x\ntasks: []\n")
    assert "flow file" in wrong["problems"][0]["message"]


def test_save_blocks_syntax_asks_for_problems_and_keeps_text(client, chained, jobs_dir):
    path = jobs_dir / "people.yaml"
    base = text_hash(CHAINED)
    r = save(client, "job: [oops\n", base=base)
    assert r["blocked"] and not r.get("ok") and path.read_text() == CHAINED

    broken = CHAINED.replace("from: joined", "from: nowhere")
    r = save(client, broken, base=base)
    assert r["confirm"] and "Save anyway" in r["message"] and path.read_text() == CHAINED

    edited = CHAINED.replace("# the dev profile", "# the dev profile (edited in code)")
    r = save(client, edited, base=base)
    assert r["ok"] and r["version"] == "v2"
    assert path.read_text() == edited
    vs = FileHistory(path).versions()
    assert [v.source for v in vs] == ["original", "code"]

    r = save(client, broken, base=r["hash"], force="1")
    assert r["ok"] and path.read_text() == broken

    r = save(client, edited, base=base)
    assert r["conflict"] and path.read_text() == broken
    assert save(client, edited, base=base, force="1")["ok"]
    assert save(client, edited, base=text_hash(edited))["unchanged"]

    text = client.get("/jobs/code/text?job=people.yaml").json()
    assert text["text"] == edited and text["hash"] == text_hash(edited)
    assert client.post("/jobs/code/save?job=people.yaml", data={"text": edited}).status_code == 403


def test_save_keeps_windows_line_endings(client, jobs_dir):
    p = jobs_dir / "crlf.yaml"
    p.write_bytes(b"job: crlf\r\nsources: {}\r\n")
    r = save(client, "job: crlf\ndescription: x\nsources: {}\n", ref="crlf.yaml", force="1")
    assert r["ok"] and p.read_bytes() == b"job: crlf\r\ndescription: x\r\nsources: {}\r\n"


def test_design_and_code_share_the_file(client, chained, jobs_dir):
    form = {"csrf": TOKEN, "f.path": "data/people.csv", "f.delimiter": ",", "f.encoding": "utf-8"}
    r = client.post(
        "/jobs/node?job=people.yaml&node=source:people",
        data={**form, "name": "people", "type": "csv", "f.description": "From design"},
        headers=HX,
    )  # noqa: E501
    assert r.status_code == 200
    page = client.get("/jobs/code?job=people.yaml").text
    assert "From design" in page and "# the dev profile" in page
    vs = FileHistory(jobs_dir / "people.yaml").versions()
    assert vs[-1].source == "designer"


def test_complete_offers_schema_keys_values_and_tables(client, chained):
    def complete(text):
        pos = text.index("§")
        body = {"text": text.replace("§", ""), "pos": str(pos)}
        r = client.post("/jobs/code/complete?job=people.yaml", data=body, headers=H)
        assert r.status_code == 200
        return r.json()

    r = complete("job: a\nsteps:\n  - name: s\n    transform:\n      type: §\n")
    labels = [i["label"] for i in r["items"]]
    assert "lookup" in labels and "derived_column" in labels and r["context"] == "value"

    r = complete("job: a\nsteps:\n  - name: s\n    transform:\n      type: lookup\n      re§\n")
    assert r["items"][0]["label"] == "reference" and r["items"][0]["text"] == "reference: "
    assert r["from"] == r["to"] - 2

    r = complete("job: a\ndestinations:\n  - entity: contact\n    action: up§\n")
    assert [i["label"] for i in r["items"]][:2] == ["update", "upsert"]

    r = complete("job: a\ndestinations:\n  - entity: contact\n    options:\n      by§\n")
    assert "bypass" in [i["label"] for i in r["items"]]

    r = complete(CHAINED.replace("from: joined", "from: §"))
    assert {"people", "accounts", "clean", "joined"} <= {i["label"] for i in r["items"]}

    r = complete("job: a\nprofile: §\n")
    assert [i["label"] for i in r["items"]] == ["dev"]

    r = complete("job: a\nsteps:\n  - name: s\n    sql: |\n      SELECT §\n")
    assert r["context"] == "none" and r["items"] == []


def test_complete_names_tables_and_columns_from_metadata(client, chained, offline):
    mock_contact_metadata(offline, BASE)
    offline.get(url__regex=r".*/EntityDefinitions\?.*").respond(
        json={"value": [{"LogicalName": "contact", "EntitySetName": "contacts",
                         "DisplayName": {"UserLocalizedLabel": {"Label": "Contact"}},
                         "PrimaryIdAttribute": "contactid", "PrimaryNameAttribute": "fullname"}]}
    )  # fmt: skip
    text = "job: a\nprofile: dev\ndestinations:\n  - entity: contact\n    columns:\n      last§\n"
    pos = text.index("§")
    r = client.post(
        "/jobs/code/complete?job=people.yaml",
        data={"text": text.replace("§", ""), "pos": str(pos)},
        headers=H,
    ).json()
    labels = [i["label"] for i in r["items"]]
    assert labels and labels[0] == "lastname", r
    text = "job: a\nprofile: dev\ndestinations:\n  - entity: con§\n"
    r = client.post(
        "/jobs/code/complete?job=people.yaml",
        data={"text": text.replace("§", ""), "pos": str(text.index("§"))},
        headers=H,
    ).json()
    assert [i["label"] for i in r["items"]] == ["contact"]


def test_compiled_shows_step_sql_and_script_code(client, jobs_dir):
    write(jobs_dir, "data/people.csv", PEOPLE_CSV)
    write(jobs_dir, "scripted.yaml", SCRIPTED)
    r = client.post("/jobs/code/compiled?job=scripted.yaml", data={"text": SCRIPTED}, headers=H)
    assert r.status_code == 200
    t = r.text
    assert "SELECT first, last FROM people" in t and 'data-mode="text/x-sql"' in t
    assert (
        "upper(" in t
        and "shout" in t
        and 'data-mode="python"' in t
        and "def process(rows, ctx)" in t
    )
    r = client.post("/jobs/code/compiled?job=scripted.yaml", data={"text": "job: [x"}, headers=H)
    assert "Fix the job first" in r.text


def test_flow_code_view_checks_and_compiles(client, chained, jobs_dir):
    write(jobs_dir, "nightly.flow.yaml", FLOW)
    r = client.get("/flows/yaml?flow=nightly.flow.yaml", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/flows/code?flow=nightly.flow.yaml"
    page = client.get("/flows/code?flow=nightly.flow.yaml").text
    assert "keep this comment" in page and 'href="/flows/edit?flow=nightly.flow.yaml"' in page
    bad = FLOW.replace("job: people.yaml", "job: missing.yaml")
    c = check(client, bad, ref="nightly.flow.yaml", kind="flow")
    hit = [p for p in c["problems"] if "missing.yaml" in p["message"]]
    assert hit and hit[0]["line"] == bad.splitlines().index("  - name: load")
    r = client.post(
        "/jobs/code/compiled?flow=nightly.flow.yaml", data={"text": FLOW}, headers=H
    ).text
    assert "SELECT COUNT(*) FROM staging.people" in r and "def main(vars, ctx)" in r
    assert "/jobs/code?job=people.yaml" in r
    edit = client.get("/flows/edit?flow=nightly.flow.yaml").text
    assert (
        "data-code-tab" in edit and 'data-dialog-load="/jobs/history?flow=nightly.flow.yaml' in edit
    )


def test_history_diff_tag_restore_and_download(client, chained, jobs_dir):
    path = jobs_dir / "people.yaml"
    v2 = CHAINED.replace("Load people from the HR export", "Second")
    assert save(client, v2, base=text_hash(CHAINED))["ok"]

    h = client.get("/jobs/history?job=people.yaml")
    assert h.status_code == 200
    assert "v2" in h.text and "v1" in h.text and "current" in h.text and "Code view" in h.text

    d = client.get("/jobs/history/diff?job=people.yaml&a=1&b=current")
    assert d.status_code == 200
    assert "d-old" in d.text and "Load people from the HR export" in d.text and "Second" in d.text
    assert "Restore v1" in d.text
    assert "No differences" in client.get("/jobs/history/diff?job=people.yaml&a=2").text
    assert "no version" in client.get("/jobs/history/diff?job=people.yaml&a=9").text

    t = client.post(
        "/jobs/history/tag?job=people.yaml&v=1", data={"tag": "baseline", "note": "HR"}, headers=HX
    )  # noqa: E501
    assert t.status_code == 200 and "baseline" in t.text and "HR" in t.text
    t = client.post("/jobs/history/tag?job=people.yaml&v=2", data={"tag": "v7"}, headers=HX)
    assert "version number" in t.text

    f = client.get("/jobs/history/version?job=people.yaml&v=baseline")
    assert f.text == CHAINED and "people.v1.yaml" in f.headers["content-disposition"]

    c = client.get("/jobs/history/confirm-restore?job=people.yaml&v=1", headers=HX)
    assert "Restore people.yaml to v1" in c.text
    r = client.post("/jobs/history/restore?job=people.yaml&v=1", headers=HX)
    assert r.status_code == 204 and r.headers["HX-Refresh"] == "true"
    assert path.read_text() == CHAINED
    assert FileHistory(path).versions()[-1].source == "restore"

    k = client.post("/jobs/history/keep?job=people.yaml", data={"keep": "2"}, headers=HX)
    assert "Keeping the last 2" in k.text
    assert len([v for v in FileHistory(path).versions() if not v.tag]) == 2
    k = client.post("/jobs/history/keep?job=people.yaml", data={"keep": "0"}, headers=HX)
    assert "Keep at least 1" in k.text


def test_mapping_editor_saves_are_labelled(client, jobs_dir, offline):
    offline.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    mock_contact_metadata(offline, BASE)
    write(jobs_dir, "data/load.csv", LOAD_CSV)
    path = write(jobs_dir, "load.yaml", SIMPLE)
    form = {
        "csrf": TOKEN,
        "do": "save",
        "attr": "lastname",
        "m.lastname.mode": "column",
        "m.lastname.column": "LastName",
    }
    r = client.post("/jobs/mapping/save?job=load.yaml&dest=0", data=form)
    assert r.status_code == 200 and "Saved 1 mapped field" in r.text
    assert [v.source for v in FileHistory(path).versions()] == ["original", "mapping"]


def test_bundle_export_and_import_from_the_jobs_page(client, chained, jobs_dir):
    page = client.get("/jobs").text
    assert 'action="/jobs/bundle/export' in page and 'hx-post="/jobs/bundle/import"' in page
    r = client.post(
        "/jobs/bundle/export", data={"csrf": TOKEN, "version": "1.0.0", "name": "contoso"}
    )
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert 'filename="contoso-1.0.0.zip"' in r.headers["content-disposition"]
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    manifest = json.loads(zf.read("d365-bundle.json"))
    assert [f["path"] for f in manifest["files"]] == ["people.yaml"]

    bad = client.post("/jobs/bundle/export", data={"csrf": TOKEN, "version": "one"})
    assert "MAJOR.MINOR.PATCH" in bad.text

    (jobs_dir / "people.yaml").write_text("job: contoso-people\nsources: {}\n", encoding="utf-8")
    files = {"file": ("contoso-1.0.0.zip", r.content, "application/zip")}
    pre = client.post("/jobs/bundle/import", data={"csrf": TOKEN, "dry": "1"}, files=files)
    assert "Preview of" in pre.text and "1 replaced" in pre.text
    assert "description" not in (jobs_dir / "people.yaml").read_text()
    done = client.post("/jobs/bundle/import", data={"csrf": TOKEN}, files=files)
    assert "Imported" in done.text and (jobs_dir / "people.yaml").read_text() == CHAINED
    assert FileHistory(jobs_dir / "people.yaml").versions()[-1].source == "bundle"
    junk = {"file": ("x.zip", b"nope", "application/zip")}
    assert (
        "Not a bundle" in client.post("/jobs/bundle/import", data={"csrf": TOKEN}, files=junk).text
    )


def test_bundle_data_files_from_the_jobs_page(client, chained, jobs_dir):
    (jobs_dir / "README.md").write_text("# Contoso\n", encoding="utf-8")
    (jobs_dir / "in").mkdir()
    (jobs_dir / "in" / "prices [eu].csv").write_text("sku,price\nA1,9.99\n", encoding="utf-8")
    page = client.get("/jobs").text
    assert 'hx-get="/jobs/bundle/files"' in page and "Also include data files" in page
    assert 'name="overwrite_data"' in page
    listed = client.get("/jobs/bundle/files").text
    assert 'value="README.md"' in listed and 'value="in/prices [eu].csv"' in listed
    assert "doc" in listed and "18 bytes" in listed
    r = client.post(
        "/jobs/bundle/export",
        data={"csrf": TOKEN, "version": "1.0.0", "data": ["README.md", "in/prices [eu].csv"]},
    )
    assert r.status_code == 200, r.text
    manifest = json.loads(zipfile.ZipFile(io.BytesIO(r.content)).read("d365-bundle.json"))
    roles = {f["path"]: f["role"] for f in manifest["files"]}
    assert roles == {"people.yaml": "job", "README.md": "doc", "in/prices [eu].csv": "data"}

    (jobs_dir / "in" / "prices [eu].csv").write_text("sku,price\nA1,1.00\n", encoding="utf-8")
    files = {"file": ("b.zip", r.content, "application/zip")}
    pre = client.post("/jobs/bundle/import", data={"csrf": TOKEN, "dry": "1"}, files=files)
    assert "Data files and docs" in pre.text and "1 kept" in pre.text
    kept = client.post("/jobs/bundle/import", data={"csrf": TOKEN}, files=files)
    assert "kept" in kept.text
    assert "1.00" in (jobs_dir / "in" / "prices [eu].csv").read_text(encoding="utf-8")
    done = client.post(
        "/jobs/bundle/import", data={"csrf": TOKEN, "overwrite_data": "1"}, files=files
    )
    assert "1 replaced" in done.text
    assert "9.99" in (jobs_dir / "in" / "prices [eu].csv").read_text(encoding="utf-8")
