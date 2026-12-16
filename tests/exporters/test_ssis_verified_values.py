"""Component identity and enum values checked against designer-saved packages and docs.

Sources:
- https://learn.microsoft.com/en-us/sql/integration-services/data-flow/transformations/transformation-custom-properties
  (Fuzzy Grouping, Fuzzy Lookup and Slowly Changing Dimension custom properties and enums)
- https://learn.microsoft.com/en-us/sql/integration-services/data-flow/transformations/slowly-changing-dimension-transformation
- https://raw.githubusercontent.com/Amitpnk/MSBI-Project/master/SSIS_Project/Product.dtsx
  (Microsoft.SCD, its six outputs, LookupConnection, SqlCommand)
- https://raw.githubusercontent.com/PacktPublishing/SQL-Server-2017-Integration-Services-Cookbook/master/Chapter05/Chapter05/DataMatching.dtsx
  (Microsoft.FuzzyLookup, output ColumnType 0/1/2/3)
- https://raw.githubusercontent.com/PacktPublishing/SQL-Server-2017-Integration-Services-Cookbook/master/Chapter05/Chapter05/DataProfiling.dtsx
  (Microsoft.DataProfilingTask, DataProfilingTaskData / ProfileInput, ColumnName)
- https://raw.githubusercontent.com/subha219/SSIS_Training_Material/master/FuzzyGrouping.dtsx
  (Microsoft.FuzzyGrouping, InputId, ColumnType 1..6)
- https://raw.githubusercontent.com/bcafferky/shared/master/SSISJumpStart/SSISDemo/SSISDemo/SSISDemo/AdvancedScriptComponent.dtsx
  (Microsoft.ManagedComponentHost with UserComponentTypeName Microsoft.ScriptComponentHost)
- Public sample packages using Microsoft.Pivot, UnPivot, Lineage, RowCount, MergeJoin,
  Aggregate, Sort, Multicast, DataConvert, DerivedColumn, UnionAll, Lookup, OLEDB and
  FlatFile adapters (anayasusangeorge/work-ssis, aymanfen/DataWarehousing,
  MCPRUNNER/gossisMCP, elenita62/SSISCurso).
- https://learn.microsoft.com/en-us/openspecs/sql_data_portability/ms-dtsx/
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from test_ssis_export_quality import FIXED, JOB, _props

from d365tool.exporters.ssis import ExportOptions, export_ssis
from d365tool.importers.ssis import kinds
from d365tool.importers.ssis.inventory import Component
from d365tool.jobs import load_job

DTS = "{www.microsoft.com/SqlServer/Dts}"


def _root(tmp_path: Path) -> ET.Element:
    res = export_ssis(
        [load_job(JOB)], tmp_path / "ssis", ExportOptions(project_name="Verified", created=FIXED)
    )
    return ET.fromstring(next(res.project_dir.glob("*.dtsx")).read_text(encoding="utf-8"))


def _comp(root: ET.Element, class_id: str) -> ET.Element:
    return next(c for c in root.iter("component") if c.get("componentClassID") == class_id)


def test_package_identity(tmp_path):
    root = _root(tmp_path)
    assert root.tag == DTS + "Executable"
    assert root.get(DTS + "CreationName") == "Microsoft.Package"
    assert root.get(DTS + "ExecutableType") == "Microsoft.Package"
    assert root.get(DTS + "refId") == "Package"
    fmt = [
        p for p in root.findall(DTS + "Property") if p.get(DTS + "Name") == "PackageFormatVersion"
    ]
    assert [p.text for p in fmt] == ["8"]


def test_fuzzy_lookup(tmp_path):
    fl = _comp(_root(tmp_path), "Microsoft.FuzzyLookup")
    assert fl.get("contactInfo", "").startswith("Fuzzy Lookup;Microsoft Corporation;")
    assert fl.get("contactInfo", "").endswith(";5")
    cols = {c.get("name"): _props(c) for c in fl.iter("outputColumn")}
    assert cols["_Similarity"]["ColumnType"] == "1"
    assert cols["_Confidence"]["ColumnType"] == "2"
    assert cols["_Similarity_company"]["ColumnType"] == "3"
    assert cols["accountid"]["ColumnType"] == "0"
    assert cols["accountid"]["CopyFromReferenceColumn"] == "accountid"
    assert cols["id"]["ColumnType"] == "0"
    props = _props(fl)
    for name in (
        "ReferenceTableName",
        "MinSimilarity",
        "MaxOutputMatchesPerInput",
        "CopyReferenceTable",
        "Exhaustive",
        "WarmCaches",
    ):
        assert name in props
    assert fl.find("./connections/connection").get("name") == "OleDbConnection"


def test_fuzzy_grouping(tmp_path):
    fg = _comp(_root(tmp_path), "Microsoft.FuzzyGrouping")
    assert fg.get("contactInfo", "").endswith(";3")
    cols = {c.get("name"): _props(c) for c in fg.iter("outputColumn")}
    assert [cols[n]["ColumnType"] for n in ("_key_in", "_key_out", "_score")] == ["1", "2", "3"]
    assert cols["company_clean"]["ColumnType"] == "6"
    assert cols["_Similarity_company"]["ColumnType"] == "4"
    assert cols["id"]["ColumnType"] == "5"
    assert "InputId" in cols["id"] and "SourceInputColumnLineageID" not in cols["id"]
    for name in ("MinSimilarity", "Exhaustive", "Delimiters"):
        assert name in _props(fg)
    ins = [_props(c) for c in fg.iter("inputColumn")]
    assert {p["ExactFuzzy"] for p in ins} == {"1", "2"}
    assert all("ToBeCleaned" in p for p in ins)


def test_scd(tmp_path):
    scd = _comp(_root(tmp_path), "Microsoft.SCD")
    assert scd.get("contactInfo", "").endswith(";3")
    assert [o.get("name") for o in scd.iter("output")] == [
        "New Output",
        "Changing Attribute Updates Output",
        "Historical Attribute Inserts Output",
        "Inferred Member Updates Output",
        "Fixed Attribute Output",
        "Unchanged Output",
    ]
    groups = {o.get("name"): o.get("exclusionGroup") for o in scd.iter("output")}
    assert groups["Historical Attribute Inserts Output"] == "2"
    assert groups["New Output"] == "1"
    props = _props(scd)
    for name in (
        "SqlCommand",
        "CurrentRowWhere",
        "UpdateChangingAttributeHistory",
        "FailOnFixedAttributeChange",
        "FailOnLookupFailure",
        "IncomingRowChangeType",
        "EnableInferredMember",
        "InferredMemberIndicator",
    ):
        assert name in props
    assert scd.find("./connections/connection").get("name") == "LookupConnection"
    assert kinds.SCD_COLUMN_TYPES == {
        "0": "other",
        "1": "key",
        "2": "changing",
        "3": "historical",
        "4": "fixed",
    }


def test_class_ids_classify():
    expected = {
        "Microsoft.FuzzyLookup": "fuzzy_lookup",
        "Microsoft.FuzzyGrouping": "fuzzy_grouping",
        "Microsoft.SCD": "scd",
        "Microsoft.Pivot": "pivot",
        "Microsoft.UnPivot": "unpivot",
        "Microsoft.Lineage": "audit",
        "Microsoft.RowCount": "row_count",
        "Microsoft.MergeJoin": "merge_join",
        "Microsoft.Aggregate": "aggregate",
        "Microsoft.Sort": "sort",
        "Microsoft.Multicast": "multicast",
        "Microsoft.UnionAll": "union_all",
        "Microsoft.DataConvert": "data_conversion",
        "Microsoft.DerivedColumn": "derived_column",
        "Microsoft.ConditionalSplit": "conditional_split",
        "Microsoft.Lookup": "lookup",
        "Microsoft.OLEDBSource": "oledb_source",
        "Microsoft.OLEDBDestination": "oledb_destination",
        "Microsoft.FlatFileSource": "flat_file_source",
        "Microsoft.FlatFileDestination": "flat_file_destination",
        "Microsoft.ExcelSource": "excel_source",
        "Microsoft.BestMatch": "fuzzy_lookup",
    }
    for cid, want in expected.items():
        c = Component(ref_id="x", name="x", class_id=cid, type_name=cid)
        assert kinds.kind(c) == want, cid
