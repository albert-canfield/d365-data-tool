# ruff: noqa: E501
"""The .NET script host: compile diagnostics, Script Components, Script Tasks, VB.NET,
runtime errors, path remapping and cancelling (needs a .NET 8+ runtime)."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest
from scriptfixtures import needs_dotnet, rows, table

from d365tool.jobs.models import Step
from d365tool.jobs.script import ScriptError, ScriptStopped, run_script_ex, stream_process
from d365tool.jobs.steps import StepError, execute_step
from d365tool.jobs.transforms import ScriptStep
from d365tool.scripts import csharp

pytestmark = needs_dotnet


def spec(**kw) -> ScriptStep:
    return ScriptStep.model_validate({"language": "csharp", **kw})


def compile_component(code: str, cols: list[str], types: dict[str, str] | None = None):
    s = spec(code=code, inputs=["t"], column_types=types or {})
    return csharp.compile_step(
        s, code, input_cols=cols, out_cols=cols, vars={"vCount": 0}, base_dir=Path(".")
    )


def test_compile_ok_and_diagnostics_with_snippet_line_numbers():
    ok = compile_component(
        "public override void Input0_ProcessInputRow(Input0Buffer Row) { Row.Name = Row.Name.Trim(); }",
        ["Name"],
    )
    assert ok.ok and not ok.errors
    bad = compile_component(
        "public override void Input0_ProcessInputRow(Input0Buffer Row)\n"
        "{\n"
        '    int x = "text";\n'
        "    Row.Missing = 1;\n"
        "}\n",
        ["Name"],
    )
    assert not bad.ok
    found = {(d.line, d.id) for d in bad.errors}
    assert (3, "CS0029") in found  # cannot convert string to int
    assert (4, "CS1061") in found  # no column Missing
    assert all(d.file == "main.cs" for d in bad.errors)


def test_full_class_with_ssis_usings_compiles():
    code = """#region Namespaces
using System;
using System.Data;
using Microsoft.SqlServer.Dts.Pipeline.Wrapper;
using Microsoft.SqlServer.Dts.Runtime.Wrapper;
#endregion

[Microsoft.SqlServer.Dts.Pipeline.SSISScriptComponentEntryPointAttribute]
public class ScriptMain : UserComponent
{
    public override void PreExecute() { base.PreExecute(); }
    public override void Input0_ProcessInputRow(Input0Buffer Row)
    {
        bool cancel;
        if (Row.Qty_IsNull) ComponentMetaData.FireError(0, "x", "no qty", "", 0, out cancel);
    }
}
"""
    res = compile_component(code, ["Qty"], {"Qty": "int"})
    assert res.ok, [str(d) for d in res.diagnostics]


def test_component_rows_new_output_rows_and_file_via_path_map(con, work):
    table(con, "t", ["Name", "Qty", "Price"], [("a", 2, 1.5), (None, 3, 2.25), ("c", 1, 4.0)])
    code = r"""
using System.IO;
public class ScriptMain : UserComponent
{
    StreamWriter w;
    decimal total;
    public override void PreExecute()
    {
        Directory.CreateDirectory(@"C:\Data\Out\sub");
        w = new StreamWriter(@"C:\Data\Out\sub\lines.csv");
    }
    public override void Input0_ProcessInputRow(Input0Buffer Row)
    {
        total += Row.Qty * Row.Price;
        Output0Buffer.AddRow();
        Output0Buffer.Name = Row.Name_IsNull ? "?" : Row.Name.ToUpper();
        Output0Buffer.Amount = Row.Qty * Row.Price;
        w.WriteLine((Row.Name_IsNull ? "" : Row.Name) + ";" + Row.Qty);
        Variables.vCount = Variables.vCount + 1;
    }
    public override void PostExecute()
    {
        w.Close();
        File.WriteAllText(@"C:\Data\Out\total.txt", total.ToString("0.00"));
    }
}
"""
    s = spec(
        code=code,
        inputs=["t"],
        output="async",
        columns=["Name", "Amount"],
        column_types={"Qty": "int", "Price": "decimal", "Amount": "decimal"},
        path_map={"C:\\Data\\Out\\": "./out"},
    )
    res = run_script_ex(con, "s", s, vars={"vCount": 10}, base_dir=work)
    assert res.rows == {"s": 3}
    assert rows(con, "s") == [("A", 3), ("?", 6.75), ("C", 4)]
    assert res.vars == {"vCount": 13}
    assert (work / "out" / "sub" / "lines.csv").read_text().splitlines() == ["a;2", ";3", "c;1"]
    assert (work / "out" / "total.txt").read_text() == "13.75"


def test_synchronous_output_sets_and_adds_columns(con, work):
    table(con, "t", ["id", "name"], [(1, " x "), (2, None)])
    code = """
