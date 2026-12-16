# ruff: noqa: E501
"""C# -> Python conversion: golden output per construct, TODO handling and pattern hints."""

from __future__ import annotations

import ast
import sqlite3
import textwrap

import pytest

from d365tool.jobs.models import Step
from d365tool.jobs.steps import execute_step
from d365tool.translate.csharp_to_python import TODO_MARK, translate
from d365tool.translate.csrt import add_months, cs_format, group_by, round_half_up, try_int


def body(code: str, **kw) -> str:
    """The converted code without the docstring and imports."""
    tr = translate(code, **kw)
    assert tr.ok, tr.warnings
    ast.parse(tr.python)
    text = tr.python.split('"""', 2)[2]
    lines = [ln for ln in text.splitlines() if not ln.startswith(("import ", "from "))]
    return "\n".join(lines).strip() + "\n"


def row_method(stmts: str) -> str:
    return (
        "public override void Input0_ProcessInputRow(Input0Buffer Row)\n{\n"
        + textwrap.indent(textwrap.dedent(stmts), "    ")
        + "}\n"
    )


def lines_of(stmts: str, **kw) -> list[str]:
    out = body(row_method(stmts), **kw).splitlines()
    return [ln[4:] for ln in out[1:] if ln.strip() and ln != "    return row"]


def test_ssis_methods_and_state_golden():
    code = """
public class ScriptMain : UserComponent
{
    private const int MaxItems = 3;
    private int seen = 0;
    private List<string> names = new List<string>();

    public override void PreExecute()
    {
        base.PreExecute();
        seen = 0;
    }

    public override void Input0_ProcessInputRow(Input0Buffer Row)
    {
        seen++;
        if (Row.Name_IsNull) { return; }
        Row.Name = Row.Name.Trim();
        names.Add(Row.Name);
    }

    public override void PostExecute()
    {
        Variables.Count = seen;
        base.PostExecute();
    }
}
"""
    assert body(code) == textwrap.dedent(
        """\
        MAX_ITEMS = 3

        seen = 0
        names = []


        def setup(ctx):
            global seen
            seen = 0


        def process(row, ctx):
            global seen
            seen += 1
            if row["Name"] is None:
                return row
            row["Name"] = row["Name"].strip()
            names.append(row["Name"])
            return row


        def finish(ctx):
            ctx.vars["Count"] = seen
        """
    )


@pytest.mark.parametrize(
    ("cs", "py"),
    [
        ("string s = Row.Name.Trim().ToUpper();", 's = row["Name"].strip().upper()'),
        ("var a = s.Substring(2);", "a = s[2:]"),
        ("var a = s.Substring(1, 3);", "a = s[1:1 + 3]"),
        ('var a = s.Replace("a", "b");', 'a = s.replace("a", "b")'),
        ("var a = s.Split(',');", 'a = s.split(",")'),
        ('bool a = s.Contains("x");', 'a = "x" in s'),
        (
            'bool a = s.StartsWith("A") || s.EndsWith("Z");',
            'a = s.startswith("A") or s.endswith("Z")',
        ),
        ('int a = s.IndexOf("q");', 'a = s.find("q")'),
        ("var a = s.PadLeft(5, '0');", 'a = s.rjust(5, "0")'),
        ("var a = s.TrimEnd('.');", 'a = s.rstrip(".")'),
        ("int a = s.Length;", "a = len(s)"),
        ("bool a = string.IsNullOrEmpty(s);", "a = not s"),
        ("bool a = !string.IsNullOrWhiteSpace(s);", 'a = (s or "").strip()'),
        ('var a = string.Join(";", parts);', 'a = ";".join(parts)'),
        ('var a = string.Format("{0} x {1:0.00}", s, n);', 'a = f"{s} x {n:.2f}"'),
        ('var a = $"{s}-{n:N2}";', 'a = f"{s}-{n:,.2f}"'),
        ('var a = "item_" + n + "_id";', 'a = f"item_{n}_id"'),
        ('var a = s + "!";', 'a = f"{s}!"'),
        ('var a = s ?? "none";', 'a = s if s is not None else "none"'),
        ("var a = n > 2 ? 1 : 0;", "a = 1 if n > 2 else 0"),
        ("var a = n / 2;", "a = n // 2"),
        ("var a = d / 2;", "a = d / 2"),
        ("var a = 1.5m;", 'a = Decimal("1.5")'),
        ("var a = (int)d;", "a = int(d)"),
        ("var a = Convert.ToInt32(s);", "a = int(s)"),
        ("var a = Convert.ToDecimal(s);", "a = Decimal(str(s))"),
        ("var a = int.Parse(s);", "a = int(s)"),
        ("var a = double.Parse(s);", "a = float(s)"),
        ("var a = Math.Round(d, 2);", "a = round(d, 2)"),
        ("var a = Math.Round(d, 2, MidpointRounding.AwayFromZero);", "a = round_half_up(d, 2)"),
        ("var a = Math.Max(n, 3) + Math.Abs(n);", "a = max(n, 3) + abs(n)"),
        ("var a = Math.Ceiling(d);", "a = math.ceil(d)"),
        ("var a = DateTime.Now;", "a = datetime.now()"),
        ("var a = dt.AddDays(3);", "a = dt + timedelta(days=3)"),
        ("var a = dt.AddMonths(1);", "a = add_months(dt, 1)"),
        ('var a = dt.ToString("yyyy-MM-dd");', 'a = dt.strftime("%Y-%m-%d")'),
        ("var a = dt.Year;", "a = dt.year"),
        ('var a = Regex.IsMatch(s, @"^\\d+$");', 'a = re.search(r"^\\d+$", s) is not None'),
        ('var a = Regex.Replace(s, "(a)(b)", "$2$1");', 'a = re.sub("(a)(b)", r"\\2\\1", s)'),
        ("var a = new List<string>();", "a = []"),
        ("var a = new Dictionary<string, int>();", "a = {}"),
        ("var a = new HashSet<string>();", "a = set()"),
        ("var a = new int[] { 1, 2 };", "a = [1, 2]"),
        ("var a = new string[3];", "a = [None] * 3"),
        ('var a = new Dictionary<string, int> { { "x", 1 } };', 'a = {"x": 1}'),
    ],
)
def test_expressions(cs, py):
    pre = (
        "string s = Row.Name; string[] parts = null; int n = 1; double d = 1.5; "
        "DateTime dt = DateTime.Now;\n"
    )
    got = lines_of(pre + cs + "\n")[5:]
    assert got == [py]


