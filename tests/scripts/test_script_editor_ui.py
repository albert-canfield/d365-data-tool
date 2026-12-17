"""The script editor in the designer: a step with `file:` edits that file in place (shared by
several jobs), Validate, Test on a run's rows or a CSV, Move to a file, and the Scripts page
(list, edit, save with conflicts, new, rename)."""

from __future__ import annotations

import html
import json
import re
import sqlite3
from html.parser import HTMLParser
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from d365tool.jobs import history, load_job
from d365tool.ui.app import create_app
from d365tool.ui.onboarding import SKIP_COOKIE

TOKEN = "test-token"
H = {"X-CSRF-Token": TOKEN, "HX-Request": "true"}
CODE = "def process(row, ctx):\n    return {'name': row['name'].upper(), 'age': row['age']}\n"


def job_yaml(name: str, ref: str, step: str = "upper", mode: str = "rows") -> str:
    return f"""job: {name}
sources:
  people: {{type: csv, path: people.csv}}
steps:
  - name: {step}
    script:
      mode: {mode}
      inputs: [people]
      columns: [name, age]
      file: {ref}
destinations:
  - {{type: csv, from: {step}, path: out/{name}.csv}}
"""


INLINE = """job: contoso-inline
sources:
  people: {type: csv, path: people.csv}
steps:
  - name: tidy
    script:
      inputs: [people]
      code: |
        def process(row, ctx):
            return row
destinations:
  - {type: csv, from: tidy, path: out/inline.csv}
"""


class FormScraper(HTMLParser):
    """Name -> value of the controls inside one form, as a browser would post them."""

    def __init__(self, form_id: str):
        super().__init__(convert_charrefs=True)
        self.form_id = form_id
        self.inside = False
        self.values: dict[str, str] = {}
        self._ta: str | None = None
        self._sel: str | None = None
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form" and a.get("id") == self.form_id:
            self.inside = True
        if tag == "template":
            self.skip += 1
        if not self.inside or self.skip:
            return
        name = a.get("name")
        if tag == "input" and name and a.get("type") not in ("file", "submit"):
            if a.get("type") in ("checkbox", "radio"):
                if "checked" in a:
                    self.values[name] = a.get("value", "on")
            else:
                self.values[name] = a.get("value", "")
        elif tag == "textarea" and name:
            self._ta = name
            self.values[name] = ""
        elif tag == "select" and name:
            self._sel = name
        elif tag == "option" and self._sel and ("selected" in a or self._sel not in self.values):
            self.values[self._sel] = a.get("value", "")

    def handle_endtag(self, tag):
        if tag == "template":
            self.skip -= 1
        if tag == "form" and self.inside:
            self.inside = False
        if tag == "textarea":
            self._ta = None
        if tag == "select":
            self._sel = None

    def handle_data(self, data):
        if self._ta:
            self.values[self._ta] += data


def node_form(text: str) -> dict[str, str]:
    s = FormScraper("node-form")
    s.feed(text)
    vals = s.values
    for k, v in list(vals.items()):
        if k.endswith(".code") and v.startswith("\n"):
            vals[k] = v[1:]  # a textarea drops its first newline
    return vals


def run_db(logs: Path, job: str, run: int, people: list[tuple]) -> Path:
    d = logs / job / str(run)
    d.mkdir(parents=True)
    con = sqlite3.connect(d / "job.sqlite")
    con.execute('CREATE TABLE "people" ("name", "age")')
    con.executemany('INSERT INTO "people" VALUES (?, ?)', people)
    con.commit()
    con.close()
    return d / "job.sqlite"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    jobs = tmp_path / "jobs"
    (jobs / "scripts").mkdir(parents=True)
    (jobs / "sub").mkdir()
    (jobs / "people.csv").write_text("name,age\nann,30\nbob,41\n", encoding="utf-8")
    (jobs / "sub" / "people.csv").write_text("name,age\ncid,5\n", encoding="utf-8")
    (jobs / "scripts" / "build_rows.py").write_text(CODE, encoding="utf-8")
    (jobs / "a.yaml").write_text(job_yaml("contoso-a", "scripts/build_rows.py"), encoding="utf-8")
    (jobs / "sub" / "b.yaml").write_text(
        job_yaml("contoso-b", "../scripts/build_rows.py", "shape"), encoding="utf-8"
    )
    (jobs / "inline.yaml").write_text(INLINE, encoding="utf-8")
    logs = tmp_path / "logs"
    app = create_app(token=TOKEN, jobs_dir=jobs, logs_dir=logs)
    c = TestClient(app, cookies={SKIP_COOKIE: "1"})
    c.jobs = jobs  # type: ignore[attr-defined]
    c.logs = logs  # type: ignore[attr-defined]
    return c


