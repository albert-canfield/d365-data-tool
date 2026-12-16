"""Flows (`flow:`) exported as SSIS control flow, and imported back."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

import pytest

from d365tool.exporters.ssis import ExportOptions, export_ssis, validate_package
from d365tool.exporters.ssis.control import NotMappable, expression_to_ssis
from d365tool.importers.ssis import import_ssis
from d365tool.jobs import load_job
from d365tool.jobs.flow_runner import load_flow
from d365tool.jobs.flow_validate import validate_flow

FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
D = "{www.microsoft.com/SqlServer/Dts}"

JOB = """
job: contoso-contacts
sources:
  contacts:
    type: dataverse
    fetchxml: <fetch><entity name="contact"><attribute name="fullname" /></entity></fetch>
    columns: [fullname]
"""

FLOW = """
flow: contoso-nightly
description: Nightly Contoso load
params:
  region: {type: str, default: EMEA}
vars:
  loaded: {type: int, default: 0}
  i: {type: int, default: 0}
  file: {type: str, default: ''}
  status: {type: str, default: ''}
  batches: {type: list, default: []}
tasks:
- name: prepare
  type: sequence
  tasks:
  - name: truncate
    type: sql
    connection: contoso_db
    query: TRUNCATE TABLE dbo.stage
  - name: count
    type: sql
    connection: contoso_db
    query: SELECT COUNT(*) FROM dbo.pending WHERE region = ?
    params: ['{region}']
    result: scalar
    result_var: loaded
  - name: batches
    type: sql
    connection: contoso_db
    query: SELECT id FROM dbo.batches
    result: rows
    result_var: batches
- name: retry
  type: for
  after: [{task: prepare, when: '@loaded > 0'}]
  init: {i: '0'}
  condition: '@i < 3'
  increment: {i: '@i + 1'}
  tasks:
  - name: ping
    type: process
    command: ping
    args: ['-n', '1', '{region}.contoso.com']
    stdout_var: status
