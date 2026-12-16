from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import load_workbook
from sim import simulate
from ssis_fixtures import SECRET, build_package

from d365tool.importers.ssis import SsisParseError, import_ssis, load_project
from d365tool.jobs import (
    CsvSource,
    DataverseDestination,
    DataverseSource,
    FileDestination,
    load_job,
)


@pytest.fixture
def result(package_path: Path, tmp_path: Path):
    return import_ssis(package_path, tmp_path / "out")


def job_of(result, name: str):
    flow = next(f for f in result.flows if f.executable.name == name)
    return flow, load_job(flow.file)


def dest(job, description: str):
    return next(d for d in job.destinations if d.description == description)


def test_inventory(package_path):
    project = load_project(package_path)
    pkg = project.packages[0]
    assert [e.name for e in pkg.data_flows()] == ["Load Prices", "Export Billing", "Residential"]
    crm = pkg.connection("Test CRM")
    assert crm.url == "https://example.crm.dynamics.com"
    assert "Password" in crm.keys
    assert SECRET not in repr(crm)
    assert [v.name for v in pkg.variables] == ["vBatch", "vUnused"]


def test_every_job_is_valid_and_round_trips(result):
    assert len(result.flows) == 3
    for f in result.flows:
        assert f.problems == []
        job = load_job(f.file)
        assert job == f.job
        assert job.profile == "<set me>"


def test_no_secrets_written(result, tmp_path):
    out = tmp_path / "out"
    for p in out.rglob("*"):
        if p.is_file() and p.suffix in (".yaml", ".md", ".cs"):
            assert SECRET not in p.read_text()
    text = (out / "load-prices.yaml").read_text()
    assert "# Connection 'Test CRM': URL https://example.crm.dynamics.com" in text


def test_flat_file_source_and_split(result):
    _, job = job_of(result, "Load Prices")
    src = job.sources["prices_csv"]
    assert isinstance(src, CsvSource)
    assert (src.path, src.encoding, src.columns[0]) == ("files/prices.csv", "cp1252", "Issue")
    split = next(s for s in job.steps if s.name == "split")
    assert split.transform.type == "conditional_split"
    assert [(o.name, o.condition) for o in split.transform.outputs] == [
        ("pricelist", '[Issue] == "Incorrect price list"'),
        ("price", '[Issue] == "Incorrect price"'),
    ]
    assert split.outputs() == ["split", "split__pricelist", "split__price", "split__default"]
    setpl = next(s for s in job.steps if s.name == "set_pl")
    assert setpl.transform.type == "derived_column"
    assert (setpl.transform.input, setpl.transform.columns) == (
        "split__pricelist",
        {"PL": '"pl-0001"'},
    )


def test_dataverse_destination_settings(result):
    _, job = job_of(result, "Load Prices")
    d = dest(job, "Contact Update")
    assert isinstance(d, DataverseDestination)
    assert (d.entity, d.action, d.from_) == ("contact", "upsert", "set_pl")
    assert d.match.alternate_key == "new_billingid"
    assert d.match.key_name == "new_billingid_contact"
    assert d.columns == {"new_billingid": "customer_bk", "defaultpricelevelid": "PL"}
    o = d.options
    assert (o.batch_size, o.concurrency, o.ignore_unchanged, o.ignore_nulls) == (
        10,
        16,
        True,
        False,
    )
    assert [b.value for b in o.bypass] == ["custom_sync", "power_automate"]
    assert (o.disable_plugins, o.disable_workflows, o.disable_auditing) == (True, False, True)
    assert o.strip_invalid_chars is True
    assert not any("RemoveInvalidCharacters" in n for n in d.notes)
    assert d.errors.mode == "redirect"
    assert d.name == "contact_update"
    log = dest(job, "Error Log")
    assert isinstance(log, FileDestination)
    assert (log.type, log.from_, log.mode, log.sheet) == (
        "xlsx",
        "contact_update_errors",
        "append",
        "Sheet1",
    )
    assert log.columns == {"Error": "ErrorMessage", "Customer": "customer_bk"}
    assert dest(job, "Update New").errors.mode == "ignore"
    create = dest(job, "Create Line")
    assert (create.action, create.match.primary_key) == ("create", None)
    assert create.output.record_id == "SavedRecordId"


