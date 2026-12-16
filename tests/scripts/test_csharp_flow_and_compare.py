"""C# Script Tasks in flows, the compare check, and the real-package compile check."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from scriptfixtures import needs_dotnet, table

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "flows"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "importers"))

from flowfixtures import run  # noqa: E402

from d365tool.jobs.transforms import ScriptStep  # noqa: E402
from d365tool.scripts.ops import compare_step  # noqa: E402

pytestmark = needs_dotnet

ROOT = Path(__file__).resolve().parents[2]
REAL = ROOT / "docs" / "vs_project" / "Price Increase"


def test_flow_csharp_script_task_sets_vars_and_writes_mapped_file(tmp_path):
    rep = run(
        r"""
flow: x
params: {base: 10}
vars: {total: 1, label: ""}
tasks:
  - name: s
    type: script
    language: csharp
    path_map: {'C:\Drop\': ./drop}
    code: |
      public void Main()
      {
          int total = (int)Dts.Variables["User::total"].Value;
          int b = (int)Dts.Variables["$Package::base"].Value;
          Dts.Variables["User::total"].Value = total + b;
          Dts.Variables["label"].Value = "from C#";
          System.IO.File.WriteAllText(@"C:\Drop\done.txt", "ok");
          Dts.TaskResult = (int)ScriptResults.Success;
      }
""",
        tmp_path,
    )
    assert rep.status == "succeeded", rep.tasks
    assert rep.vars["total"] == 11 and rep.vars["label"] == "from C#"
    assert (tmp_path / "drop" / "done.txt").read_text() == "ok"


def test_flow_csharp_script_task_failure(tmp_path):
    rep = run(
        """
flow: x
tasks:
  - name: s
    type: script
    language: csharp
    code: |
      public void Main()
      {
          bool again = false;
          Dts.Events.FireError(0, "check", "nothing to do", "", 0);
          Dts.TaskResult = (int)ScriptResults.Failure;
      }
""",
        tmp_path,
    )
    assert rep.status == "failed"
    assert "nothing to do" in rep.tasks["s"].message


CS = """
using System.IO;
public class ScriptMain : UserComponent
{
    StreamWriter w;
    public override void PreExecute() { w = new StreamWriter(@"C:\\Out\\names.csv"); }
    public override void Input0_ProcessInputRow(Input0Buffer Row)
    {
        Row.Name = Row.Name.Trim().ToUpper();
        w.WriteLine(Row.Name + "," + Row.Qty);
    }
    public override void PostExecute() { w.Close(); }
}
"""


def _input(con):
    table(con, "inp", ["Name", "Qty"], [(" ann ", 1), ("bob", 2), ("cy ", 3)])


def test_compare_identical(tmp_path):
    con = sqlite3.connect(":memory:")
    _input(con)
    spec = ScriptStep(
        language="csharp",
        code=CS,
        inputs=["inp"],
        column_types={"Qty": "int"},
        path_map={"C:\\Out\\": "."},
    )
    rep = compare_step(con, "inp", "names", spec, vars={}, base_dir=tmp_path)
    assert rep.identical, rep.summary()
    assert rep.rows == {"C#": 3, "Python": 3} and rep.identical_rows == 3
    assert [(f.name, f.status) for f in rep.files] == [("names.csv", "identical")]
    assert not list(tmp_path.iterdir())  # ran in its own folders


def test_compare_different(tmp_path):
    con = sqlite3.connect(":memory:")
    _input(con)
    py = (
        "def process(row, ctx):\n"
        "    row['Name'] = row['Name'].strip().lower()\n"
        "    if row['Qty'] < 3:\n"
        "        with ctx.open_file('C:\\\\Out\\\\names.csv', 'a') as f:\n"
        "            f.write(row['Name'] + '\\n')\n"
        "    return row\n"
    )
    spec = ScriptStep(
        language="python",
        code=py,
        inputs=["inp"],
        column_types={"Qty": "int"},
        path_map={"C:\\Out\\": "."},
        original={"language": "csharp", "code": CS},
    )
    rep = compare_step(con, "inp", "names", spec, vars={}, base_dir=tmp_path)
    assert not rep.identical
    assert rep.different_rows == 3
    assert rep.diffs[0].column == "Name" and rep.diffs[0].csharp == "ANN"
    assert rep.files[0].status == "different" and "line 1" in rep.files[0].detail
    assert "DIFFERENT" in rep.summary()


@pytest.mark.skipif(not REAL.is_dir(), reason="real SSIS package not present")
def test_real_package_scripts_compile(tmp_path):
    from d365tool.importers.ssis import import_ssis
    from d365tool.scripts import csharp

    r = import_ssis(REAL / "Price Increase.dtproj", tmp_path / "out")
    results = {}
    for f in r.flows:
        for s in f.job.steps:
            if s.script is not None and s.script.language == "csharp":
                res = csharp.compile_job_step(f.job, s, f.file.parent)
                results[f"{f.job.job}/{s.name}"] = (res.ok, [str(d) for d in res.errors])
    assert len(results) == 6
    assert all(ok for ok, _ in results.values()), results


def test_imported_package_scripts_run_end_to_end(tmp_path):
    from test_ssis_csharp_scripts import build

    from d365tool.importers.ssis import import_ssis
    from d365tool.jobs.steps import execute_step

    p = tmp_path / "src" / "Scripts.dtsx"
    p.parent.mkdir(parents=True)
    p.write_text(build(), encoding="utf-8")
    r = import_ssis(p, tmp_path / "jobs")
    job = r.flows[0].job
    con = sqlite3.connect(":memory:")
    table(con, "rows", ["name", "qty"], [(" a ", 1), ("b", -2), ("c", 3)])
    params = dict(job.vars)
    for name in ("label_rows_input", "label_rows", "split_rows_input", "split_rows"):
        step = next(s for s in job.steps if s.name == name)
        execute_step(con, step, params, base_dir=tmp_path / "jobs")
    assert con.execute("SELECT * FROM label_rows").fetchall() == [
        (" a ", 1, "a:1"),
        ("b", -2, "b:-2"),
        ("c", 3, "c:3"),
    ]
    assert params["vCount"] == 3
    assert con.execute("SELECT * FROM split_rows").fetchall() == [(" a ", 2), ("c", 6)]
    assert con.execute("SELECT * FROM split_rows__bad_rows").fetchall() == [("negative",)]
    assert (tmp_path / "jobs" / "files" / "seen.txt").read_text() == " a \nc\n"
