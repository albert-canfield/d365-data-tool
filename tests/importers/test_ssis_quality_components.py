"""SSIS Slowly Changing Dimension and Data Profiling Task become scd and profile steps."""

from __future__ import annotations

from pathlib import Path
from xml.sax.saxutils import quoteattr

import dtsx_builder as b
from sim import simulate

from d365tool.importers.ssis import import_ssis
from d365tool.importers.ssis.gaps import gap_for


def scd_package() -> str:
    pkg = b.Package("Dimensions")
    pkg.cm("Warehouse", "OLEDB", "{00000000-0000-0000-0000-0000000000D1}", "Data Source=dw01")
    f = b.Flow("Customer Dimension")
    src = f.comp(
        "Customers",
        b.T_FF_SOURCE,
        SourceFilePath="C:\\Data\\customers.csv",
        FirstRowHasHeader="true",
    )
    so = src.output("Primary Output")
    number = so.col("number", "wstr", external="number")
    name = so.col("name", "wstr", external="name")
    city = so.col("city", "wstr", external="city")
    seg = so.col("segment", "wstr", external="segment")
    scd = f.comp(
        "Customer SCD",
        "Microsoft.SCD",
        SqlCommand="SELECT * FROM [dbo].[DimCustomer]",
        CurrentRowWhere="[IsCurrent] = 1",
        FailOnFixedAttributeChange="false",
        UpdateChangingAttributeHistory="true",
        EnableInferredMember="true",
        InferredMemberIndicator="IsInferred",
    )
    scd.conns["OleDbConnection"] = "Package.ConnectionManagers[Warehouse]"
    si = scd.input("Slowly Changing Dimension Input")
    si.col(number, ColumnType="1")
    si.col(name, ColumnType="2")
    si.col(city, ColumnType="3")
    si.col(seg, ColumnType="4")
    new = scd.output("New Output", sync=si)
    hist = scd.output("Historical Attribute Inserts Output", sync=si)
    scd.output("Unchanged Output", sync=si)
    f.path(so, si)
    for label, out in (("NewRows", new), ("Versions", hist)):
        d = f.comp(
            label,
            b.T_FF_DEST,
            DestinationFilePath=f"C:\\Out\\{label}.csv",
            FirstRowHasHeader="true",
        )
        di = d.input("Primary Input")
        for c in (number, name, city):
            di.col(c, external=c.name)
        f.path(out, di)
    pkg.add(f)
    return pkg.xml()


PROFILE_XML = """<?xml version="1.0" encoding="utf-16"?>
<DataProfile xmlns="http://schemas.microsoft.com/sqlserver/2008/DataDebugger/">
  <DataSources>
    <DtsDataSource ID="{00000000-0000-0000-0000-0000000000E1}" Name="Sales DB" />
  </DataSources>
  <DataProfileInput>
    <ProfileMode>Exact</ProfileMode>
    <Timeout>0</Timeout>
    <Requests>
      <ColumnNullRatioProfileRequest ID="NullRatioReq">
        <DataSourceID>{00000000-0000-0000-0000-0000000000E1}</DataSourceID>
        <Table Schema="dbo" Table="Customer" />
        <Column IsWildCard="true" />
      </ColumnNullRatioProfileRequest>
      <CandidateKeyProfileRequest ID="KeyReq">
        <DataSourceID>{00000000-0000-0000-0000-0000000000E1}</DataSourceID>
        <Table Schema="dbo" Table="Customer" />
        <KeyColumns><Column IsWildCard="true" /></KeyColumns>
        <KeyStrengthThreshold>0.98</KeyStrengthThreshold>
      </CandidateKeyProfileRequest>
      <ValueInclusionProfileRequest ID="IncReq">
        <DataSourceID>{00000000-0000-0000-0000-0000000000E1}</DataSourceID>
        <SubsetTable Schema="dbo" Table="Orders" />
      </ValueInclusionProfileRequest>
    </Requests>
  </DataProfileInput>
</DataProfile>"""