def test_lookup_becomes_source_and_left_join(result):
    _, job = job_of(result, "Load Prices")
    data = job.sources["line_lookup_data"]
    assert isinstance(data, DataverseSource)
    assert '<entity name="new_subscriptionline">' in data.fetchxml
    assert data.key_filter.attribute == "new_subscriptionlineid"
    assert data.key_filter.from_ == "split__price"
    step = next(s for s in job.steps if s.name == "line_lookup")
    assert "LEFT JOIN line_lookup_data r" in step.sql
    assert 'lower(r."new_subscriptionlineid") = lower(u."line_id")' in step.sql
    coupon = next(s for s in job.steps if s.name == "coupon_lookup")
    assert 'u."SavedRecordId" AS "Create Line.SavedRecordId"' in coupon.sql
    assert job.sources["coupon_lookup_data"].key_filter.from_ == "create_line"
    upd = dest(job, "Coupon Update")
    assert upd.from_ == "coupon_lookup" and "Cstatecode" in upd.when
    assert upd.columns["new_subscriptionline"] == "Create Line.SavedRecordId"


def test_untranslated_expression_becomes_todo(result):
    flow, job = job_of(result, "Load Prices")
    todo = next(t for t in job.todo if t.component == "Calc")
    assert todo.kind == "expression" and todo.original == "CODEPOINT([cb])"
    assert job.vars == {"vBatch": "B1"}
    assert next(c for c in flow.components if c.name == "Calc").status == "partial"


def test_load_prices_runs_end_to_end_in_sqlite(result):
    _, job = job_of(result, "Load Prices")
    line = "6C1F0B6A-0000-4000-8000-000000000001"
    con, written = simulate(
        job,
        {
            "prices_csv": [
                {
                    "Issue": "Incorrect price list",
                    "customer_bk": "C1",
                    "line_id": None,
                    "expected_value": None,
                },
                {
                    "Issue": "Incorrect price",
                    "customer_bk": "C2",
                    "line_id": line,
                    "expected_value": "1.5",
                },
                {"Issue": "Other", "customer_bk": "C3", "line_id": None, "expected_value": None},
            ],
            "line_lookup_data": [
                {
                    "new_subscriptionlineid": line.lower(),
                    "new_quantity": 3,
                    "new_billingid": "og-12-345",
                },
            ],
            "coupon_lookup_data": [
                {"new_subscriptionline": line.lower(), "new_couponid": "cp1", "statecode": 1},
                {"new_subscriptionline": line.lower(), "new_couponid": "cp2", "statecode": 0},
            ],
        },
    )
    by_desc = {job.destinations[i].description: rows for i, rows in written}
    assert by_desc["Contact Update"] == [{"new_billingid": "C1", "defaultpricelevelid": "pl-0001"}]
    assert by_desc["Create Line"] == [{"new_quantity": 3, "new_billingid": "shop-x-345"}]
    calc = dict(con.execute("SELECT * FROM calc").fetchone())
    assert calc["SubTotal"] == 4.5
    assert calc["Batch"] == "B1"
    assert [r["new_couponid"] for r in by_desc["Coupon Update"]] == ["cp1"]
    created = con.execute('SELECT "SavedRecordId" FROM create_line').fetchone()[0]
    assert by_desc["Coupon Update"][0]["new_subscriptionline"] == created
    upd = by_desc["Update New"][0]
    assert upd["new_subscriptionlineguid"] == created.upper()


