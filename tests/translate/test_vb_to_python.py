# ruff: noqa: E501
"""VB.NET -> Python conversion: golden output for SSIS Script Components and Script Tasks,
VB functions and operators, control flow, TODOs with VB line numbers, and the converted
code running in the Python worker."""

from __future__ import annotations

import ast
import sqlite3
import textwrap

import pytest

from d365tool.jobs.io import JobDocument
from d365tool.jobs.models import Step
from d365tool.jobs.steps import execute_step
from d365tool.scripts.ops import REVIEW_TODO_VB, convert_step, revert_step, todo_lines
from d365tool.translate.csharp_to_python import translate
from d365tool.translate.vb_to_python import TODO_MARK, to_csharp, translate_vb


def body(code: str, **kw) -> str:
    """The converted code without the docstring and imports."""
    tr = translate_vb(code, **kw)
    assert tr.ok, tr.warnings
    ast.parse(tr.python)
    text = tr.python.split('"""', 2)[2]
    lines = [ln for ln in text.splitlines() if not ln.startswith(("import ", "from "))]
    return "\n".join(lines).strip() + "\n"


def row_sub(stmts: str) -> str:
    return (
        "Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)\n"
        + textwrap.indent(textwrap.dedent(stmts), "    ")
        + "End Sub\n"
    )


PRE = """\
Dim s As String = Row.Name
Dim n As Integer = 1
Dim d As Double = 1.5
Dim dt As Date = Now
Dim parts() As String = s.Split(","c)
Dim names As New List(Of String)
Dim counts As New Dictionary(Of String, Integer)
"""


def lines_of(stmts: str, **kw) -> list[str]:
    out = body(row_sub(PRE + textwrap.dedent(stmts)), **kw).splitlines()
    return [ln[4:] for ln in out[1:] if ln.strip() and ln != "    return row"][7:]


COMPONENT = """\
' Microsoft SQL Server Integration Services Script Component
' Write scripts using Microsoft Visual Basic 2010.
Imports System
Imports System.Data
Imports Microsoft.SqlServer.Dts.Pipeline.Wrapper
Imports Microsoft.SqlServer.Dts.Runtime.Wrapper

<Microsoft.SqlServer.Dts.Pipeline.SSISScriptComponentEntryPointAttribute> _
<CLSCompliant(False)> _
Public Class ScriptMain
    Inherits UserComponent

    Private Const MaxLen As Integer = 10
    Private rowCount As Integer = 0

    Public Overrides Sub PreExecute()
        MyBase.PreExecute()
        rowCount = 0
    End Sub

    ' Clean up the name and number the rows.
    Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)
        rowCount += 1
        If Row.Name_IsNull Then
            Row.Name = "(none)"
        ElseIf Len(Row.Name) > MaxLen Then
            Row.Name = Left(Row.Name, MaxLen)
        Else
            Row.Name = UCase(Trim(Row.Name))
        End If
        Row.Label = "Row " & rowCount & ": " & _
            Row.Name
    End Sub

    Public Overrides Sub PostExecute()
        Me.Variables.RowCount = rowCount
        MyBase.PostExecute()
    End Sub
End Class
"""


def test_script_component_golden():
    assert body(COMPONENT) == textwrap.dedent(
        """\
        MAX_LEN = 10

        row_count = 0


        def setup(ctx):
            global row_count
            row_count = 0


        # Clean up the name and number the rows.
        def process(row, ctx):
            global row_count
            row_count += 1
            if row["Name"] is None:
                row["Name"] = "(none)"
            elif len(row["Name"]) > MAX_LEN:
                row["Name"] = row["Name"][:MAX_LEN]
            else:
                row["Name"] = row["Name"].strip().upper()
            row["Label"] = f"Row {row_count}: {row["Name"]}"
            return row


        def finish(ctx):
            ctx.vars["RowCount"] = row_count
        """
    )
    tr = translate_vb(COMPONENT)
    assert tr.mark == TODO_MARK and tr.percent == 100 and not tr.todos
    assert "Converted from VB.NET" in tr.python and "VB.NET version is kept" in tr.python


def test_csharp_lines_keep_vb_line_numbers():
    cs, _ = to_csharp(COMPONENT)
    vb = COMPONENT.splitlines()
    out = cs.splitlines()
    assert len(out) >= len(vb)
    i = next(k for k, ln in enumerate(vb) if "ElseIf" in ln)
    assert out[i] == "} else if (Row.Name.Length > MaxLen) {"
    j = next(k for k, ln in enumerate(vb) if "Row.Label" in ln)
    assert out[j].startswith("Row.Label = ") and out[j + 1] == ""