def panel(c, job="a.yaml", node="step:0"):
    r = c.get(f"/jobs/node/form?job={job}&node={node}", headers=H)
    assert r.status_code == 200, r.text
    return r.text


def save(c, values, job="a.yaml", node="step:0"):
    return c.post(f"/jobs/node?job={job}&node={node}", data=values, headers=H)


# the step editor


def test_file_backed_step_shows_the_file_and_its_jobs(env):
    text = panel(env)
    assert "scripts/build_rows.py" in text and "used by 2 jobs" in text
    assert "contoso-a › upper" in text and "contoso-b › shape" in text
    assert 'href="/jobs/edit?job=sub%2Fb.yaml&amp;node=step%3A0"' in text
    vals = node_form(text)
    assert vals["f.script.code"] == CODE and vals["f.script.file"] == "scripts/build_rows.py"
    assert vals["sf.file"] == "scripts/build_rows.py" and len(vals["sf.base"]) == 64
    assert "/scripts/edit?job=a.yaml&amp;file=scripts%2Fbuild_rows.py" in text
    assert "so the 2 jobs that use it all get the change" in text
    assert "Validate" in text and "Test on sample rows" in text
    assert "Move to a file" not in text


def test_save_writes_back_to_the_shared_file_and_keeps_file(env):
    vals = node_form(panel(env))
    new = CODE.replace(".upper()", ".title()")
    vals["f.script.code"] = new
    r = save(env, vals)
    assert (
        r.status_code == 200
        and "Saved. scripts/build_rows.py saved (v2); used by 2 jobs." in r.text
    )
    assert (env.jobs / "scripts" / "build_rows.py").read_text() == new
    for job in ("a.yaml", "sub/b.yaml"):
        spec = load_job(env.jobs / job).steps[0].script
        assert spec.code is None and spec.file.endswith("scripts/build_rows.py")
    assert "code:" not in (env.jobs / "a.yaml").read_text()
    versions = history.FileHistory(env.jobs / "scripts" / "build_rows.py").versions()
    assert [v.source for v in versions] == ["original", "designer"]
    # the other job's editor shows the new code
    assert node_form(panel(env, "sub/b.yaml"))["f.script.code"] == new


def test_save_refuses_when_the_file_changed_on_disk(env):
    vals = node_form(panel(env))
    script = env.jobs / "scripts" / "build_rows.py"
    script.write_text(CODE + "# from another job\n", encoding="utf-8")
    vals["f.script.code"] = CODE + "# mine\n"
    r = save(env, vals)
    assert "changed on disk since you opened it" in r.text
    assert script.read_text().endswith("# from another job\n")
    again = node_form(r.text)
    assert again["f.script.code"].rstrip() == CODE + "# mine"  # the edit is kept
    r = save(env, again)
    assert "Saved. scripts/build_rows.py saved" in r.text
    assert script.read_text().endswith("# mine\n")
    texts = [history.FileHistory(script).text(v) for v in history.FileHistory(script).versions()]
    assert any(t.endswith("# from another job\n") for t in texts)


def test_save_with_errors_asks_first(env):
    vals = node_form(panel(env))
    vals["f.script.code"] = "def process(row):\n    return row\n"
    r = save(env, vals)
    assert "Not saved: scripts/build_rows.py has 1 error(s). It is shared by 2 jobs." in r.text
    assert "process should take 2 arguments" in r.text and 'name="sf.force"' in r.text
    assert (env.jobs / "scripts" / "build_rows.py").read_text() == CODE
    again = node_form(r.text)
    again["sf.force"] = "1"
    r = save(env, again)
    assert "Saved." in r.text
    assert (
        env.jobs / "scripts" / "build_rows.py"
    ).read_text() == "def process(row):\n    return row\n"


def test_save_shows_warnings_after_saving(env):
    vals = node_form(panel(env))
    vals["f.script.code"] = "def process(row, ctx):\n    return {'name': 1, 'nope': 2}\n"
    r = save(env, vals)
    assert "Saved." in r.text and "nope is not in the step&#39;s columns" in r.text
    assert "data-diags=" in r.text