def test_script_component_becomes_runnable_csharp_step(result, tmp_path):
    flow, job = job_of(result, "Export Billing")
    assert job.enabled is False
    assert not [t for t in job.todo if t.kind == "script"]
    step = next(s for s in job.steps if s.name == "generate_csv")
    spec = step.script
    assert spec.language == "csharp" and spec.output == "none"
    assert spec.file == "scripts/export-billing__generate-csv.cs"
    assert spec.inputs == ["generate_csv_input"]
    assert spec.path_map == {"C:\\Out\\": "files"}
    assert spec.column_types == {"Price": "decimal"}
    assert spec.var_types == {"vBatch": "string"} and job.vars["vBatch"] == "B1"
    assert not step.todo
    code = (tmp_path / "out" / spec.file).read_text()
    assert "Input0_ProcessInputRow" in code and "generated" not in code
    step = next(s for s in job.steps if s.name == "generate_csv_input")
    assert '"con.new_billingid" AS "CustomerID"' in step.sql
    assert '"IncUnit" AS "Price"' in step.sql
    assert not step.todo
    src = job.sources["active_lines"]
    assert "\r" not in src.fetchxml and "   \n" not in src.fetchxml
    assert 'alias="prod"' in src.fetchxml
    unit = next(s for s in job.steps if s.name == "unit_price")
    assert "\"prod.name\" IN ('2L Cream', '1L Cream')" in unit.sql
    con, _ = simulate(
        job,
        {
            "active_lines": [
                {"new_unitprice": 1.21, "prod.name": "Eggs", "con.new_billingid": "c"},
                {"new_unitprice": 1.21, "prod.name": "1L Cream", "con.new_billingid": "c"},
                {"new_unitprice": 1.21, "prod.name": "Milk", "con.new_billingid": "c"},
            ]
        },
    )
    assert [r[0] for r in con.execute('SELECT "Price" FROM generate_csv_input')] == [
        1.28,
        1.21,
        1.27,
    ]


def test_control_flow_post_actions_and_after(result):
    _, load = job_of(result, "Load Prices")
    _, export = job_of(result, "Export Billing")
    assert load.after == ["export-billing"]
    assert len(export.post) == 1
    action = export.post[0]
    assert (action.action, action.from_, action.to, action.overwrite) == (
        "rename",
        "files/cb.csv.partial",
        "files/cb.csv",
        True,
    )
    task = next(t for t in result.tasks if t.executable.name == "Publish CSV")
    assert task.handled_as == "post action of job export-billing"


def test_sort_aggregate_merge_join(result):
    flow, job = job_of(result, "Residential")
    steps = {s.name: s.sql for s in job.steps}
    agg = next(s for s in job.steps if s.name == "aggregate").transform
    assert agg.type == "aggregate" and agg.group_by == ["con.contactid"]
    assert [(a.name, a.function, a.column) for a in agg.aggregations] == [
        ("new_billingfrequency", "min", "new_billingfrequency"),
        ("lines", "count_all", None),
    ]
    # A sort that drops a column, or compares without case, has no transform form: SQL.
    assert steps["sort"].startswith('SELECT "con.contactid"')
    assert steps["sort_1"].startswith("SELECT DISTINCT")
    assert 'ORDER BY "con.contactid", "new_billingfrequency" COLLATE NOCASE DESC' in steps["sort_1"]
    assert "INNER JOIN sort r" in steps["merge_join"]
    assert 'l."con.contactid" IS r."con.contactid"' in steps["merge_join"]
    assert 'r."new_billingfrequency" AS "new_billingfrequency (1)"' in steps["merge_join"]
    csv = dest(job, "Residential CSV")
    assert (csv.type, csv.encoding, csv.columns) == (
        "csv",
        "utf-8-sig",
        {"subscription_id": "new_billingid"},
    )
    sampler = next(c for c in flow.components if c.name == "Sampler")
    assert sampler.status == "todo"
    con, written = simulate(
        job,
        {
            "subs": [
                {"con.contactid": "a", "new_billingfrequency": 1, "new_billingid": "s1"},
                {"con.contactid": "a", "new_billingfrequency": 2, "new_billingid": "s2"},
                {"con.contactid": "b", "new_billingfrequency": 3, "new_billingid": "s3"},
            ]
        },
    )
    rows = next(rows for i, rows in written if job.destinations[i].description == "Residential CSV")
    assert sorted(r["subscription_id"] for r in rows) == ["s1", "s3"]


def test_report_and_workbook(result):
    text = result.report.read_text()
    assert "# SSIS migration report: Mini" in text
    assert "## Gaps" in text and "Script Component (C#)" in text
    assert "| Publish CSV | FileSystemTask | yes | post action of job export-billing |" in text
    wb = load_workbook(result.workbook)
    assert wb.sheetnames == [
        "Packages",
        "DataFlows",
        "Components",
        "Mappings",
        "ControlFlow",
        "Gaps",
    ]
    comps = list(wb["Components"].iter_rows(values_only=True))
    assert comps[0] == ("Package", "Data flow", "Component", "Type", "Status", "Detail")
    assert len(comps) - 1 == sum(len(f.components) for f in result.flows)
    maps = list(wb["Mappings"].iter_rows(values_only=True))
    assert (
        "Mini.dtsx",
        "Load Prices",
        "Contact Update",
        "contact",
        "defaultpricelevelid",
        "PL",
        "column",
    ) in maps