@pytest.mark.parametrize(
    ("vb", "py"),
    [
        ("Dim a As String = Left(s, 3)", "a = s[:3]"),
        ("Dim a As String = Right(s, 2)", "a = s[len(s) - 2:]"),
        ("Dim a As String = Mid(s, 2)", "a = s[1:]"),
        ("Dim a As String = Mid(s, n, 3)", "a = s[n - 1:n - 1 + 3]"),
        ("Dim a As Integer = Len(s)", "a = len(s)"),
        ("Dim a As String = LTrim(RTrim(s))", "a = s.rstrip().lstrip()"),
        ("Dim a As String = LCase(s) & UCase(s)", 'a = f"{s.lower()}{s.upper()}"'),
        ('Dim a As Integer = InStr(s, "x")', 'a = s.find("x") + 1'),
        ('Dim a As Integer = InStr(3, s, "x")', 'a = s.find("x", 3 - 1) + 1'),
        ('Dim a As String = Replace(s, "a", "b")', 'a = s.replace("a", "b")'),
        ("Dim a As Integer = CInt(s)", "a = int(s)"),
        ("Dim a As Double = CDbl(s)", "a = float(s)"),
        ("Dim a As String = CStr(n)", "a = str(n)"),
        ("Dim a As Date = CDate(s)", "a = parse_datetime(s)"),
        ("Dim a As Decimal = CDec(s)", "a = Decimal(str(s))"),
        ("Dim a As Boolean = IsNothing(s)", "a = s is None"),
        ("Dim a As Boolean = IsDBNull(Row.Name)", 'a = row["Name"] is None'),
        ("Dim a As Boolean = IsNumeric(s)", "a = is_numeric(s)"),
        ('Dim a As String = s & n & "x"', 'a = f"{s}{n}x"'),
        ('Dim a As String = "a" & (n + 1)', 'a = f"a{n + 1}"'),
        ("Dim a As String = s & vbCrLf", 'a = f"{s}\\r\\n"'),
        ("Dim a As Integer = n Mod 3", "a = n % 3"),
        ("Dim a As Integer = n \\ 3", "a = n // 3"),
        ("Dim a As Double = n / 3", "a = float(n) / 3"),
        ("Dim a As Double = n ^ 2", "a = n ** 2"),
        (
            'Dim a As Boolean = Not s = "x" AndAlso n <> 2 OrElse d > 1',
            'a = not s == "x" and n != 2 or d > 1',
        ),
        ("Dim a As Boolean = s IsNot Nothing", "a = s is not None"),
        ('Dim a As String = If(n > 1, "a", "b")', 'a = "a" if n > 1 else "b"'),
        ('Dim a As String = IIf(n > 1, "a", "b")', 'a = "a" if n > 1 else "b"'),
        ('Dim a As String = If(s, "none")', 'a = s if s is not None else "none"'),
        ('Dim a As String = Format(d, "0.00")', 'a = f"{d:.2f}"'),
        ('Dim a As String = Format(Now, "yyyy-MM-dd")', 'a = datetime.now().strftime("%Y-%m-%d")'),
        ('Dim a As Date = DateAdd("d", -7, dt)', "a = dt + timedelta(days=-7)"),
        ("Dim a As Integer = Year(dt)", "a = dt.year"),
        ("Dim a As String = s.Trim.ToUpper", "a = s.strip().upper()"),
        ('Dim a As String = s.Split(","c)(0)', 'a = s.split(",")[0]'),
        ("Dim a As String = parts(1)", "a = parts[1]"),
        ("Dim a As Integer = names.Count", "a = len(names)"),
        ("Dim a As Boolean = counts.ContainsKey(s)", "a = s in counts"),
        ('Dim a As String = String.Format("{0}-{1}", s, n)', 'a = f"{s}-{n}"'),
        ("Dim a As Integer = Integer.Parse(s)", "a = int(s)"),
        ("Dim a As Decimal = 1.5D", 'a = Decimal("1.5")'),
        ("Dim a As Date = #1/31/2020#", "a = datetime(2020, 1, 31)"),
        ('Dim a As String = "say ""hi"""', "a = 'say \"hi\"'"),
        ('Dim a As String = "C:\\Out\\x.csv"', 'a = r"C:\\Out\\x.csv"'),
        ("Dim a(3) As Integer", "a = [0] * 4"),
        ('Dim a() As String = {"a", "b"}', 'a = ["a", "b"]'),
        ("Dim a As New Dictionary(Of String, Integer)", "a = {}"),
        (
            "Dim a = names.Where(Function(x) x.Length > 2).ToList()",
            "a = [x for x in names if len(x) > 2]",
        ),
        ("Dim a As String = TRIM(row.NAME)", 'a = row["NAME"].strip()'),
        ('s &= "x"', 's += "x"'),
        ("s &= n", 's += f"{n}"'),
        ("Row.Name_IsNull = True", 'row["Name"] = None'),
        ("Me.Variables.Total = n", 'ctx.vars["Total"] = n'),
        ('Dts.Variables("User::Total").Value = n', 'ctx.vars["Total"] = n'),
        ('n = CInt(Me.ReadOnlyVariables("User::Start").Value)', 'n = int(ctx.vars["Start"])'),
        ("counts(s) = counts(s) + 1", "counts[s] = counts[s] + 1"),
        ("names.Add(s)", "names.append(s)"),
        (
            'Me.ComponentMetaData.FireInformation(0, "Src", "msg " & n, "", 0, True)',
            'ctx.log(f"msg {n}")',
        ),
        ('ComponentMetaData.FireError(0, "Src", "bad", "", 0, True)', 'ctx.error("bad")'),
        ('Throw New Exception("bad " & s)', 'raise Exception(f"bad {s}")'),
        (
            'File.AppendAllText("C:\\Out\\log.txt", s & vbCrLf)',
            'ctx.write_file(r"C:\\Out\\log.txt", f"{s}\\r\\n", append=True)',
        ),
    ],
)
def test_expressions_and_statements(vb, py):
    assert lines_of(vb + "\n", column_types={"Qty": "int"}) == [py]