def test_inline_scripts_keep_working(env):
    text = panel(env, "inline.yaml")
    assert "Move to a file" in text and 'name="sf.file"' not in text
    vals = node_form(text)
    vals["f.script.code"] = "def process(row, ctx):\n    return None\n"
    r = save(env, vals, "inline.yaml")
    assert "Saved." in r.text
    spec = load_job(env.jobs / "inline.yaml").steps[0].script
    assert spec.code.rstrip() == "def process(row, ctx):\n    return None" and spec.file is None


def test_clearing_file_makes_the_code_inline(env):
    vals = node_form(panel(env))
    vals["f.script.file"] = ""
    r = save(env, vals)
    assert "Saved." in r.text
    spec = load_job(env.jobs / "a.yaml").steps[0].script
    assert spec.file is None and spec.code.rstrip() == CODE.rstrip()
    assert load_job(env.jobs / "sub" / "b.yaml").steps[0].script.file


def test_move_inline_code_to_a_file(env):
    r = env.get("/jobs/script/confirm-move?job=inline.yaml&node=step:0", headers=H)
    assert r.status_code == 200 and 'value="scripts/tidy.py"' in r.text
    vals = node_form(panel(env, "inline.yaml"))
    vals["f.script.code"] = "def process(row, ctx):\n    return row  # moved\n"
    vals["to"] = "tidy"
    r = env.post("/jobs/script/move?job=inline.yaml&node=step:0", data=vals, headers=H)
    assert "Moved the code to scripts/tidy.py" in r.text, r.text
    assert (env.jobs / "scripts" / "tidy.py").read_text().endswith("# moved\n")
    spec = load_job(env.jobs / "inline.yaml").steps[0].script
    assert spec.file == "scripts/tidy.py" and spec.code is None
    r = env.post(
        "/jobs/script/move?job=a.yaml&node=step:0", data={"csrf": TOKEN, "to": "x"}, headers=H
    )
    assert "Only a step with inline code moves." in r.text


def test_validate_in_the_step_editor(env):
    vals = node_form(panel(env))
    vals["f.script.code"] = "def process(row, ctx):\n    return row +\n"
    r = env.post("/jobs/script/compile?job=a.yaml&node=step:0", data=vals, headers=H)
    assert "Python: does not compile." in r.text and 'data-goto-line="2"' in r.text
    vals["f.script.code"] = "def finish(ctx, x):\n    pass\n"
    r = env.post("/jobs/script/compile?job=a.yaml&node=step:0", data=vals, headers=H)
    assert "Python: 2 problems to fix." in r.text
    assert "process(row, ctx)" in r.text and "finish should take 1 argument" in r.text


def test_test_on_the_latest_run(env):
    run_db(env.logs, "contoso-a", 4, [(f"p{i}", i) for i in range(500)])
    vals = node_form(panel(env))
    vals["f.script.code"] = (
        "def process(row, ctx):\n"
        "    ctx.log('row', row['name'])\n"
        "    ctx.write_file('out/trace.txt', row['name'])\n"
        "    return {'name': row['name'].upper(), 'age': row['age']}\n"
    )
    vals["t.sample"] = "3"
    r = env.post("/jobs/script/test?job=a.yaml&node=step:0", data=vals, headers=H)
    assert r.status_code == 200
    assert "3 rows in, 3 rows out" in r.text
    assert "the first 3 of 500 rows of &#39;people&#39; from run 4" in r.text
    assert "<td>P0</td>" in r.text and "row p2" in r.text
    assert "out/trace.txt" in r.text and "temporary folder" in r.text
    assert not (env.jobs / "out").exists()
    # nothing was saved
    assert (env.jobs / "scripts" / "build_rows.py").read_text() == CODE


def test_test_without_a_run_says_so(env):
    vals = node_form(panel(env))
    r = env.post("/jobs/script/test?job=a.yaml&node=step:0", data=vals, headers=H)
    assert "No run of contoso-a yet: do a dry run first" in r.text