def test_row_columns_variables_and_null_checks():
    got = lines_of(
        """
        if (Row.Qty_IsNull || Row.Qty > 5) Row.Flag = "x";
        Row.Note_IsNull = true;
        Row.Price = Row.Price * 2;
        Variables.Total = Variables.Total + Row.Qty;
        """,
        column_types={"Price": "decimal", "Qty": "int"},
    )
    assert got == [
        'if row["Qty"] is None or row["Qty"] > 5:',
        '    row["Flag"] = "x"',
        'row["Note"] = None',
        'row["Price"] = row["Price"] * 2',
        'ctx.vars["Total"] = ctx.vars["Total"] + row["Qty"]',
    ]


def test_property_names_map_back_to_column_names():
    got = lines_of('Row.RampID = "x";', columns=["Ramp_ID", "Other"])
    assert got == ['row["Ramp_ID"] = "x"']


def test_control_flow():
    got = lines_of(
        """
        int total = 0;
        var items = new List<int> { 1, 2 };
        for (int i = 0; i < 10; i++) { total += i; }
        for (int j = 3; j >= 1; j--) total -= j;
        foreach (var x in items) { if (x > 2) { continue; } else if (x == 0) break; else { total++; } }
        while (total > 100) { total /= 2; }
        do { total--; } while (total > 5);
        switch (Row.Code) { case 1: case 2: Row.L = "low"; break; case 3: Row.L = "mid"; break; default: Row.L = "high"; break; }
        """,
        column_types={"Code": "int"},
    )
    assert got[:3] == ["total = 0", "items = [1, 2]", "for i in range(10):"]
    assert "for j in range(3, 0, -1):" in got
    assert got[got.index("for x in items:") + 1 : got.index("for x in items:") + 7] == [
        "    if x > 2:",
        "        continue",
        "    elif x == 0:",
        "        break",
        "    else:",
        "        total += 1",
    ]
    assert "while total > 100:" in got and "    total //= 2" in got
    assert got[got.index("while True:") : got.index("while True:") + 4] == [
        "while True:",
        "    total -= 1",
        "    if not (total > 5):",
        "        break",
    ]
    i = got.index('if row["Code"] in (1, 2):')
    assert got[i : i + 6] == [
        'if row["Code"] in (1, 2):',
        '    row["L"] = "low"',
        'elif row["Code"] == 3:',
        '    row["L"] = "mid"',
        "else:",
        '    row["L"] = "high"',
    ]