def test_control_flow():
    got = lines_of(
        """\
        Dim total As Integer = 0
        For i As Integer = 1 To 10
            total += i
        Next
        For j As Integer = 3 To 1 Step -1 : total -= j : Next
        For Each x As String In names
            If x.Length > 2 Then
                Continue For
            ElseIf x = "" Then
                Exit For
            Else
                total += 1
            End If
        Next x
        While total > 100
            total = total \\ 2
        End While
        Do While total > 50
            total -= 1
        Loop
        Do
            total -= 1
        Loop Until total < 5
        Select Case Row.Code
            Case 1, 2
                Row.L = "low"
            Case 3 To 5
                Row.L = "mid"
            Case Is > 5
                Row.L = "high"
            Case Else
                Row.L = "?"
        End Select
        If total = 0 Then total = 1 Else total = 2
        Try
            total = 10 \\ total
        Catch ex As DivideByZeroException
            Row.Err = ex.Message
        Finally
            Row.Done = True
        End Try
        """,
        column_types={"Code": "int"},
    )
    assert got[:3] == ["total = 0", "for i in range(1, 11):", "    total += i"]
    assert "for j in range(3, 0, -1):" in got
    k = got.index("for x in names:")
    assert got[k + 1 : k + 7] == [
        "    if len(x) > 2:",
        "        continue",
        '    elif x == "":',
        "        break",
        "    else:",
        "        total += 1",
    ]
    assert "while total > 100:" in got and "    total = total // 2" in got
    assert "while total > 50:" in got
    k = got.index("while True:")
    assert got[k : k + 4] == [
        "while True:",
        "    total -= 1",
        "    if not (not total < 5):",
        "        break",
    ]
    k = got.index('if row["Code"] == 1 or row["Code"] == 2:')
    assert got[k : k + 8] == [
        'if row["Code"] == 1 or row["Code"] == 2:',
        '    row["L"] = "low"',
        'elif row["Code"] >= 3 and row["Code"] <= 5:',
        '    row["L"] = "mid"',
        'elif row["Code"] > 5:',
        '    row["L"] = "high"',
        "else:",
        '    row["L"] = "?"',
    ]
    k = got.index("if total == 0:")
    assert got[k : k + 4] == ["if total == 0:", "    total = 1", "else:", "    total = 2"]
    k = got.index("try:")
    assert got[k : k + 6] == [
        "try:",
        "    total = 10 // total",
        "except ZeroDivisionError as ex:",
        '    row["Err"] = str(ex)',
        "finally:",
        '    row["Done"] = True',
    ]