def test_test_on_pasted_and_uploaded_csv(env):
    vals = node_form(panel(env))
    vals["t.source"] = "csv"
    vals["t.csv"] = "name,age\nzed,9\n"
    r = env.post("/jobs/script/test?job=a.yaml&node=step:0", data=vals, headers=H)
    assert "1 row in, 1 row out" in r.text and "<td>ZED</td>" in r.text
    r = env.post(
        "/jobs/script/test?job=a.yaml&node=step:0",
        data={k: v for k, v in vals.items() if k != "t.csv"},
        files={"t.file": ("rows.csv", b"name,age\nyan,1\nxi,2\n", "text/csv")},
        headers=H,
    )
    assert "2 rows in, 2 rows out" in r.text and "rows.csv" in r.text and "<td>XI</td>" in r.text


def test_test_error_maps_to_the_line(env):
    vals = node_form(panel(env))
    vals["t.source"] = "csv"
    vals["t.csv"] = "name,age\nann,1\nbob,2\n"
    vals["f.script.code"] = (
        "def process(row, ctx):\n"
        "    if row['name'] == 'bob':\n"
        "        raise KeyError('nope')\n"
        "    return row\n"
    )
    r = env.post("/jobs/script/test?job=a.yaml&node=step:0", data=vals, headers=H)
    assert "The script failed</strong>" in r.text or "The script failed on row 2" in r.text
    assert 'data-goto-line="3"' in r.text and "KeyError" in r.text
    diags = json.loads(html.unescape(re.search(r"data-diags='([^']*)'", r.text).group(1)))
    assert diags[0]["line"] == 3
    assert "scripts/build_rows.py" in r.text and str(env.jobs) not in r.text


# the Scripts page


def test_scripts_page_lists_files_and_their_jobs(env):
    (env.jobs / "scripts" / "unused.cs").write_text("// c#\n")
    r = env.get("/scripts?job=a.yaml")
    assert r.status_code == 200
    assert "scripts/build_rows.py" in r.text and "used by 2 jobs" in r.text
    assert "scripts/unused.cs" in r.text and "not used" in r.text
    assert "C#" in r.text and "/scripts/edit?job=a.yaml&amp;file=scripts/build_rows.py" in r.text
    assert "contoso-b › shape" in r.text and "Rename&hellip;" in r.text
    assert env.get("/scripts").status_code == 200
    # links to it
    assert 'href="/scripts?job=a.yaml"' in env.get("/jobs/edit?job=a.yaml").text
    assert 'href="/scripts"' in env.get("/jobs").text


def test_scripts_page_empty_and_bad_scopes(env, tmp_path):
    other = create_app(token=TOKEN, jobs_dir=tmp_path / "empty", logs_dir=tmp_path / "l")
    (tmp_path / "empty").mkdir()
    r = TestClient(other, cookies={SKIP_COOKIE: "1"}).get("/scripts")
    assert r.status_code == 200 and "No script files yet" in r.text
    assert env.get("/scripts?project=nope").status_code == 400
    assert env.get("/scripts?job=../x.yaml").status_code == 400
    assert env.get("/scripts/edit?file=../a.yaml").status_code == 400
    assert env.get("/scripts/edit?file=scripts/missing.py").status_code == 404


def test_editor_page(env):
    r = env.get("/scripts/edit?job=a.yaml&file=scripts/build_rows.py")
    assert r.status_code == 200
    t = r.text
    assert "codemirror.min.js" in t and "scripteditor.js" in t and 'data-language="python"' in t
    assert html.escape(CODE, quote=False) in t or "row[&#39;name&#39;].upper()" in t
    assert "used by 2 jobs" in t and "contoso-b › shape" in t
    assert 'value="a.yaml#0"' in t and 'value="sub/b.yaml#0"' in t
    assert "data-script-save" in t