- name: each
  type: foreach
  over: {files: ./inbox/*.csv}
  as: file
  tasks:
  - name: load
    type: job
    job: contacts.yaml
  - name: archive
    type: file
    action: move
    path: '{file}'
    to: ./archive/
    if_exists: overwrite
  on_finish:
  - name: bump
    type: set
    var: loaded
    expression: '@loaded + 1'
- name: regions
  type: foreach
  over: {items: [EMEA, APAC]}
  as: status
  tasks:
  - name: note
    type: set
    var: status
    value: 'region {region}'
- name: branch
  type: if
  condition: '@loaded >= 10'
  then:
  - name: big
    type: set
    var: status
    value: big
  else:
  - name: small
    type: set
    var: status
    value: small
- name: both
  type: parallel
  tasks:
  - name: copy_a
    type: file
    action: copy
    path: ./out/a.csv
    to: ./backup/
  - name: wait_a
    type: wait
    seconds: 5
- name: notify
  type: mail
  connection: contoso_smtp
  to: [ops@contoso.com, it@contoso.com]
  subject: 'Loaded {loaded} rows'
  body: '{status}'
  after: [{task: both, on: completion}]
- name: report_failure
  type: http
  url: https://hooks.contoso.com/fail
  after: [{task: prepare, on: failure}]
- name: cleanup
  type: set
  var: status
  value: done
  after: [notify, {task: report_failure}]
  after_mode: any
on_error:
- name: alert
  type: mail
  connection: contoso_smtp
  to: ops@contoso.com
  subject: Contoso load failed
  body: '{error_message}'
"""


@pytest.fixture
def exported(tmp_path: Path):
    src = tmp_path / "flows"
    src.mkdir()
    (src / "contacts.yaml").write_text(JOB, encoding="utf-8")
    (src / "nightly.flow.yaml").write_text(FLOW, encoding="utf-8")
    flow = load_flow(src / "nightly.flow.yaml")
    assert [f for f in validate_flow(flow, base_dir=src) if f.level == "error"] == []
    res = export_ssis(
        [load_job(src / "contacts.yaml")],
        tmp_path / "ssis",
        ExportOptions(project_name="Contoso Flows", created=FIXED),
        flows=[(flow, src / "nightly.flow.yaml")],
    )
    return res


def _root(res) -> ET.Element:
    return ET.parse(res.project_dir / "contoso-nightly.dtsx").getroot()


def _exec(el: ET.Element, ref: str) -> ET.Element:
    return next(e for e in el.iter(D + "Executable") if e.get(D + "refId") == ref)


def test_export_writes_a_valid_flow_package(exported):
    assert exported.problems == []
    names = [p.name for p in exported.packages]
    assert "contoso-nightly.dtsx" in names and "contoso-contacts.dtsx" in names
    assert validate_package(exported.project_dir / "contoso-nightly.dtsx") == []
    assert "contoso-nightly" in exported.flow_packages
    params = (exported.project_dir / "Project.params").read_text(encoding="utf-8")
    assert 'SSIS:Name="region"' in params
    report = exported.report.read_text(encoding="utf-8")
    assert "## Control flows" in report and "contoso-nightly.dtsx" in report


def test_containers_tasks_and_constraints(exported):
    root = _root(exported)
    loop = _exec(root, "Package\\retry")
    assert loop.get(D + "CreationName") == "STOCK:FORLOOP"
    assert loop.get(D + "InitExpression") == "@[User::i] = 0"
    assert loop.get(D + "EvalExpression") == "@[User::i] < 3"
    assert loop.get(D + "AssignExpression") == "@[User::i] = @[User::i] + 1"
    pcs = {pc.get(D + "To"): pc for pc in root.find(D + "PrecedenceConstraints")}
    retry = pcs["Package\\retry"]
    assert retry.get(D + "Expression") == "@[User::loaded] > 0"
    assert retry.get(D + "EvalOp") == "3"
    assert pcs["Package\\report_failure"].get(D + "Value") == "1"
    assert pcs["Package\\notify"].get(D + "Value") == "2"
    assert pcs["Package\\cleanup"].get(D + "LogicalAnd") == "False"
    each = _exec(root, "Package\\each")
    assert "ForEachFileEnumerator" in ET.tostring(each, encoding="unicode")
    load = _exec(root, "Package\\each\\load")
    assert load.find(f"{D}ObjectData/ExecutePackageTask/PackageName").text == (
        "contoso-contacts.dtsx"
    )
    handlers = root.find(D + "EventHandlers")
    assert [h.get(D + "EventName") for h in handlers] == ["OnError"]
    assert each.find(f"{D}EventHandlers/{D}EventHandler").get(D + "EventName") == "OnPostExecute"
    branch = _exec(root, "Package\\branch")
    exprs = sorted(pc.get(D + "Expression") for pc in branch.find(D + "PrecedenceConstraints"))
    assert exprs == ["!(@[User::loaded] >= 10)", "@[User::loaded] >= 10"]


def test_report_items_and_placeholders(exported):
    items = {i.construct: i for i in exported.items if i.job == "contoso-nightly"}
    assert items["prepare/count (sql)"].status == "exact"
    assert items["retry (for)"].status == "exact"
    assert items["each (foreach files)"].status == "exact"
    assert items["notify (mail)"].status == "exact"
    assert items["branch (if)"].status == "approximate"
    assert items["both/wait_a (wait)"].status == "placeholder"
    assert items["report_failure (http)"].status == "placeholder"
    root = _root(exported)
    wait = _exec(root, "Package\\both\\wait_a")
    assert wait.get(D + "Description").startswith("TODO")
    mail = _exec(root, "Package\\notify")
    subject = next(
        p for p in mail.findall(D + "PropertyExpression") if p.get(D + "Name") == "Subject"
    )
    assert subject.text == '"Loaded " + (DT_WSTR, 4000)@[User::loaded] + " rows"'


def test_round_trip_through_import(exported, tmp_path):
    back = import_ssis(exported.solution, tmp_path / "back", files_folder=".")
    c = next(x for x in back.control if x.package.path.name == "contoso-nightly.dtsx")
    assert c.errors == []
    flow = load_flow(c.file)
    by = {t.name: t for t in flow.tasks}
    assert flow.params["region"].default == "EMEA"
    assert flow.vars["loaded"].type == "int"
    prepare = by["prepare"]
    assert [t.type for t in prepare.tasks] == ["sql", "sql", "sql"]
    count = prepare.tasks[1]
    assert (count.result, count.result_var, count.params) == ("scalar", "loaded", ["{region}"])
    assert (prepare.tasks[2].result, prepare.tasks[2].result_var) == ("rows", "batches")
    retry = by["retry"]
    assert (retry.type, retry.condition, retry.init, retry.increment) == (
        "for",
        "@i < 3",
        {"i": "0"},
        {"i": "@i + 1"},
    )
    assert retry.after[0].when == "@loaded > 0"
    ping = retry.tasks[0]
    assert ping.args == ["-n", "1", "{region}.contoso.com"]
    each = by["each"]
    assert (each.type, each.over.files, each.as_) == ("foreach", "./inbox/*.csv", "file")
    load, archive = each.tasks
    assert load.type == "job" and load.job.endswith("contoso-contacts.yaml")
    assert (archive.action, archive.path, archive.to) == ("move", "{file}", "./archive/")
    assert each.on_finish[0].expression == "@loaded + 1"
    assert by["regions"].over.items == ["EMEA", "APAC"]
    assert by["regions"].tasks[0].expression == '"region " + @region'
    notify = by["notify"]
    assert notify.to == ["ops@contoso.com", "it@contoso.com"]
    assert notify.subject == "Loaded {loaded} rows" and notify.body == "{status}"
    assert by["cleanup"].after_mode == "any"
    assert by["report_failure"].type == "sequence" and by["report_failure"].todo
    assert flow.on_error[0].body == "{error_message}"


def test_expression_to_ssis():
    def ref(n: str) -> str:
        known = {"a": "@[User::a]", "b": "@[$Project::b]"}
        if n not in known:
            raise NotMappable(n)
        return known[n]

    assert expression_to_ssis("@a > 0 AND @b = 'x'", ref) == (
        '@[User::a] > 0 && @[$Project::b] == "x"'
    )
    assert expression_to_ssis("UPPER(@b) <> 'X' OR NOT (@a < 1)", ref) == (
        'UPPER(@[$Project::b]) != "X" || !(@[User::a] < 1)'
    )
    with pytest.raises(NotMappable):
        expression_to_ssis("IIF(@a > 1, 1, 0)", ref)
    with pytest.raises(NotMappable):
        expression_to_ssis("@c + 1", ref)


def test_flows_are_optional(tmp_path):
    res = export_ssis([load_job(JOB)], tmp_path / "ssis", ExportOptions(created=FIXED))
    assert res.flow_packages == {} and res.problems == []
