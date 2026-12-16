"""VB.NET script steps: Convert to Python in the designer and the CLI, and Compare running
the VB.NET (with the .NET host) against the converted Python."""

from __future__ import annotations

import sqlite3

import pytest
from scriptfixtures import needs_dotnet, table
from starlette.testclient import TestClient
from typer.testing import CliRunner

from d365tool.cli import app as cli_app
from d365tool.jobs import load_job
from d365tool.jobs.transforms import ScriptStep
from d365tool.scripts.ops import compare_step
from d365tool.ui.app import create_app

TOKEN = "test-token"
H = {"X-CSRF-Token": TOKEN, "HX-Request": "true"}

VB = """\
Imports System.IO

Public Class ScriptMain
    Inherits UserComponent

    Private writer As StreamWriter

    Public Overrides Sub PreExecute()
        MyBase.PreExecute()
        writer = New StreamWriter("C:\\Out\\names.csv", False)
    End Sub

    Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)
        Row.Name = UCase(Trim(Row.Name))
        If Row.Qty > 1 Then
            Row.Name = Row.Name & "+"
        End If
        writer.WriteLine(Row.Name & "," & Row.Qty)
    End Sub

    Public Overrides Sub PostExecute()
        writer.Close()
        MyBase.PostExecute()
    End Sub
End Class
"""

JOB = """job: people
sources:
  people:
    type: csv
    path: people.csv
steps:
  - name: upper
    script:
      language: vb
      inputs: [people]
      column_types: {age: int}
      code: |
        Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)
            Row.name = UCase(Trim(Row.name))
            Row.age = Row.age + 1
        End Sub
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


def test_designer_converts_vb_and_goes_back(client):
    r = client.get("/jobs/node/form?job=people.yaml&node=step:0", headers=H)
    assert "Convert to Python" in r.text and "Convert this VB.NET script" in r.text
    r = client.post(
        "/jobs/script/convert?job=people.yaml&node=step:0", data={"csrf": TOKEN}, headers=H
    )
    assert "Converted to Python: 100%" in r.text and "Back to VB.NET" in r.text
    spec = load_job(client.jobs / "people.yaml").steps[0].script
    assert spec.language == "python" and spec.original.language == "vb"
    assert 'row["name"] = row["name"].strip().upper()' in spec.code
    r = client.post(
        "/jobs/script/revert?job=people.yaml&node=step:0", data={"csrf": TOKEN}, headers=H
    )
    spec = load_job(client.jobs / "people.yaml").steps[0].script
    assert spec.language == "vb" and "UCase" in spec.code


def test_cli_convert_file_reads_vb(tmp_path):
    src = tmp_path / "ScriptMain.vb"
    src.write_text(VB, encoding="utf-8")
    out = tmp_path / "script.py"
    res = CliRunner().invoke(cli_app, ["script", "convert-file", str(src), "--out", str(out)])
    assert res.exit_code == 0, res.output
    text = out.read_text(encoding="utf-8")
    assert "Converted from VB.NET" in text and "def process(row, ctx):" in text
    assert "0 need review" in res.output


@needs_dotnet
def test_compare_vb_with_its_python(tmp_path):
    con = sqlite3.connect(":memory:")
    table(con, "inp", ["Name", "Qty"], [(" ann ", 1), ("bob", 2), ("cy ", 3)])
    spec = ScriptStep(
        language="vb",
        code=VB,
        inputs=["inp"],
        column_types={"Qty": "int"},
        path_map={"C:\\Out\\": "."},
    )
    rep = compare_step(con, "inp", "names", spec, vars={}, base_dir=tmp_path)
    assert rep.identical, rep.summary()
    assert rep.label == "VB.NET" and rep.rows == {"VB.NET": 3, "Python": 3}
    assert [(f.name, f.status) for f in rep.files] == [("names.csv", "identical")]
    assert "VB.NET 3" in rep.summary()
