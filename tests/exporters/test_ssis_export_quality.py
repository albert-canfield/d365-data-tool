"""fuzzy_lookup, fuzzy_group and scd as native SSIS Fuzzy Lookup, Fuzzy Grouping and Slowly
Changing Dimension components, and back unchanged on import."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime

from d365tool.exporters.ssis import ExportOptions, export_ssis
from d365tool.importers.ssis import import_ssis
from d365tool.jobs import load_job

FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

JOB = """
job: contoso-dims
sources:
  leads:
    type: csv
    path: ./leads.csv
    columns: [id, company, city, postcode]
  accounts:
    type: csv
    path: ./accounts.csv
    columns: [accountid, name, city, postcode]
  dim_account:
    type: csv
    path: ./dim_account.csv
    columns: [dim_id, id, company, city, postcode, is_current]
steps:
- name: matched
  transform:
    type: fuzzy_lookup
    input: leads
    reference: accounts
    match: {company: name, city: city}
    block: {postcode: postcode}
    columns: {accountid: accountid}
    threshold: 0.85
    score_column: _Similarity
    confidence_column: _Confidence
    similarity_prefix: _Similarity_
- name: groups
  transform:
    type: fuzzy_group
    input: leads
    columns: [company]
    block: [postcode]
    row_column: _key_in
    group_column: _key_out
    clean_suffix: _clean
    similarity_prefix: _Similarity_
- name: account_dim
  transform:
    type: scd
    input: leads
    dimension: dim_account
    keys: [id]
    columns: {company: changing, city: historical, postcode: fixed}
    current_column: is_current
    fixed_change: error
destinations:
- {type: csv, from: matched, path: ./out/matched.csv}
- {type: csv, from: groups, path: ./out/groups.csv}
- {type: csv, from: account_dim.new, path: ./out/new.csv}
- {type: csv, from: account_dim.type2, path: ./out/type2.csv}
- {type: csv, from: account_dim.fixed, path: ./out/fixed.csv}
"""


def _props(el: ET.Element) -> dict[str, str | None]:
    return {p.get("name"): p.text for p in el.findall("./properties/property") if p.get("name")}  # type: ignore[misc]


def test_quality_components_are_native_and_round_trip(tmp_path):
    job = load_job(JOB)
    res = export_ssis(
        [job], tmp_path / "ssis", ExportOptions(project_name="Contoso Dims", created=FIXED)
    )
    assert res.problems == []
    items = {i.construct: (i.component, i.status) for i in res.items}
    assert items["step matched"] == ("Fuzzy Lookup", "approximate")
    assert items["step groups"] == ("Fuzzy Grouping", "approximate")
    assert items["step account_dim"] == ("Slowly Changing Dimension", "approximate")
    pkg = next(res.project_dir.glob("*.dtsx")).read_text(encoding="utf-8")
    root = ET.fromstring(pkg)
    comps = {c.get("componentClassID"): c for c in root.iter("component")}

    fl = comps["Microsoft.FuzzyLookup"]
    assert _props(fl)["ReferenceTableName"] == "[dbo].[accounts]"
    assert _props(fl)["MinSimilarity"] == "0.85"
    outs = [c.get("name") for c in fl.iter("outputColumn")]
    assert outs[-4:] == ["_Similarity", "_Confidence", "_Similarity_company", "_Similarity_city"]
    joins = {
        c.get("cachedName"): _props(c).get("JoinType")
        for c in fl.iter("inputColumn")
        if _props(c).get("JoinToReferenceColumn")
    }
    assert joins == {"company": "2", "city": "2", "postcode": "1"}
    assert fl.find("./connections/connection").get("connectionManagerRefId") == (
        "Package.ConnectionManagers[Reference database]"
    )

    fg = comps["Microsoft.FuzzyGrouping"]
    types = {c.get("name"): _props(c).get("ColumnType") for c in fg.iter("outputColumn")}
    assert (types["_key_in"], types["_key_out"], types["_score"]) == ("1", "2", "3")
    assert (types["company_clean"], types["_Similarity_company"], types["id"]) == ("6", "4", "5")

    scd = comps["Microsoft.SCD"]
    assert _props(scd)["CurrentRowWhere"] == "[is_current] = 1"
    assert _props(scd)["FailOnFixedAttributeChange"] == "false"
    roles = {c.get("cachedName"): _props(c)["ColumnType"] for c in scd.iter("inputColumn")}
    assert roles == {"id": "1", "company": "2", "city": "3", "postcode": "4"}
    assert [o.get("name") for o in scd.iter("output")][:3] == [
        "New Output",
        "Changing Attribute Updates Output",
        "Historical Attribute Inserts Output",
    ]

    back = {f.job.job: f.job for f in import_ssis(res.solution, tmp_path / "back").flows}
    again = back["contoso-dims"]
    by_name = {s.name: s for s in again.steps}
    for s in job.steps:
        assert by_name[s.name].transform == s.transform, s.name
    assert sorted(d.from_ for d in again.destinations) == sorted(
        d.from_.replace(".", "__") for d in job.destinations
    )


def test_scd_whose_own_table_is_read_stays_a_placeholder(tmp_path):
    text = JOB.replace("from: account_dim.fixed", "from: account_dim")
    res = export_ssis(
        [load_job(text)],
        tmp_path / "ssis",
        ExportOptions(project_name="Contoso Dims", created=FIXED),
    )
    items = {i.construct: (i.component, i.status, i.note) for i in res.items}
    comp, status, note = items["step account_dim"]
    assert status == "placeholder" and "SSIS has no such output" in note