public override void Input0_ProcessInputRow(Input0Buffer Row)
{
    if (!Row.name_IsNull) Row.name = Row.name.Trim();
    Row.label = "#" + Row.id;
    if (Row.id == 2) Row.name_IsNull = true;
}
"""
    s = spec(code=code, inputs=["t"], columns=["id", "name", "label"])
    res = run_script_ex(con, "s", s, vars={}, base_dir=work)
    assert res.rows["s"] == 2
    assert rows(con, "s") == [(1, "x", "#1"), (2, None, "#2")]


def test_extra_outputs_and_job_step_vars(con, work):
    table(con, "t", ["v"], [(1,), (-2,), (3,)])
    code = """
public override void Input0_ProcessInputRow(Input0Buffer Row)
{
    if (Row.v < 0) { ErrorsBuffer.AddRow(); ErrorsBuffer.Message = "negative " + Row.v; }
    else { Output0Buffer.AddRow(); Output0Buffer.v = Row.v * 10; }
}
public override void PostExecute() { Variables.seen = "done"; }
"""
    step = Step.model_validate(
        {
            "name": "split",
            "script": {
                "language": "csharp",
                "code": code,
                "inputs": ["t"],
                "output": "async",
                "columns": ["v"],
                "column_types": {"v": "int"},
                "extra_outputs": {"Errors": ["Message"]},
            },
        }
    )
    assert step.outputs() == ["split", "split__errors"]
    params = {"seen": ""}
    counts = execute_step(con, step, params, base_dir=work)
    assert counts == {"split": 2, "split__errors": 1}
    assert rows(con, "split") == [(10,), (30,)]
    assert rows(con, "split__errors") == [("negative -2",)]
    assert params["seen"] == "done"


def test_runtime_exception_reports_csharp_line_and_row(con, work):
    table(con, "t", ["id"], [(1,), (2,), (3,)])
    code = """public override void Input0_ProcessInputRow(Input0Buffer Row)
{
    if (Row.id == 2)
    {
        throw new System.Exception("bad row " + Row.id);
    }
}
"""
    s = spec(code=code, inputs=["t"], column_types={"id": "int"})
    with pytest.raises(ScriptError) as e:
        run_script_ex(con, "s", s, vars={}, base_dir=work)
    assert e.value.row == 2
    msg = str(e.value)
    assert "main.cs line 5" in msg and "bad row 2" in msg


def test_on_error_skip_and_null_column_read(con, work):
    table(con, "t", ["id", "name"], [(1, "a"), (2, None), (3, "c")])
    code = """public override void Input0_ProcessInputRow(Input0Buffer Row)
{
    Row.name = Row.name.ToUpper();
}
"""
    s = spec(code=code, inputs=["t"], on_error="skip", column_types={"id": "int"})
    logs: list[str] = []
    run_script_ex(con, "s", s, vars={}, base_dir=work, log=logs.append)
    assert rows(con, "s") == [(1, "A"), (3, "C")]
    assert any("row 2 skipped" in m and "name_IsNull" in m for m in logs)


def test_unmapped_windows_path_is_a_clear_error(con, work):
    import sys

    if sys.platform == "win32":
        pytest.skip("Windows paths are real paths on Windows")
    table(con, "t", ["id"], [(1,)])
    code = r"""public override void PreExecute() { System.IO.File.WriteAllText(@"D:\x\y.txt", "a"); }"""
    s = spec(code=code, inputs=["t"])
    with pytest.raises(ScriptError, match="add a path_map entry"):
        run_script_ex(con, "s", s, vars={}, base_dir=work)


def test_compile_error_fails_the_step_with_diagnostic(con, work):
    table(con, "t", ["id"], [(1,)])
    step = Step.model_validate(
        {"name": "s", "script": {"language": "csharp", "code": "int x = ;", "inputs": ["t"]}}
    )
    with pytest.raises(StepError, match="does not compile: main.cs line 1"):
        execute_step(con, step, {}, base_dir=work)


def test_script_task_variables_and_result(work):
    code = """
