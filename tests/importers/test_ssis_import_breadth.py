"""Importer coverage beyond data flows: containers, tasks, parameters, more components."""

from __future__ import annotations

import json
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import dtsx_builder as b
import pytest

from d365tool.importers.ssis import import_ssis, load_project
from d365tool.jobs import load_job

CM_DTSID = "{00000000-0000-0000-0000-0000000000D1}"


def _exec(ref: str, name: str, kind: str, body: str = "", **attrs: str) -> str:
    a = {
        "DTS:refId": ref,
        "DTS:CreationName": kind,
        "DTS:ExecutableType": kind,
        "DTS:ObjectName": name,
        **attrs,
    }
    return b._el("DTS:Executable", a, body)


def _inner_flow() -> b.Flow:
    f = b.Flow("Inner Flow")
    f.ref_id = "Package\\Load Sequence\\Inner Flow"
    src = f.comp(
        "Staging Rows",
        "Microsoft.OLEDBSource",
        AccessMode="2",
        SqlCommand="SELECT code, label FROM dbo.staging",
    )
    src.conns["OleDbConnection"] = "Package.ConnectionManagers[Staging DB]"
    so = src.output("OLE DB Source Output")
    code = so.col("code", "wstr")
    label = so.col("label", "wstr")

    cp = f.comp("Copy Code", "Microsoft.CopyMap")
    ci = cp.input("Copy Column Input")
    ci.col(code)
    co = cp.output("Copy Column Output", sync=ci)
    copy = co.col("code_copy", "wstr", copyColumnId=b.ref(code))
    f.path(so, ci)

    cm = f.comp("Case Map", "Microsoft.CharacterMap")
    mi = cm.input("Character Map Input")
    mi.col(label, MapFlags="512")
    mo = cm.output("Character Map Output", sync=mi)
    lower = mo.col("label_lower", "wstr", MapFlags="256", InputColumnLineageId=b.ref(label))
    f.path(co, mi)

    lk = f.comp(
        "Region Lookup",
        "Microsoft.Lookup",
        SqlCommand="SELECT code, region FROM dbo.regions",
        NoMatchBehavior="1",
    )
    li = lk.input("Lookup Input")
    li.col(copy, JoinToReferenceColumn="code")
    lo = lk.output("Lookup Match Output", sync=li)
    region = lo.col("region", "wstr", CopyFromReferenceColumn="region")
    f.path(mo, li)

    js = f.comp(
        "Parse Payload",
        "KingswaySoft.IntegrationToolkit.ProductivityPack.JsonExtractComponent",
        DocumentDesigner='{"root": {"items": []}}',
    )
    ji = js.input("Input")
    jo = js.output("Output", sync=ji)
    jo.col("payload_id", "wstr")
    f.path(lo, ji)

    dest = f.comp(
        "Warehouse", "Microsoft.OLEDBDestination", AccessMode="3", OpenRowset="dbo.target"
    )
    di = dest.input("OLE DB Destination Input")
    di.col(lower, external="label_lc")
    di.col(region, external="region")
    f.path(jo, di)
    return f


def _per_file_flow() -> b.Flow:
    f = b.Flow("Per File")
    f.ref_id = "Package\\File Loop\\Per File"
    src = f.comp(
        "Rows",
        b.T_FF_SOURCE,
        SourceFilePath="C:\\In\\rows.csv",
        TextQualifier="Single-Quote ( ' )",
        TrimPadding="true",
    )
    so = src.output("Primary Output")
    so.col("contoso_ref", external="contoso_ref")
    d = f.comp("Accounts", b.T_DV_DEST, DestinationEntity="account", ActionType="1", BatchSize="10")
    d.conns["DynamicsCRM"] = "Project.ConnectionManagers[Contoso CRM]"
    di = d.input("Input")
    di.col(so.cols[0], external="new_contosoref")
    f.path(so, di)
    return f