def test_scripts_page_save_conflict_and_errors(env):
    path = env.jobs / "scripts" / "build_rows.py"
    q = "job=a.yaml&file=scripts/build_rows.py"
    base = re.search(
        r'id="sf-base" name="base" value="([0-9a-f]+)"', env.get(f"/scripts/edit?{q}").text
    ).group(1)
    data = {"csrf": TOKEN, "base": base, "code": CODE + "# v2\n", "language": "python"}
    r = env.post(f"/scripts/save?{q}", data=data, headers=H)
    assert "Saved scripts/build_rows.py (v2); 2 jobs use it." in r.text
    new_base = re.search(r'id="sf-base" name="base" value="([0-9a-f]+)"', r.text).group(1)
    assert path.read_text().endswith("# v2\n") and new_base != base
    # the old base is stale now: conflict
    r = env.post(f"/scripts/save?{q}", data={**data, "code": CODE + "# v3\n"}, headers=H)
    assert "changed on disk since you opened it" in r.text and "Save anyway" in r.text
    assert path.read_text().endswith("# v2\n")
    r = env.post(
        f"/scripts/save?{q}", data={**data, "code": CODE + "# v3\n", "force": "1"}, headers=H
    )
    assert "Saved scripts/build_rows.py (v3)" in r.text
    # errors ask first
    bad = {**data, "base": new_base, "code": "def process(:\n"}
    r = env.post(f"/scripts/save?{q}", data=bad, headers=H)
    assert "Not saved: the script has 1 error(s) and is used by 2 jobs" in r.text
    assert path.read_text().endswith("# v3\n")
    cur = re.search(r'value="([0-9a-f]{64})"', env.get(f"/scripts/edit?{q}").text).group(1)
    r = env.post(f"/scripts/save?{q}", data={**bad, "base": cur, "force_check": "1"}, headers=H)
    assert "Saved scripts/build_rows.py" in r.text and path.read_text() == "def process(:\n"
    assert len(history.FileHistory(path).versions()) == 4
    for job in ("a.yaml", "sub/b.yaml"):
        assert load_job(env.jobs / job).steps[0].script.file


def test_scripts_page_check_uses_the_jobs_mode(env):
    q = "job=a.yaml&file=scripts/build_rows.py"
    data = {"csrf": TOKEN, "code": "def process(rows, ctx):\n    return rows\n"}
    r = env.post(f"/scripts/check?{q}", data=data, headers=H)
    assert "looks like table mode" in r.text
    r = env.post(f"/scripts/check?{q}", data={**data, "code": "x = (\n"}, headers=H)
    assert "Python: does not compile." in r.text


def test_scripts_page_test_with_a_job_or_csv(env):
    run_db(env.logs, "contoso-b", 9, [("dee", 1), ("eve", 2)])
    q = "job=a.yaml&file=scripts/build_rows.py"
    data = {"csrf": TOKEN, "code": CODE, "use": "sub/b.yaml#0", "t.sample": "200"}
    r = env.post(f"/scripts/test?{q}", data=data, headers=H)
    assert "2 rows in, 2 rows out" in r.text and "<td>DEE</td>" in r.text and "run 9" in r.text
    data = {"csrf": TOKEN, "code": CODE, "use": "", "t.csv": "name,age\nfay,3\n"}
    r = env.post(f"/scripts/test?{q}", data=data, headers=H)
    assert "1 row in, 1 row out" in r.text and "<td>FAY</td>" in r.text


def test_scripts_page_new_and_rename(env):
    r = env.post(
        "/scripts/new?job=a.yaml",
        data={"csrf": TOKEN, "name": "fresh", "language": "python"},
        headers=H,
    )
    assert r.status_code == 204 and "file=scripts%2Ffresh.py" in r.headers["HX-Redirect"]
    assert "def process(row, ctx)" in (env.jobs / "scripts" / "fresh.py").read_text()
    r = env.post("/scripts/new?job=a.yaml", data={"csrf": TOKEN, "name": "fresh"}, headers=H)
    assert "already exists" in r.text
    q = "job=a.yaml&file=scripts/build_rows.py"
    r = env.get(f"/scripts/rename/confirm?{q}", headers=H)
    assert "Update the 2 files that use it (2 references)" in r.text
    r = env.post(
        f"/scripts/rename?{q}", data={"csrf": TOKEN, "to": "rows.py", "update": "1"}, headers=H
    )
    assert r.status_code == 204, r.text
    assert "file=scripts%2Frows.py" in r.headers["HX-Redirect"]
    assert not (env.jobs / "scripts" / "build_rows.py").exists()
    assert load_job(env.jobs / "a.yaml").steps[0].script.file == "scripts/rows.py"
    assert load_job(env.jobs / "sub" / "b.yaml").steps[0].script.file == "../scripts/rows.py"
    r = env.post(
        "/scripts/rename?job=a.yaml&file=scripts/rows.py",
        data={"csrf": TOKEN, "to": "fresh.py", "update": "1"},
        headers=H,
    )
    assert "already exists" in r.text


def test_scripts_routes_need_csrf(env):
    q = "job=a.yaml&file=scripts/build_rows.py"
    r = env.post(f"/scripts/save?{q}", data={"code": "x"})
    assert r.status_code == 403
    assert (env.jobs / "scripts" / "build_rows.py").read_text() == CODE