def test_helpers_async_output_and_files():
    code = """\
Public Class ScriptMain
    Inherits UserComponent

    Private writer As StreamWriter

    Public Overrides Sub PreExecute()
        writer = New StreamWriter("C:\\Out\\names.csv", False)
    End Sub

    Private Function Clean(ByVal value As String) As String
        Return Trim(value).ToUpper()
    End Function

    Private Sub Note(ByVal text As String)
        Me.ComponentMetaData.FireInformation(0, "Script", text, "", 0, True)
    End Sub

    Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)
        For i As Integer = 1 To Row.Qty
            Output0Buffer.AddRow()
            Output0Buffer.Name = Clean(Row.Name)
            Output0Buffer.Seq = i
        Next
        writer.WriteLine(Clean(Row.Name) & ";" & Row.Qty)
        Note("row " & Row.Name)
    End Sub

    Public Overrides Sub PostExecute()
        writer.Close()
    End Sub
End Class
"""
    out = body(code, column_types={"Qty": "int"})
    assert "def clean(value):\n    return value.strip().upper()" in out
    assert "def note(ctx, text):\n    ctx.log(text)" in out
    assert (
        textwrap.dedent(
            """\
        def process(row, ctx):
            for i in range(1, row["Qty"] + 1):
                output0 = ctx.add_row()
                output0["Name"] = clean(row["Name"])
                output0["Seq"] = i
            writer.write(f"{clean(row["Name"])};{row["Qty"]}" + "\\n")
            note(ctx, f"row {row["Name"]}")
        """
        )
        in out
    )
    assert 'writer = ctx.open_file(r"C:\\Out\\names.csv", "w", encoding="utf-8")' in out


def test_script_task_golden():
    code = """\
Imports System
Imports Microsoft.SqlServer.Dts.Runtime

<Microsoft.SqlServer.Dts.Tasks.ScriptTask.SSISScriptTaskEntryPointAttribute()> _
<System.CLSCompliantAttribute(False)> _
Partial Public Class ScriptMain
    Inherits Microsoft.SqlServer.Dts.Tasks.ScriptTask.VSTARTScriptObjectModelBase

    Enum ScriptResults
        Success = Microsoft.SqlServer.Dts.Runtime.DTSExecResult.Success
        Failure = Microsoft.SqlServer.Dts.Runtime.DTSExecResult.Failure
    End Enum

    Public Sub Main()
        Dim n As Integer = CInt(Dts.Variables("User::Count").Value)
        Dts.Variables("User::Count").Value = n + 1
        If n > 5 Then
            Dts.Events.FireWarning(0, "Main", "too many: " & n, "", 0)
            Dts.TaskResult = ScriptResults.Failure
            Return
        End If
        Dts.TaskResult = ScriptResults.Success
    End Sub
End Class
"""
    assert body(code) == textwrap.dedent(
        """\
        def process(rows, ctx):
            n = int(ctx.vars["Count"])
            ctx.vars["Count"] = n + 1
            if n > 5:
                ctx.log(f"too many: {n}")
                raise RuntimeError("the script task reported failure")
            # Dts.TaskResult = ScriptResults.Success
            return ctx.vars
        """
    )
    assert translate_vb(code).kind == "task"


def test_untranslatable_lines_become_todos_with_vb_line_numbers():
    code = row_sub(
        """\
        Dim s As String = Row.Name
        With Row
            .Name = s.Trim()
        End With
        ReDim parts(5)
        If s Like "A*" Then Row.Flag = True
        On Error Resume Next
        Row.Out = UCase(s)
        """
    )
    tr = translate_vb(code)
    assert tr.ok, tr.warnings
    todo = [ln.strip() for ln in tr.python.splitlines() if ln.strip().startswith(f"# {TODO_MARK}")]
    assert todo[0] == f"# {TODO_MARK}: With Row  (a With block)"
    assert any(ln.strip() == "#     .Name = s.Trim()" for ln in tr.python.splitlines())
    assert todo[1].startswith(f"# {TODO_MARK}: ReDim parts(5)")
    assert todo[2].startswith(
        f'# {TODO_MARK}: If s Like "A*" Then Row.Flag = True  (the Like operator)'
    )
    assert todo[3].startswith(f"# {TODO_MARK}: On Error Resume Next")
    assert [t.line for t in tr.todos] == [3, 6, 7, 8]
    assert 'row["Out"] = s.upper()' in tr.python
    assert tr.needs_review == 4 and "search for TODO(VB)" in tr.report()


def test_comments_continuations_and_statement_separators():
    got = lines_of(
        """\
        ' a comment line
        Dim total As Integer = n + _
            2 ' trailing comment
        Dim msg As String = "a" &
            "b" & total
        n = 1 : total = 2
        REM old style comment
        """
    )
    assert got == [
        "# a comment line",
        "total = n + 2  # trailing comment",
        'msg = f"ab{total}"',
        "n = 1",
        "total = 2",
        "# old style comment",
    ]