def package_xml() -> str:
    pkg = b.Package("Breadth")
    pkg.cms.append(
        b._el(
            "DTS:ConnectionManager",
            {
                "DTS:refId": "Package.ConnectionManagers[Staging DB]",
                "DTS:CreationName": "OLEDB",
                "DTS:DTSID": "{00000000-0000-0000-0000-0000000000E1}",
                "DTS:ObjectName": "Staging DB",
            },
            b._el(
                "DTS:ObjectData",
                {},
                b._el(
                    "DTS:ConnectionManager",
                    {
                        "DTS:ConnectionString": "Data Source=sql01;Initial Catalog=staging;"
                        "Password=pw1;"
                    },
                ),
            ),
        )
    )
    pkg.vars.append(
        b._el(
            "DTS:Variable",
            {"DTS:Namespace": "User", "DTS:ObjectName": "vRun", "DTS:Expression": "1 + 0"},
            b._el("DTS:VariableValue", {"DTS:DataType": "3"}, "1"),
        )
    )
    sql = _exec(
        "Package\\Truncate Staging",
        "Truncate Staging",
        "Microsoft.ExecuteSQLTask",
        b._el(
            "DTS:ObjectData",
            {},
            b._el(
                "SQLTask:SqlTaskData",
                {
                    "SQLTask:Connection": "{00000000-0000-0000-0000-0000000000E1}",
                    "SQLTask:SqlStatementSource": "TRUNCATE TABLE dbo.staging",
                    "xmlns:SQLTask": "www.microsoft.com/sqlserver/dts/tasks/sqltask",
                },
            ),
        ),
    )
    seq = _exec(
        "Package\\Load Sequence",
        "Load Sequence",
        "STOCK:SEQUENCE",
        b._el("DTS:Executables", {}, _inner_flow().xml()),
    )
    loop = _exec(
        "Package\\File Loop",
        "File Loop",
        "STOCK:FOREACHLOOP",
        b._el(
            "DTS:ForEachEnumerator",
            {"DTS:CreationName": "Microsoft.ForEachFileEnumerator"},
            b._el(
                "DTS:ObjectData",
                {},
                b._el(
                    "ForEachFileEnumeratorProperties",
                    {},
                    b._el("FEFEProperty", {"Folder": "C:\\In"})
                    + b._el("FEFEProperty", {"FileSpec": "*.csv"}),
                ),
            ),
        )
        + b._el("DTS:Executables", {}, _per_file_flow().xml()),
    )
    pkg.execs += [sql, seq, loop]
    prec = b._el(
        "DTS:PrecedenceConstraint",
        {
            "DTS:refId": "Package.PrecedenceConstraints[C1]",
            "DTS:From": "Package\\Truncate Staging",
            "DTS:To": "Package\\Load Sequence",
            "DTS:LogicalAnd": "True",
            "DTS:ObjectName": "C1",
        },
    ) + b._el(
        "DTS:PrecedenceConstraint",
        {
            "DTS:refId": "Package.PrecedenceConstraints[C2]",
            "DTS:From": "Package\\Load Sequence",
            "DTS:To": "Package\\File Loop",
            "DTS:LogicalAnd": "True",
            "DTS:ObjectName": "C2",
            "DTS:EvalOp": "3",
            "DTS:Expression": "@[User::vRun] == 1",
        },
    )
    text = pkg.xml().replace(
        "<DTS:PrecedenceConstraints />",
        f"<DTS:PrecedenceConstraints>{prec}</DTS:PrecedenceConstraints>",
    )
    params = b._el(
        "DTS:PackageParameters",
        {},
        b._el(
            "DTS:PackageParameter",
            {"DTS:ObjectName": "pLimit", "DTS:DataType": "3"},
            b._el("DTS:Property", {"DTS:Name": "ParameterValue"}, "25"),
        ),
    )
    text = text.replace("<DTS:Variables>", params + "<DTS:Variables>", 1)
    note = "TODO (check) Inner Flow: confirm the warehouse mapping\nOriginal: line one\nline two"
    layout = (
        '<?xml version="1.0"?><Objects Version="8"><TaskHost design-time-name='
        + quoteattr("Package\\Load Sequence\\Inner Flow")
        + "><LayoutInfo><GraphLayout><AnnotationLayout Text="
        + quoteattr(note)
        + ' ParentId="Package\\Load Sequence\\Inner Flow" Id="n1" /></GraphLayout></LayoutInfo>'
        "</TaskHost></Objects>"
    )
    dtp = f"<DTS:DesignTimeProperties><![CDATA[{layout}]]></DTS:DesignTimeProperties>"
    end = text.rfind("</DTS:Executable>")
    return text[:end] + dtp + text[end:]