def test_report_only_writes_no_jobs(package_path, tmp_path):
    r = import_ssis(package_path, tmp_path / "rep", report_only=True)
    assert r.report.exists() and r.workbook.exists()
    assert not list((tmp_path / "rep").glob("*.yaml"))
    assert all(f.file is None for f in r.flows)


SLNX = """<Solution>
  <Project Path="Proj/Proj.dtproj" Type="c9674dcb-5085-4a16-b785-4c70dd1589bd" />
</Solution>"""

DTPROJ = """<?xml version="1.0" encoding="utf-8"?>
<Project>
  <ProductVersion>17.0.1016.0</ProductVersion>
  <DeploymentModelSpecificContent><Manifest>
    <SSIS:Project xmlns:SSIS="www.microsoft.com/SqlServer/SSIS">
      <SSIS:Packages><SSIS:Package SSIS:Name="Mini.dtsx" SSIS:EntryPoint="1" /></SSIS:Packages>
    </SSIS:Project>
  </Manifest></DeploymentModelSpecificContent>
</Project>"""

PARAMS = """<?xml version="1.0"?>
<SSIS:Parameters xmlns:SSIS="www.microsoft.com/SqlServer/SSIS">
  <SSIS:Parameter SSIS:Name="Url">
    <SSIS:Properties>
      <SSIS:Property SSIS:Name="Sensitive">0</SSIS:Property>
      <SSIS:Property SSIS:Name="Value">https://x</SSIS:Property>
    </SSIS:Properties>
  </SSIS:Parameter>
  <SSIS:Parameter SSIS:Name="Secret">
    <SSIS:Properties>
      <SSIS:Property SSIS:Name="Sensitive">1</SSIS:Property>
      <SSIS:Property SSIS:Name="Value">hidden</SSIS:Property>
    </SSIS:Properties>
  </SSIS:Parameter>
</SSIS:Parameters>"""


@pytest.fixture
def solution(tmp_path: Path) -> Path:
    root = tmp_path / "sln"
    proj = root / "Proj"
    (proj / "bin" / "Development").mkdir(parents=True)
    (proj / "Mini.dtsx").write_text(build_package())
    (proj / "bin" / "Development" / "Copy.dtsx").write_text(build_package())
    (proj / "Proj.dtproj").write_text(DTPROJ)
    (proj / "Project.params").write_text(PARAMS)
    (root / "Proj.slnx").write_text(SLNX)
    return root


@pytest.mark.parametrize("target", ["Proj.slnx", "Proj/Proj.dtproj", "Proj/Mini.dtsx", "."])
def test_project_discovery(solution, target):
    project = load_project(solution / target)
    assert [p.path.name for p in project.packages] == ["Mini.dtsx"]


def test_project_parameters_skip_sensitive_values(solution):
    project = load_project(solution / "Proj.slnx")
    assert project.name == "Proj"
    assert project.product_version == "17.0.1016.0"
    params = {p.name: p for p in project.parameters}
    assert params["Url"].value == "https://x"
    assert params["Secret"].sensitive and params["Secret"].value is None


def test_folder_without_dtproj_ignores_bin(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "Old.dtsx").write_text(build_package())
    (tmp_path / "A.dtsx").write_text(build_package())
    assert [p.path.name for p in load_project(tmp_path).packages] == ["A.dtsx"]


@pytest.mark.parametrize(
    "name,content",
    [("x.txt", "hi"), ("bad.dtsx", "<not xml"), ("other.dtsx", "<Root/>")],
)
def test_bad_inputs(tmp_path, name, content):
    p = tmp_path / name
    p.write_text(content)
    with pytest.raises(SsisParseError):
        load_project(p)


def test_missing_path(tmp_path):
    with pytest.raises(SsisParseError):
        load_project(tmp_path / "nope.dtsx")