def test_properties_events_and_options():
    code = """\
Option Strict On
Public Class ScriptMain
    Inherits UserComponent
    Public Property Prefix As String
    Private _limit As Integer
    Public ReadOnly Property Limit() As Integer
        Get
            Return _limit
        End Get
    End Property
    Public Event Changed(ByVal sender As Object)
    Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)
        Row.Name = Prefix & Row.Name
    End Sub
End Class
"""
    tr = translate_vb(code)
    assert tr.ok, tr.warnings
    assert "prefix = None" in tr.python
    assert 'row["Name"] = f"{prefix}{row["Name"]}"' in tr.python
    reasons = {t.text: t.reason for t in tr.todos}
    assert reasons["Public ReadOnly Property Limit() As Integer"] == "property"
    assert reasons["Public Event Changed(ByVal sender As Object)"] == "Event declaration"


def test_converted_vb_runs_in_the_python_worker(tmp_path):
    code = """\
Public Class ScriptMain
    Inherits UserComponent

    Private counts As New Dictionary(Of String, Integer)

    Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)
        Dim key As String
        If Row.City_IsNull Then
            key = "(none)"
        Else
            key = UCase(Trim(Row.City))
        End If
        If Not counts.ContainsKey(key) Then counts.Add(key, 0)
        counts(key) = counts(key) + Row.Qty
        Row.City = key
        Row.Code = Left(key, 2) & "-" & Format(Row.Qty, "000")
    End Sub

    Public Overrides Sub PostExecute()
        Dim lines As New List(Of String)
        For Each kv As KeyValuePair(Of String, Integer) In counts
            lines.Add(kv.Key & ";" & kv.Value)
        Next
        File.WriteAllText("C:\\Out\\cities.txt", String.Join(vbLf, lines.ToArray()))
        Me.Variables.Cities = counts.Count
    End Sub
End Class
"""
    tr = translate_vb(code, column_types={"Qty": "int"})
    assert tr.needs_review == 0, tr.report()
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (City, Qty, Code)")
    con.executemany(
        "INSERT INTO t VALUES (?, ?, ?)",
        [(" oslo", 2, None), ("Rome", 1, None), ("OSLO ", 3, None), (None, 4, None)],
    )
    step = Step.model_validate(
        {
            "name": "s",
            "script": {"inputs": ["t"], "code": tr.python, "path_map": {"C:\\Out\\": "."}},
        }
    )
    params = {"Cities": 0}
    execute_step(con, step, params, base_dir=tmp_path)
    assert con.execute("SELECT * FROM s").fetchall() == [
        ("OSLO", 2, "OS-002"),
        ("ROME", 1, "RO-001"),
        ("OSLO", 3, "OS-003"),
        ("(none)", 4, "(n-004"),
    ]
    assert (tmp_path / "cities.txt").read_text() == "OSLO;5\nROME;1\n(none);4"
    assert params["Cities"] == 3


def test_translate_routes_vb_and_hints_carry_over():
    code = row_sub('Row.Full = Row.First & " " & Row.Last\n')
    tr = translate(code, language="vb")
    assert tr.mark == TODO_MARK
    assert any("derived_column" in h for h in tr.hints)


JOB = """job: people
sources:
  people: {type: csv, path: people.csv}
steps:
  - name: upper
    script:
      language: vb
      inputs: [people]
      code: |
        Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)
            Row.name = UCase(Trim(Row.name))
            With Row
            End With
        End Sub
destinations:
  - {type: csv, from: upper, path: out.csv}
"""


def test_convert_step_and_back(tmp_path):
    p = tmp_path / "people.yaml"
    p.write_text(JOB, encoding="utf-8")
    doc = JobDocument.open(p)
    tr = convert_step(doc, "upper", tmp_path, ["name", "age"])
    doc.save()
    text = p.read_text(encoding="utf-8")
    assert "language: python" in text and "language: vb" in text
    assert REVIEW_TODO_VB in text
    from d365tool.jobs import load_job

    spec = load_job(p).steps[0].script
    assert spec.original.language == "vb"
    assert todo_lines(spec.code) == tr.needs_review == 1
    assert 'row["name"] = row["name"].strip().upper()' in spec.code
    doc = JobDocument.open(p)
    revert_step(doc, "upper")
    doc.save()
    spec = load_job(p).steps[0].script
    assert spec.language == "vb" and spec.original is None
    assert REVIEW_TODO_VB not in p.read_text(encoding="utf-8")