PARAMS = """<?xml version="1.0"?>
<SSIS:Parameters xmlns:SSIS="www.microsoft.com/SqlServer/SSIS">
  <SSIS:Parameter SSIS:Name="pRegion">
    <SSIS:Properties>
      <SSIS:Property SSIS:Name="Value">EMEA</SSIS:Property>
      <SSIS:Property SSIS:Name="DataType">18</SSIS:Property>
    </SSIS:Properties>
  </SSIS:Parameter>
</SSIS:Parameters>
"""

SECRET = "ClientSecret=abc123"
URL = "https://contoso.crm.dynamics.com"
CONMGR = f"""<?xml version="1.0"?>
<DTS:ConnectionManager xmlns:DTS="www.microsoft.com/SqlServer/Dts" DTS:ObjectName="Contoso CRM"
  DTS:DTSID="{CM_DTSID}" DTS:CreationName="DynamicsCRM">
  <DTS:ObjectData>
    <CrmConnectionManager
      ConnectionString="AuthenticationType=OAuth;ServerUrl={URL};{SECRET}" />
  </DTS:ObjectData>
</DTS:ConnectionManager>
"""


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    d = tmp_path / "proj"
    d.mkdir()
    (d / "Breadth.dtsx").write_text(package_xml(), encoding="utf-8")
    (d / "Project.params").write_text(PARAMS, encoding="utf-8")
    (d / "Contoso CRM.conmgr").write_text(CONMGR, encoding="utf-8")
    return d


@pytest.fixture
def result(folder: Path, tmp_path: Path):
    return import_ssis(folder, tmp_path / "out")


def job(result, name: str):
    flow = next(f for f in result.flows if f.executable.name == name)
    return flow, load_job(flow.file)


def test_project_connections_and_parameters(folder):
    project = load_project(folder)
    pkg = project.packages[0]
    assert [p.name for p in project.parameters] == ["pRegion"]
    assert [p.name for p in pkg.parameters] == ["pLimit"]
    cm = pkg.connection("Project.ConnectionManagers[Contoso CRM]")
    assert cm is not None and cm.url == "https://contoso.crm.dynamics.com"
    assert pkg.connection(f"{CM_DTSID}:external") is cm
    assert "abc123" not in repr(project)


def test_execute_sql_task_becomes_todo(result):
    _, j = job(result, "Inner Flow")
    sql = [t for t in j.todo if t.kind == "execute_sql"]
    assert len(sql) == 1
    assert sql[0].original == "TRUNCATE TABLE dbo.staging"
    assert "Staging DB" in sql[0].reason and "before" in sql[0].reason
    task = next(t for t in result.tasks if t.executable.name == "Truncate Staging")
    assert task.handled_as == "TODO in inner-flow"


def test_containers_order_and_loop_todo(result):
    _, per_file = job(result, "Per File")
    assert per_file.after == ["inner-flow"]
    loop = [t for t in per_file.todo if t.kind == "foreachloop"]
    assert loop and "Folder=C:\\In" in (loop[0].original or "")
    assert "FileSpec=*.csv" in (loop[0].original or "")
    cond = [t for t in per_file.todo if t.kind == "precedence"]
    assert cond and cond[0].original == "@[User::vRun] == 1"
    kinds = {t.executable.name: t.handled_as for t in result.tasks}
    assert kinds["Load Sequence"] == "container (sequence)"


def test_more_components(result):
    flow, j = job(result, "Inner Flow")
    status = {c.name: c.status for c in flow.components}
    assert status["Copy Code"] == "converted"
    assert status["Case Map"] == "converted"
    assert status["Staging Rows"] == "todo"
    assert status["Region Lookup"] == "todo"
    assert status["Warehouse"] == "todo"
    assert status["Parse Payload"] == "todo"
    copy = next(s for s in j.steps if s.name == "copy_code")
    assert '"code" AS "code_copy"' in copy.sql
    case = next(s for s in j.steps if s.name == "case_map")
    assert 'upper("label") AS "label"' in case.sql and 'lower("label") AS "label_lower"' in case.sql
    todo = {t.component: t for t in j.todo}
    assert todo["Staging Rows"].original == "SELECT code, label FROM dbo.staging"
    assert "Staging DB" in todo["Staging Rows"].reason
    assert todo["Region Lookup"].original == "SELECT code, region FROM dbo.regions"
    assert "code_copy = code" in todo["Region Lookup"].reason
    assert "table dbo.target" in todo["Warehouse"].reason
    assert "label_lower -> label_lc" in todo["Warehouse"].reason
    assert json.loads(todo["Parse Payload"].original)["DocumentDesigner"]
    assert j.problems() == []


