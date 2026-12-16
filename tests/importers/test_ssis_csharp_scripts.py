"""Script Components with source code import as runnable C# / VB.NET script steps; Script
Tasks as runnable script tasks; export keeps the code in a Script Component."""

from __future__ import annotations

import dtsx_builder as b
import pytest
from sim import simulate

from d365tool.importers.ssis import import_ssis

MAIN_VB = """Imports System
Public Class ScriptMain
    Inherits UserComponent
    Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)
        Row.Label = Row.Name.Trim() & ":" & Row.Qty.ToString()
        Variables.vCount = Variables.vCount + 1
    End Sub
End Class
"""

SPLIT_CS = r"""using System;
using Microsoft.Win32;
public class ScriptMain : UserComponent
{
    public override void Input0_ProcessInputRow(Input0Buffer Row)
    {
        if (Row.Qty < 0) { BadRowsBuffer.AddRow(); BadRowsBuffer.Reason = "negative"; return; }
        CleanBuffer.AddRow();
        CleanBuffer.Name = Row.Name;
        CleanBuffer.Total = Row.Qty * 2;
        System.IO.File.AppendAllText(@"D:\Exports\log\seen.txt", Row.Name + "\n");
    }
}
"""


def source(name: str, code: str) -> list[str]:
    project = "SC_x.vbproj" if name.endswith(".vb") else "SC_x.csproj"
    generated = ["BufferWrapper.cs", "UTF8", "// generated"]
    return [project, "UTF8", "<Project/>", name, "UTF8", code, *generated]


def build() -> str:
    pkg = b.Package("Scripts")
    pkg.var("vCount", "0", data_type="3")
    f = b.Flow("Load")
    src = f.comp(
        "Rows",
        b.T_DV_SOURCE,
        SourceType="1",
        FetchXML='<fetch><entity name="account"><attribute name="name" /></entity></fetch>',
    )
    so = src.output("Primary Output")
    name = so.col("name", "wstr", external="name")
    qty = so.col("qty", "i4", external="qty")

    vb = f.comp("Label Rows", b.T_SCRIPT, ScriptLanguage="VisualBasic",
                ReadOnlyVariables="", ReadWriteVariables="User::vCount")  # fmt: skip
    vb.arrays["SourceCode"] = source("main.vb", MAIN_VB)
    vi = vb.input("Input 0")
    vi.col(name, name="Name")
    vi.col(qty, name="Qty")
    vo = vb.output("Output 0", sync=vi)
    label = vo.col("Label", "wstr")
    f.path(so, vi)

    cs = f.comp("Split Rows", b.T_SCRIPT, ScriptLanguage="CSharp")
    cs.arrays["SourceCode"] = source("main.cs", SPLIT_CS)
    ci = cs.input("Input 0")
    ci.col(name, name="Name")
    ci.col(qty, name="Qty")
    clean = cs.output("Clean")
    clean.col("Name", "wstr")
    clean.col("Total", "numeric")
    bad = cs.output("Bad Rows")
    bad.col("Reason", "wstr")
    f.path(vo, ci)

    dest = f.comp("Out CSV", b.T_FF_DEST, DestinationFilePath="C:\\Out\\labels.csv",
                  FirstRowHasHeader="true", ColumnDelimiter=",")  # fmt: skip
    di = dest.input("Primary Input")
    di.col(label, external="label")
    f.path(clean, di)
    pkg.add(f)

    task = b.Exec(
        "Count Task",
        "Microsoft.ScriptTask",
        b.el(
            "ScriptProject",
            {"Language": "VisualBasic", "ReadWriteVariables": "User::vCount"},
            b.el(
                "ProjectItem",
                {"Name": "ScriptMain.vb"},
                'Public Sub Main()\n    Dts.Variables("User::vCount").Value = 1\n'
                '    IO.File.WriteAllText("C:\\Drop\\x.txt", "a")\nEnd Sub\n',
            ),
        ),
    )
    pkg.add_exec(task)
    return pkg.xml()


@pytest.fixture
def imported(tmp_path):
    p = tmp_path / "src" / "Scripts.dtsx"
    p.parent.mkdir(parents=True)
    p.write_text(build(), encoding="utf-8")
    return import_ssis(p, tmp_path / "jobs")


def test_vb_and_csharp_components_become_script_steps(imported, tmp_path):
    job = imported.flows[0].job
    vb = next(s for s in job.steps if s.name == "label_rows")
    assert vb.script.language == "vb" and vb.script.output == "sync"
    assert vb.script.file == "scripts/load__label-rows.vb"
    assert vb.script.inputs == ["label_rows_input"]
    assert vb.script.columns == ["Name", "Qty", "Label"]
    assert vb.script.column_types == {"Qty": "int"}
    assert vb.script.var_types == {"vCount": "int"} and job.vars["vCount"] == 0
    assert not vb.todo
    assert "Row.Label" in (tmp_path / "jobs" / vb.script.file).read_text()

    cs = next(s for s in job.steps if s.name == "split_rows")
    assert cs.script.language == "csharp" and cs.script.output == "async"
    assert cs.script.output_name == "Clean"
    assert cs.script.columns == ["Name", "Total"]
    assert cs.script.extra_outputs == {"Bad Rows": ["Reason"]}
    assert cs.script.column_types == {"Qty": "int", "Total": "decimal"}
    assert cs.script.path_map == {"D:\\Exports\\log\\": "files"}
    assert cs.outputs() == ["split_rows", "split_rows__bad_rows"]
    assert cs.todo and "Windows registry" in cs.todo[0]
    assert any(t.kind == "script" and "registry" in t.reason for t in job.todo)
    # The destination reads the script's main output.
    assert job.destinations[0].from_ == "split_rows"
    con, _ = simulate(job, {"rows": [{"name": "a", "qty": 1}]})
    assert [c[1] for c in con.execute("PRAGMA table_info(label_rows)")] == ["Name", "Qty", "Label"]


def test_script_task_becomes_runnable_vb_task(imported):
    flow = imported.control[0].flow
    task = next(t for t in flow.tasks if t.name == "count_task")
    assert task.type == "script" and task.language == "vb"
    assert "Dts.Variables" in task.code
    assert task.path_map == {"C:\\Drop\\": "files"}
    assert not task.todo


def test_export_keeps_the_code_in_a_script_component(imported, tmp_path):
    from d365tool.exporters.ssis import ExportOptions, export_ssis
    from d365tool.importers.ssis.inventory import parse_package

    job = imported.flows[0].job
    res = export_ssis(
        [job],
        tmp_path / "ssis",
        ExportOptions(project_name="Back", job_dirs={job.job: tmp_path / "jobs"}),
    )
    assert res.problems == []
    pkg = parse_package(res.packages[0])
    comps = {c.name: c for e in pkg.executables() if e.data_flow for c in e.data_flow.components}
    vb = comps["label_rows"]
    assert vb.properties["ScriptLanguage"] == "VisualBasic"
    assert vb.array_properties["SourceCode"][0] == "load__label-rows.vb"
    assert "Row.Label" in vb.array_properties["SourceCode"][2]
    assert vb.properties.get("ReadWriteVariables") == "User::vCount"
    items = {i.construct: i for i in res.items}
    assert items["step label_rows"].status == "exact"
    back = import_ssis(res.solution, tmp_path / "back")
    again = back.flows[0].job
    step = next(s for s in again.steps if s.name == "label_rows")
    assert step.script == next(s for s in job.steps if s.name == "label_rows").script
    assert (tmp_path / "back" / step.script.file).read_text() == MAIN_VB
