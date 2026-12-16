"""Designer: script editor tools, Compile, Convert to Python / back, Compare, C# flow tasks."""

from __future__ import annotations

import json
import re

import pytest
from scriptfixtures import needs_dotnet
from starlette.testclient import TestClient

from d365tool.jobs import load_job
from d365tool.ui.app import create_app

TOKEN = "test-token"
H = {"X-CSRF-Token": TOKEN, "HX-Request": "true"}

JOB = """job: people
sources:
  people:
    type: csv
    path: people.csv
steps:
  - name: upper
    script:
      language: csharp
      inputs: [people]
      column_types: {age: int}
      code: |
        public override void Input0_ProcessInputRow(Input0Buffer Row)
        {
            Row.name = Row.name.Trim().ToUpper();
            Row.age = Row.age + 1;
        }
destinations:
  - type: csv
    from: upper
    path: out.csv
"""


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "people.csv").write_text("name,age\n ann ,30\nbob,41\n", encoding="utf-8")
    (jobs / "people.yaml").write_text(JOB, encoding="utf-8")
    app = create_app(token=TOKEN, jobs_dir=jobs, logs_dir=tmp_path / "logs")
    c = TestClient(app)
    c.jobs = jobs  # type: ignore[attr-defined]
    return c


def form(code: str, language: str = "csharp") -> dict[str, str]:
    return {"csrf": TOKEN, "f.script.code": code, "f.script.language": language}


def test_panel_has_the_script_editor_tools(client):
    r = client.get("/jobs/node/form?job=people.yaml&node=step:0", headers=H)
    assert r.status_code == 200
    assert "data-script-editor" in r.text and "data-script-templates" in r.text
    assert "/jobs/script/compile" in r.text and "Convert to Python" in r.text
    assert "C# script" in r.text and "Back to C#</button>" not in r.text
    templates = json.loads(re.search(r"data-script-templates>(.*?)</script>", r.text).group(1))
    assert set(templates) == {"python", "csharp", "vb"}
    js = client.get("/static/scripteditor.js")
    assert js.status_code == 200 and "text/x-csharp" in js.text
    assert client.get("/static/vendor/codemirror/clike.min.js").status_code == 200
    from d365tool.ui import app as ui_app

    for page in ("designer.html", "flow_designer.html"):
        assert "scripteditor.js" in (ui_app.HERE / "templates" / page).read_text()


def test_python_compile_reports_syntax_errors(client):
    r = client.post(
        "/jobs/script/compile?job=people.yaml&node=step:0",
        data=form("def process(row, ctx):\n    return row +\n", "python"),
        headers=H,
    )
    assert "does not compile" in r.text and 'data-goto-line="2"' in r.text


def test_add_csharp_script_node(client):
    r = client.post("/jobs/add?job=people.yaml&kind=script&language=csharp", headers=H)
    assert r.status_code in (200, 204)
    job = load_job(client.jobs / "people.yaml")
    added = job.steps[-1]
    assert added.script.language == "csharp" and "Input0_ProcessInputRow" in added.script.code


@needs_dotnet
def test_csharp_compile_diagnostics(client):
    bad = "public override void Input0_ProcessInputRow(Input0Buffer Row)\n{\n    Row.nope = 1;\n}\n"
    r = client.post("/jobs/script/compile?job=people.yaml&node=step:0", data=form(bad), headers=H)
    assert "does not compile" in r.text and "CS1061" in r.text
    diags = json.loads(re.search(r"data-diags='([^']*)'", r.text).group(1).replace("&#34;", '"'))
    assert diags[0]["line"] == 3
    good = JOB.split("code: |\n")[1].split("destinations:")[0]
    good = "\n".join(ln[8:] for ln in good.splitlines())
    r = client.post("/jobs/script/compile?job=people.yaml&node=step:0", data=form(good), headers=H)
    assert "compiles" in r.text


@needs_dotnet
def test_convert_compare_and_back(client):
    r = client.post(
        "/jobs/script/convert?job=people.yaml&node=step:0", data={"csrf": TOKEN}, headers=H
    )
    assert "Converted to Python: 100%" in r.text and "Back to C#" in r.text
    job = load_job(client.jobs / "people.yaml")
    spec = job.steps[0].script
    assert spec.language == "python" and spec.original.language == "csharp"
    assert 'row["name"] = row["name"].strip().upper()' in spec.code
    r = client.post(
        "/jobs/script/compare?job=people.yaml&node=step:0", data={"csrf": TOKEN}, headers=H
    )
    assert "Identical" in r.text, r.text
    r = client.post(
        "/jobs/script/revert?job=people.yaml&node=step:0", data={"csrf": TOKEN}, headers=H
    )
    assert "Back to the original code" in r.text
    spec = load_job(client.jobs / "people.yaml").steps[0].script
    assert spec.language == "csharp" and spec.original is None and "Row.name" in spec.code


@needs_dotnet
def test_flow_csharp_task_compile(client):
    (client.jobs / "f.flow.yaml").write_text(
        "flow: f\nvars: {n: 1}\ntasks:\n  - name: s\n    type: script\n    language: csharp\n"
        '    code: |\n      public void Main() { Dts.Variables["n"].Value = 2; }\n',
        encoding="utf-8",
    )
    r = client.get("/flows/edit?flow=f.flow.yaml&node=s")
    assert r.status_code == 200
    r = client.post(
        "/flows/script/compile?flow=f.flow.yaml&node=s",
        data={"csrf": TOKEN, "f.language": "csharp", "f.code": "public void Main() { int x = ; }"},
        headers=H,
    )
    assert "does not compile" in r.text