def test_annotation_todos(result):
    _, j = job(result, "Inner Flow")
    note = next(t for t in j.todo if t.kind == "check")
    assert note.component == "Inner Flow"
    assert note.reason == "confirm the warehouse mapping"
    assert note.original == "line one\nline two"


def test_flat_file_options_and_project_connection(result):
    flow, j = job(result, "Per File")
    src = j.sources["rows"]
    assert src.quote == "'" and src.trim is True
    assert "Contoso CRM" in flow.connections


def test_variables_and_parameters_become_vars(tmp_path):
    f = b.Flow("Vars")
    src = f.comp(
        "Src", b.T_DV_SOURCE, SourceType="1", FetchXML="<fetch><entity name='account' /></fetch>"
    )
    so = src.output("Primary Output")
    so.col("name", external="name")
    d = f.comp("D", b.T_DERIVED)
    di = d.input("Primary Input")
    do = d.output("Default Output", sync=di)
    do.col("tag", Expression="@[$Project::pRegion]")
    do.col("limit", Expression="@[$Package::pLimitText]")
    do.col("n", "i4", Expression="@[User::vCount] + 1")
    f.path(so, di)
    pkg = b.Package("Vars")
    pkg.vars.append(
        b._el(
            "DTS:Variable",
            {"DTS:Namespace": "User", "DTS:ObjectName": "vCount"},
            b._el("DTS:VariableValue", {"DTS:DataType": "3"}, "7"),
        )
    )
    pkg.add(f)
    text = pkg.xml()
    params = b._el(
        "DTS:PackageParameters",
        {},
        b._el(
            "DTS:PackageParameter",
            {"DTS:ObjectName": "pLimitText", "DTS:DataType": "8"},
            b._el("DTS:Property", {"DTS:Name": "ParameterValue"}, "x"),
        ),
    )
    text = text.replace("<DTS:Variables>", params + "<DTS:Variables>", 1)
    d = tmp_path / "v"
    d.mkdir()
    (d / "Vars.dtsx").write_text(text, encoding="utf-8")
    (d / "Project.params").write_text(PARAMS, encoding="utf-8")
    r = import_ssis(d, tmp_path / "out")
    assert r.flows[0].job.vars == {"pRegion": "EMEA", "pLimitText": "x", "vCount": 7}


def _exec_package_task(name: str, package: str) -> str:
    data = b._el(
        "ExecutePackageTask",
        {},
        "<UseProjectReference>True</UseProjectReference>"
        f"<PackageName>{escape(package)}</PackageName>",
    )
    return _exec(
        f"Package\\{name}", name, "Microsoft.ExecutePackageTask", b._el("DTS:ObjectData", {}, data)
    )


def test_execute_package_tasks_order_jobs(tmp_path):
    d = tmp_path / "multi"
    d.mkdir()
    for name in ("First", "Second"):
        f = b.Flow(f"{name} Flow")
        src = f.comp(
            "Src",
            b.T_DV_SOURCE,
            SourceType="1",
            FetchXML="<fetch><entity name='account' /></fetch>",
        )
        src.output("Primary Output").col("name", external="name")
        pkg = b.Package(name)
        pkg.add(f)
        (d / f"{name}.dtsx").write_text(pkg.xml(), encoding="utf-8")
    main = b.Package("Main")
    main.execs += [
        _exec_package_task("Run First", "First.dtsx"),
        _exec_package_task("Run Second", "Second.dtsx"),
    ]
    main.precedence("Package\\Run First", "Package\\Run Second")
    (d / "Main.dtsx").write_text(main.xml(), encoding="utf-8")
    r = import_ssis(d, tmp_path / "out")
    jobs = {f.job.job: f.job for f in r.flows}
    assert jobs["second-flow"].after == ["first-flow"]
    assert jobs["first-flow"].after == []
    handled = {t.executable.name: t.handled_as for t in r.tasks}
    assert handled["Run First"] == "runs package First.dtsx (job order)"