def profiling_package() -> str:
    pkg = b.Package("Quality")
    pkg.cm(
        "Sales DB",
        "ADO.NET:System.Data.SqlClient.SqlConnection",
        "{00000000-0000-0000-0000-0000000000E1}",
        "Data Source=sql01;Initial Catalog=Sales",
    )
    pkg.file_cm(
        "Profile Output", "C:\\Profiles\\customer.xml", "{00000000-0000-0000-0000-0000000000E2}"
    )
    data = (
        f'<DataProfilingTaskData ProfileInputXml={quoteattr(PROFILE_XML)} DestinationType="0" '
        'Destination="{00000000-0000-0000-0000-0000000000E2}" OverwriteDestination="True" />'
    )
    pkg.add_exec(b.Exec("Profile Customers", "Microsoft.DataProfilingTask", data))
    return pkg.xml()


def _import(tmp_path: Path, name: str, xml: str):
    p = tmp_path / "src" / f"{name}.dtsx"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(xml, encoding="utf-8")
    return import_ssis(p, tmp_path / "jobs")


def test_slowly_changing_dimension(tmp_path):
    res = _import(tmp_path, "Dimensions", scd_package())
    (flow,) = res.flows
    assert flow.problems == []
    job = flow.job
    st = {s.name: s for s in job.steps}
    t = st["customer_scd"].transform
    assert (t.type, t.input, t.keys) == ("scd", "customers", ["number"])
    assert t.columns == {"name": "changing", "city": "historical", "segment": "fixed"}
    assert (t.current_column, t.current_value, t.fixed_change) == ("IsCurrent", 1, "error")
    assert (t.update_all_history, t.inferred_member, t.inferred_column) == (
        True,
        True,
        "IsInferred",
    )
    dim = st[t.dimension]
    assert t.dimension == "dbo_dimcustomer" and "WHERE 0" in dim.sql
    assert dim.todo and "Warehouse" in dim.todo[0]
    froms = sorted(d.from_ for d in job.destinations)
    assert froms == ["customer_scd__new", "customer_scd__type2"]
    comp = next(c for c in flow.components if c.kind == "scd")
    assert comp.status == "partial"
    assert gap_for("scd").status == "partial"
    con, written = simulate(
        job, {"customers": [{"number": "C1", "name": "Contoso", "city": "Leeds", "segment": "R"}]}
    )
    new = next(rows for i, rows in written if job.destinations[i].from_ == "customer_scd__new")
    assert [r["number"] for r in new] == ["C1"]


def test_data_profiling_task(tmp_path):
    res = _import(tmp_path, "Quality", profiling_package())
    (flow,) = res.flows
    job = flow.job
    src = job.sources["customer"]
    assert (src.type, src.connection, src.query) == (
        "sqlserver",
        "sales_db",
        "SELECT * FROM [dbo].[Customer]",
    )
    (step,) = job.steps
    t = step.transform
    assert (t.type, t.input, t.key_threshold, t.dependencies) == (
        "profile",
        "customer",
        0.98,
        False,
    )
    assert t.file == "./out/customer.json"
    reasons = " ".join(x.reason for x in job.todo)
    assert "ValueInclusionProfileRequest" in reasons and "sales_db" in reasons
    flow_text = res.control_flows[0].read_text(encoding="utf-8")
    assert "type: job" in flow_text and f"{job.job}.yaml" in flow_text


def test_data_profiling_task_designer_shape(tmp_path):
    xml = PROFILE_XML.replace(
        '<Column IsWildCard="true" />', '<Column IsWildCard="false" ColumnName="Email" />'
    )
    pkg = b.Package("Quality")
    pkg.cm(
        "Sales DB",
        "ADO.NET:System.Data.SqlClient.SqlConnection",
        "{00000000-0000-0000-0000-0000000000E1}",
        "Data Source=sql01;Initial Catalog=Sales",
    )
    pkg.file_cm(
        "Profile.xml", "C:\\Profiles\\customer.xml", "{00000000-0000-0000-0000-0000000000E2}"
    )
    data = (
        '<DataProfilingTaskData Destination="Profile.xml" OverwriteDestination="True">'
        f"<ProfileInput>{xml.replace('&', '&amp;').replace('<', '&lt;')}</ProfileInput>"
        "</DataProfilingTaskData>"
    )
    pkg.add_exec(b.Exec("Profile Customers", "Microsoft.DataProfilingTask", data))
    res = _import(tmp_path, "Quality2", pkg.xml())
    (flow,) = res.flows
    src = flow.job.sources["customer"]
    assert src.query == "SELECT [Email] FROM [dbo].[Customer]"
    (step,) = flow.job.steps
    assert step.transform.file == "./out/customer.json"