def test_collections_and_linq():
    got = lines_of(
        """
        var names = new List<string>();
        var counts = new Dictionary<string, int>();
        if (!counts.ContainsKey(Row.K)) counts.Add(Row.K, 0);
        counts[Row.K]++;
        int v;
        if (counts.TryGetValue("x", out v)) { Row.V = v; }
        var big = names.Where(n => n.Length > 3).Select(n => n.ToUpper()).ToList();
        bool any = names.Any(n => n == "a");
        int cnt = names.Count(n => n.StartsWith("b"));
        var sorted = names.OrderByDescending(n => n.Length).ToList();
        var groups = names.GroupBy(n => n.Substring(0, 1));
        foreach (KeyValuePair<string, int> kv in counts) { Row.Last = kv.Key + "=" + kv.Value; }
        """
    )
    assert got == [
        "names = []",
        "counts = {}",
        'if row["K"] not in counts:',
        '    counts[row["K"]] = 0',
        'counts[row["K"]] += 1',
        "v = 0",
        'v = counts.get("x")',
        'if "x" in counts:',
        '    row["V"] = v',
        "big = [n.upper() for n in names if len(n) > 3]",
        'any_ = any(n == "a" for n in names)',
        'cnt = sum(1 for n in names if n.startswith("b"))',
        "sorted_ = sorted(names, key=lambda n: len(n), reverse=True)",
        "groups = group_by(names, lambda n: n[:1])",
        "for kv in counts.items():",
        '    row["Last"] = f"{kv[0]}={kv[1]}"',
    ]


def test_try_parse_and_exceptions():
    got = lines_of(
        """
        int n;
        if (!int.TryParse(Row.Text, out n)) { throw new FormatException("not a number: " + Row.Text); }
        try { Row.N = 10 / n; }
        catch (DivideByZeroException ex) { Row.Err = ex.Message; }
        finally { Row.Done = true; }
        """
    )
    assert got == [
        "n = 0",
        'parsed, n = try_int(row["Text"])',
        "if not parsed:",
        '    raise ValueError(f"not a number: {row["Text"]}")',
        "try:",
        '    row["N"] = 10 // n',
        "except ZeroDivisionError as ex:",
        '    row["Err"] = str(ex)',
        "finally:",
        '    row["Done"] = True',
    ]


def test_files_events_and_using():
    code = r"""
public override void PostExecute()
{
    using (StreamWriter w = new StreamWriter(@"C:\Out\x.csv", true, Encoding.UTF8))
    {
        w.WriteLine("a,b");
    }
    File.WriteAllText(@"C:\Out\y.txt", "hello");
    bool fire = true;
    ComponentMetaData.FireInformation(0, "src", "done", "", 0, ref fire);
    bool cancel;
    ComponentMetaData.FireError(0, "src", "bad", "", 0, out cancel);
    MessageBox.Show("hi");
}
"""
    assert body(code) == textwrap.dedent(
        """\
        def finish(ctx):
            with ctx.open_file(r"C:\\Out\\x.csv", "a", encoding="utf-8-sig") as w:
                w.write("a,b\\n")
            ctx.write_file(r"C:\\Out\\y.txt", "hello")
            fire = True
            ctx.log("done")
            cancel = False
            ctx.error("bad")
            ctx.log("hi")
        """
    )


def test_helpers_get_ctx_when_they_need_it():
    code = """
private void Log(string m) { bool f = true; ComponentMetaData.FireInformation(0, "", m, "", 0, ref f); }
private int Twice(int x) { return x * 2; }
private void Both(int x) { Log("x=" + Twice(x)); }
public override void Input0_ProcessInputRow(Input0Buffer Row) { Both(Row.Qty); }
"""
    out = body(code, column_types={"Qty": "int"})
    assert "def log(ctx, m):" in out and "def twice(x):" in out
    assert "def both(ctx, x):" in out and '    log(ctx, f"x={twice(x)}")' in out
    assert '    both(ctx, row["Qty"])' in out


def test_async_output_rows():
    got = body(
        row_method(
            "for (int i = 1; i <= Row.Qty; i++) { Output0Buffer.AddRow(); "
            "Output0Buffer.Id = Row.Id; Output0Buffer.Seq = i; }\n"
        ),
        column_types={"Qty": "int"},
    )
    assert got == textwrap.dedent(
        """\
        def process(row, ctx):
            for i in range(1, row["Qty"] + 1):
                output0 = ctx.add_row()
                output0["Id"] = row["Id"]
                output0["Seq"] = i
        """
    )


def test_script_task():
    code = """
namespace ST_x {
public partial class ScriptMain : Microsoft.SqlServer.Dts.Tasks.ScriptTask.VSTARTScriptObjectModelBase
{
    public void Main()
    {
        int n = (int)Dts.Variables["User::Count"].Value;
        Dts.Variables["User::Count"].Value = n + 1;
        if (n > 5) { Dts.TaskResult = (int)ScriptResults.Failure; return; }
        Dts.TaskResult = (int)ScriptResults.Success;
    }
    enum ScriptResults { Success = 0, Failure = 1 };
}
}
"""
    assert body(code) == textwrap.dedent(
        """\
        def process(rows, ctx):
            n = int(ctx.vars["Count"])
            ctx.vars["Count"] = n + 1
            if n > 5:
                raise RuntimeError("the script task reported failure")
            # Dts.TaskResult = (int)ScriptResults.Success
            return ctx.vars
        """
    )