using System;
using Microsoft.SqlServer.Dts.Runtime;
namespace ST_1
{
    [Microsoft.SqlServer.Dts.Tasks.ScriptTask.SSISScriptTaskEntryPointAttribute]
    public partial class ScriptMain : Microsoft.SqlServer.Dts.Tasks.ScriptTask.VSTARTScriptObjectModelBase
    {
        public void Main()
        {
            int n = (int)Dts.Variables["User::vCount"].Value;
            Dts.Variables["User::vStatus"].Value = "n=" + (n + 1);
            bool again = true;
            Dts.Events.FireInformation(0, "task", "counted", "", 0, ref again);
            Dts.TaskResult = n >= 0 ? (int)ScriptResults.Success : (int)ScriptResults.Failure;
        }
        enum ScriptResults
        {
            Success = Microsoft.SqlServer.Dts.Runtime.DTSExecResult.Success,
            Failure = Microsoft.SqlServer.Dts.Runtime.DTSExecResult.Failure
        };
    }
}
"""
    logs: list[str] = []

    def run(count: int):
        header = csharp.task_header(
            "csharp", code, vars={"vCount": count, "vStatus": ""}, base_dir=work
        )
        return stream_process(
            csharp.host_command(), header, con=None, input_table=None, targets={},
            timeout=120, cwd=work, label="task", log=logs.append, env=csharp.host_env(),
        )  # fmt: skip

    out = run(4)
    assert out.vars == {"vStatus": "n=5"} and out.result == 0
    assert any("counted" in m for m in logs)
    with pytest.raises(ScriptError, match="set its result to Failure"):
        run(-1)


def test_vb_component_and_task(con, work):
    table(con, "t", ["Name", "Qty"], [("a", 1), ("b", 2)])
    vb = """
Public Class ScriptMain
    Inherits UserComponent
    Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)
        Row.Name = Row.Name.ToUpper() & "-" & CStr(Row.Qty * 2)
    End Sub
End Class
"""
    s = ScriptStep(language="vb", code=vb, inputs=["t"], column_types={"Qty": "int"})
    run_script_ex(con, "s", s, vars={}, base_dir=work)
    assert rows(con, "s") == [("A-2", 1), ("B-4", 2)]
    task = """Public Sub Main()
    Dts.Variables("User::vOut").Value = "vb " & Dts.Variables("vIn").Value.ToString()
    Dts.TaskResult = ScriptResults.Success
End Sub
"""
    header = csharp.task_header("vb", task, vars={"vIn": 7, "vOut": ""}, base_dir=work)
    out = stream_process(
        csharp.host_command(), header, con=None, input_table=None, targets={},
        timeout=120, cwd=work, label="task", env=csharp.host_env(),
    )  # fmt: skip
    assert out.vars == {"vOut": "vb 7"}


def test_vb_compile_error_line():
    vb = 'Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)\n    Dim x As Integer = "a" +\nEnd Sub\n'
    s = ScriptStep(language="vb", code=vb, inputs=["t"])
    res = csharp.compile_step(s, vb, input_cols=["a"], out_cols=["a"], vars={}, base_dir=Path("."))
    assert not res.ok and res.errors[0].line == 2 and res.errors[0].file == "main.vb"


def test_cancel_mid_stream(work):
    db = sqlite3.connect(":memory:", check_same_thread=False)
    table(db, "t", ["id"], [(i,) for i in range(20_000)])
    code = """public override void Input0_ProcessInputRow(Input0Buffer Row)
{
    System.Threading.Thread.Sleep(2);
}
"""
    s = spec(code=code, inputs=["t"], column_types={"id": "int"})
    flag = threading.Event()
    threading.Timer(2.5, flag.set).start()
    started = time.monotonic()
    with pytest.raises(ScriptStopped):
        run_script_ex(db, "s", s, vars={}, base_dir=work, stop=flag.is_set)
    assert time.monotonic() - started < 30
    db.close()


def test_unsupported_api_detection():
    found = csharp.unsupported_apis(
        "using Microsoft.Win32;\nvar k = Registry.CurrentUser;\nusing System.Data.OleDb;"
    )
    assert "the Windows registry (Microsoft.Win32)" in found
    assert any("OleDb" in f for f in found)
    assert csharp.unsupported_apis("using System.Windows.Forms; MessageBox.Show(x);") == []
