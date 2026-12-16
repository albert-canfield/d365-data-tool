"""Exported project files: structure, settings, expressions, validation."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlglot
from export_jobs import jobs

from d365tool.exporters.ssis import ExportOptions, export_ssis, validate_dtproj, validate_package
from d365tool.exporters.ssis.expressions import ColRef, NotMappable, to_ssis
from d365tool.exporters.ssis.normalize import canonical_sql
from d365tool.importers.ssis.expressions import ANY, NUM, STR, translate

DTS = "{www.microsoft.com/SqlServer/Dts}"
FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def export(tmp: Path, **kw):
    opts = ExportOptions(project_name="Contoso Export", created=FIXED, **kw)
    return export_ssis(jobs(), tmp / "out", opts)


def test_project_layout(tmp_path):
    r = export(tmp_path)
    proj = tmp_path / "out" / "Contoso Export"
    names = sorted(p.name for p in proj.iterdir())
    assert names == [
        "Contoso Export.database",
        "Contoso Export.dtproj",
        "Dataverse.conmgr",
        "Main.dtsx",
        "Project.params",
        "contoso-accounts.dtsx",
        "contoso-followup.dtsx",
    ]
    assert (tmp_path / "out" / "Contoso Export.slnx").exists()
    assert r.report and r.report.name == "export-report.md"
    assert r.problems == []
    slnx = (tmp_path / "out" / "Contoso Export.slnx").read_text()
    assert 'Path="Contoso Export/Contoso Export.dtproj"' in slnx


def test_single_package(tmp_path):
    r = export(tmp_path, single_package=True)
    assert [p.name for p in r.packages] == ["Contoso Export.dtsx"]
    root = ET.parse(r.packages[0]).getroot()
    tasks = {
        e.get(DTS + "ObjectName"): e.get(DTS + "ExecutableType")
        for e in root.find(DTS + "Executables")
    }
    assert tasks["contoso-accounts"] == tasks["contoso-followup"] == "Microsoft.Pipeline"
    assert tasks["Rename file 1"] == "Microsoft.FileSystemTask"
    pcs = root.find(DTS + "PrecedenceConstraints")
    pairs = {(pc.get(DTS + "From"), pc.get(DTS + "To")) for pc in pcs}
    assert ("Package\\contoso-accounts", "Package\\contoso-followup") in pairs


def test_no_secrets_and_protection_level(tmp_path):
    r = export(tmp_path, url="https://contoso.crm.dynamics.com", client_id="11111111-2222")
    cm = (r.project_dir / "Dataverse.conmgr").read_text()
    assert "ServerUrl=https://contoso.crm.dynamics.com" in cm
    assert "ClientAppId=11111111-2222" in cm
    assert not re.search(r"(Secret|Password)=[^;\"]", cm)
    assert 'SSIS:ProtectionLevel="DontSaveSensitive"' in r.dtproj.read_text(encoding="utf-8-sig")
    for p in r.packages:
        assert ET.parse(p).getroot().get(DTS + "ProtectionLevel") == "0"


def test_params_keep_types(tmp_path):
    r = export(tmp_path)
    root = ET.parse(r.project_dir / "Project.params").getroot()
    ssis = "{www.microsoft.com/SqlServer/SSIS}"
    got = {}
    for p in root:
        props = {x.get(ssis + "Name"): x.text for x in p.iter(ssis + "Property")}
        got[p.get(ssis + "Name")] = (props["Value"], props["DataType"])
    assert got == {"region": ("EMEA", "18"), "threshold": ("100", "11")}


def test_components_and_settings(tmp_path):
    r = export(tmp_path)
    text = (r.project_dir / "contoso-accounts.dtsx").read_text()
    for marker in (
        "KingswaySoft.IntegrationToolkit.DynamicsCrm.DataverseSourceComponent",
        "KingswaySoft.IntegrationToolkit.DynamicsCrm.DataverseDestinationComponent",
        "KingswaySoft.IntegrationToolkit.PremiumFilePack.Shared.PremiumFlatFileSourceComponent",
        "KingswaySoft.IntegrationToolkit.ProductivityPack.ExcelSourceComponent",
        'componentClassID="Microsoft.DerivedColumn"',
        'componentClassID="Microsoft.ConditionalSplit"',
        'componentClassID="Microsoft.Aggregate"',
        'componentClassID="Microsoft.Sort"',
        'componentClassID="Microsoft.MergeJoin"',
        'componentClassID="Microsoft.UnionAll"',
        'componentClassID="Microsoft.Multicast"',
        "Microsoft.ScriptComponentHost",
        "Project.ConnectionManagers[Dataverse]",
    ):
        assert marker in text, marker
    root = ET.parse(r.project_dir / "contoso-accounts.dtsx").getroot()
    dest = next(c for c in root.iter("component") if c.get("name") == "account_upsert")
    props = {p.get("name"): p.text for p in dest.iter("property")}
    assert props["ActionType"] == "3"
    assert props["RecordMatchingCriteria"] == "3"
    assert props["RecordMatchingKeyFields"] == "new_accountref"
    assert props["AlternateKey"] == "new_accountref_key"
    assert props["BatchSize"] == "50"
    assert props["ConcurrentWritingThreadsInTotal"] == "8"
    assert props["BypassBusinessLogicExecution"] == "CustomSync"
    assert props["SuppressCallbackRegistrationExpanderJob"] == "true"
    assert props["TentativelyDisableRelevantPlugins"] == "true"
    assert props["RemoveInvalidCharacters"] == "true"
    inp = dest.find("inputs/input")
    assert inp.get("errorRowDisposition") == "RedirectRow"
    ext = {
        c.get("externalMetadataColumnId").rsplit("[", 1)[1][:-1] for c in inp.iter("inputColumn")
    }
    assert ext == {"new_accountref", "name", "revenue"}
    shaped = next(c for c in root.iter("component") if c.get("name") == "shaped")
    friendly = {
        c.get("name"): next(
            p.text for p in c.iter("property") if p.get("name") == "FriendlyExpression"
        )
        for c in shaped.iter("outputColumn")
        if c.find("properties") is not None
    }
    assert friendly["name_upper"] == "UPPER(TRIM([name]))"
    assert friendly["size"] == '([revenue] > @[$Project::threshold]) ? "big" : "small"'


def test_layout_and_annotations(tmp_path):
    r = export(tmp_path)
    text = (r.project_dir / "contoso-followup.dtsx").read_text()
    layout = text.split("<![CDATA[", 1)[1].split("]]>", 1)[0]
    objects = ET.fromstring(layout)
    notes = [e.get("Text") for e in objects.iter() if e.tag.endswith("AnnotationLayout")]
    assert notes == ["TODO (review) Cleanup: confirm which logs are stale\nOriginal: statecode = 1"]
    nodes = {e.get("Id") for e in objects.iter() if e.tag.endswith("NodeLayout")}
    assert "Package\\contoso-followup\\stale" in nodes


def test_exports_are_reproducible(tmp_path):
    a = export(tmp_path / "a")
    b = export(tmp_path / "b")
    for pa, pb in zip(a.packages, b.packages, strict=True):
        assert pa.read_text() == pb.read_text()


def test_validator_catches_broken_packages(tmp_path):
    r = export(tmp_path)
    good = (r.project_dir / "contoso-accounts.dtsx").read_text()
    assert validate_dtproj(r.dtproj) == []
    cases = {
        "dangling path": (
            'endId="Package\\contoso-accounts\\shaped.Inputs[Derived Column Input]"',
            'endId="Package\\contoso-accounts\\nowhere.Inputs[X]"',
            "ends at unknown input",
        ),
        "bad dtsid": ('DTS:DTSID="{', 'DTS:DTSID="{zz', "is not a {GUID}"),
        "lineage": (
            'cachedName="name" lineageId="Package\\contoso-accounts\\accounts_csv.Outputs[Primary',
            'cachedName="name" lineageId="Package\\contoso-accounts\\missing.Outputs[Primary',
            "not found",
        ),
    }
    for label, (old, new, expect) in cases.items():
        assert old in good, label
        p = tmp_path / f"{label}.dtsx"
        p.write_text(good.replace(old, new, 1))
        errors = validate_package(p, {"Project.ConnectionManagers[Dataverse]"})
        assert any(expect in e for e in errors), (label, errors)


def test_validator_flags_exclusive_multicast(tmp_path):
    r = export(tmp_path)
    p = r.project_dir / "contoso-accounts.dtsx"
    text = p.read_text()
    broken = re.sub(
        r'(<output refId="[^"]*copies\.Outputs\[Multicast Output 1\]")',
        r'\1 exclusionGroup="1"',
        text,
        count=1,
    )
    assert broken != text
    p.write_text(broken)
    assert any(
        "must not be exclusive" in e
        for e in validate_package(p, {"Project.ConnectionManagers[Dataverse]"})
    )


KINDS = {"a": STR, "b": STR, "n": NUM, "m": NUM, "d": ANY}

EXPRESSIONS = [
    '"a" || \'-\' || "b"',
    'upper(trim("a"))',
    'substr("a", 2, 3)',
    'substr("a", -2)',
    "replace(\"a\", 'x', 'y')",
    'length("a") + 1',
    '"n" * 2 - "m" / 4',
    '"n" % 3',
    'round("n", 2)',
    'abs("n")',
    'ceiling("n")',
    "ifnull(\"a\", 'none')",
    '"a" IS NULL',
    '"a" IS NOT NULL',
    "\"a\" = 'x' AND NOT \"b\" = 'y'",
    "\"a\" = 'x' OR \"b\" <> 'y'",
    "\"a\" IN ('x', 'y')",
    "CASE WHEN \"n\" > 1 THEN 'big' WHEN \"n\" > 0 THEN 'small' ELSE 'none' END",
    'CAST("n" AS TEXT)',
    'CAST("a" AS REAL)',
    'CAST("a" AS INTEGER)',
    "datetime('now')",
    "datetime('now', 'localtime')",
    'datetime("d")',
    'date("d")',
    'datetime("d", "n" || \' days\')',
    "CAST(strftime('%Y', \"d\") AS INTEGER)",
    'CAST(julianday(date("d")) - julianday(date("a")) AS INTEGER)',
    ":threshold",
    "findstring(\"a\", '-', 1)",
    "token(\"a\", ',', 2)",
]


def _resolve(name: str, table: str | None) -> ColRef:
    return ColRef(f"P\\c.Outputs[o].Columns[{name}]", name, KINDS[name])


def _back(ref: str, by_lineage: bool) -> tuple[str, str]:
    name = ref.rsplit("[", 1)[1][:-1] if by_lineage else ref
    return f'"{name}"', KINDS[name]


@pytest.mark.parametrize("sql", EXPRESSIONS)
def test_expressions_round_trip(sql):
    node = sqlglot.parse_one(f"SELECT {sql}", read="sqlite").expressions[0]
    r = to_ssis(node, _resolve, {"threshold": NUM})
    back, _ = translate(r.expr, _back)
    friendly, _ = translate(r.friendly, _back)
    assert canonical_sql(f"SELECT {back}") == canonical_sql(f"SELECT {sql}"), r.friendly
    assert friendly == back


@pytest.mark.parametrize(
    "sql", ["\"a\" LIKE 'x%'", 'coalesce("a")', "instr(\"a\", 'x')", '"a" IS "b"']
)
def test_unsupported_expressions(sql):
    node = sqlglot.parse_one(f"SELECT {sql}", read="sqlite").expressions[0]
    with pytest.raises(NotMappable):
        to_ssis(node, _resolve)


EDGE = """
job: contoso-edges
sources:
  raw:
    type: csv
    path: ./raw.csv