def test_untranslatable_lines_become_todos():
    tr = translate(
        row_method(
            """
            var sb = new StringBuilder();
            Row.Out = Row.Name.ToUpper();
            unsafe { int* p = null; }
            """
        )
    )
    assert tr.ok
    # The unsafe block's inner statement counts as not converted too.
    assert tr.needs_review == 2 and tr.statements == 4 and tr.percent == 25
    todo = [ln.strip() for ln in tr.python.splitlines() if ln.strip().startswith(f"# {TODO_MARK}")]
    assert todo[0].startswith("# TODO(C#): var sb = new StringBuilder();")
    assert todo[1].startswith("# TODO(C#): unsafe { int* p = null; }")
    assert [t.line for t in tr.todos] == [4, 6]  # lines of the C# source
    assert "2 need review" in tr.report() and "line 4: var sb" in tr.report()


def test_vb_goes_to_the_vb_converter():
    tr = translate("Public Sub Main()\nEnd Sub", language="vb")
    assert tr.ok and tr.mark == "TODO(VB)" and "Converted from VB.NET" in tr.python


def test_pattern_hints():
    group_csv = """
Dictionary<string, List<string>> groups = new Dictionary<string, List<string>>();
StreamWriter w;
public override void PreExecute() { w = new StreamWriter(@"C:\\o.csv"); }
public override void Input0_ProcessInputRow(Input0Buffer Row)
{
    if (!groups.ContainsKey(Row.K)) groups.Add(Row.K, new List<string>());
    groups[Row.K].Add(Row.V);
}
public override void PostExecute()
{
    for (int i = 1; i <= MaxItems; i++) { w.Write("item_" + i + "_id,"); }
    w.Close();
}
private const int MaxItems = 5;
"""
    hints = translate(group_csv).hints
    assert any("aggregate" in h for h in hints)
    assert any("pivot" in h for h in hints)
    lookup = """
Dictionary<string, string> codes = new Dictionary<string, string>();
public override void PreExecute() { codes.Add("A", "Alpha"); }
public override void Input0_ProcessInputRow(Input0Buffer Row)
{
    string v;
    if (codes.TryGetValue(Row.Code, out v)) Row.Label = v;
}
"""
    assert any("lookup" in h for h in translate(lookup).hints)
    derived = row_method('Row.Full = Row.First + " " + Row.Last;\n')
    assert any("derived_column" in h for h in translate(derived).hints)


def test_converted_code_runs_in_the_python_worker(tmp_path):
    code = r"""
public class ScriptMain : UserComponent
{
    private Dictionary<string, int> counts = new Dictionary<string, int>();
    public override void Input0_ProcessInputRow(Input0Buffer Row)
    {
        string key = Row.City_IsNull ? "(none)" : Row.City.Trim().ToUpper();
        if (!counts.ContainsKey(key)) counts.Add(key, 0);
        counts[key] += Row.Qty;
        Row.City = key;
    }
    public override void PostExecute()
    {
        List<string> lines = new List<string>();
        foreach (KeyValuePair<string, int> kv in counts) { lines.Add(kv.Key + ";" + kv.Value); }
        File.WriteAllText(@"C:\Out\cities.txt", string.Join("\n", lines.ToArray()));
        Variables.Cities = counts.Count;
    }
}
"""
    tr = translate(code, column_types={"Qty": "int"})
    assert tr.needs_review == 0
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (City, Qty)")
    con.executemany(
        "INSERT INTO t VALUES (?, ?)", [(" oslo", 2), ("Rome", 1), ("OSLO ", 3), (None, 4)]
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
        ("OSLO", 2),
        ("ROME", 1),
        ("OSLO", 3),
        ("(none)", 4),
    ]
    assert (tmp_path / "cities.txt").read_text() == "OSLO;5\nROME;1\n(none);4"
    assert params["Cities"] == 3


def test_runtime_helpers():
    assert cs_format(1.5, "0.####") == "1.5"
    assert cs_format(2, "0.####") == "2"
    assert cs_format(1.23456, "0.00##") == "1.2346"
    assert cs_format(1234.5, "#,##0.00") == "1,234.50"
    assert cs_format(7, "000") == "007"
    assert try_int("12") == (True, 12) and try_int("x") == (False, 0)
    from datetime import datetime

    assert add_months(datetime(2024, 1, 31), 1) == datetime(2024, 2, 29)
    assert str(round_half_up(2.345, 2)) == "2.35"
    g = group_by(["ab", "ac", "b"], lambda s: s[0])
    assert [(x.key, list(x)) for x in g] == [("a", ["ab", "ac"]), ("b", ["b"])]