steps:
- name: liked
  sql: SELECT * FROM raw WHERE "name" LIKE 'Con%'
- name: total
  sql: SELECT "name", "qty" * 2 AS "double_qty" FROM raw
destinations:
- entity: account
  from: total
  when: '"name" LIKE ''C%'''
  action: create
  columns:
    name: name
- type: csv
  from: liked
  path: ./liked.csv
  columns:
    name: name
"""


def test_edge_cases_fall_back_cleanly(tmp_path):
    from d365tool.importers.ssis import import_ssis
    from d365tool.jobs import load_job

    job = load_job(EDGE)
    r = export_ssis([job], tmp_path / "out", ExportOptions(project_name="Edges", created=FIXED))
    assert r.problems == []
    status = {i.construct: (i.status, i.note) for i in r.items}
    assert status["step liked"][0] == "placeholder"
    assert status["step total"][0] == "approximate"  # re-imports as SELECT *, ...
    assert status["destination account create"][0] == "placeholder"
    root = ET.parse(r.packages[0]).getroot()
    raw = next(c for c in root.iter("component") if c.get("name") == "raw")
    cols = {c.get("name"): c.get("dataType") for c in raw.iter("outputColumn")}
    assert cols == {"name": "wstr", "qty": "r8"}  # inferred; qty is used as a number
    text = r.packages[0].read_text()
    assert "TODO (condition) account: add a Conditional Split" in text
    back = import_ssis(r.solution, tmp_path / "back").flows[0].job
    liked = next(s for s in back.steps if s.name == "liked")
    assert liked.sql == job.steps[0].sql
    assert any(t.kind == "condition" and t.original == job.destinations[0].when for t in back.todo)
