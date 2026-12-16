"""SSIS Audit, Fuzzy Lookup, Fuzzy Grouping, Row / Percentage Sampling and Character Map
become the matching transforms (or functions)."""

from __future__ import annotations

from pathlib import Path

import dtsx_builder as b
import pytest
from sim import simulate

from d365tool.importers.ssis import import_ssis
from d365tool.jobs import Job


def _dest(f: b.Flow, name: str, out: b.Out, cols: list[b.OutCol]) -> None:
    d = f.comp(
        name, b.T_FF_DEST, DestinationFilePath=f"C:\\Out\\{name}.csv", FirstRowHasHeader="true"
    )
    di = d.input("Primary Input")
    for c in cols:
        di.col(c, external=c.name)
    f.path(out, di)


def package() -> str:
    pkg = b.Package("DataQuality")
    pkg.cm("Reference DB", "OLEDB", "{00000000-0000-0000-0000-0000000000F1}", "Data Source=sql01")
    f = b.Flow("Leads Flow")
    src = f.comp(
        "Leads", b.T_FF_SOURCE, SourceFilePath="C:\\Data\\leads.csv", FirstRowHasHeader="true"
    )
    so = src.output("Primary Output")
    company = so.col("company", "wstr", external="company")
    pc = so.col("postcode", "wstr", external="postcode")

    au = f.comp("Add Audit", "Microsoft.Lineage")
    agg_in = au.input("Audit Input")
    ao = au.output("Audit Output", sync=agg_in)
    run_guid = ao.col("ExecutionInstanceGUID", "wstr", LineageItem="1")
    ao.col("PackageName", "wstr", LineageItem="3")
    ao.col("PackageID", "guid", LineageItem="2")
    f.path(so, agg_in)

    cm = f.comp("Wide Chars", "Microsoft.CharacterMap")
    ci = cm.input("Character Map Input")
    co = cm.output("Character Map Output", sync=ci)
    wide = co.col(
        "company_wide", "wstr", MapFlags=str(8388608 | 256), InputColumnLineageId=b.ref(company)
    )
    co.col("company_cn", "wstr", MapFlags="33554432", InputColumnLineageId=b.ref(company))
    f.path(ao, ci)

    fl = f.comp(
        "Match Accounts",
        "Microsoft.BestMatch",
        ReferenceTableName="[dbo].[Accounts]",
        MinSimilarity="0.75",
        MaxOutputMatchesPerInput="2",
    )
    fl.conns["OleDbConnection"] = "Package.ConnectionManagers[Reference DB]"
    fi = fl.input("Fuzzy Lookup Input")
    fi.col(company, JoinToReferenceColumn="name", JoinType="2")
    fi.col(pc, JoinToReferenceColumn="postcode", JoinType="1")
    fo = fl.output("Fuzzy Lookup Output")
    f_company = fo.col("company", "wstr", SourceInputColumnLineageID=b.ref(company))
    f_id = fo.col("accountid", "guid", CopyFromReferenceColumn="accountid")
    f_sim = fo.col("_Similarity", "r4")
    fo.col("_Confidence", "r4")
    f.path(co, fi)
    _dest(f, "Matches", fo, [f_company, f_id, f_sim])

    sm = f.comp("Pick Some", "Microsoft.RowSampling", SamplingValue="2", SamplingSeed="42")
    si = sm.input("Row Sampling Input 1")
    s_sel = sm.output("Sampling Selected Output")
    sm.output("Sampling Unselected Output")
    f.path(co, si)
    _dest(f, "Sampled", s_sel, [company, run_guid, wide])
    pkg.add(f)

    g = b.Flow("Contacts Flow")
    src2 = g.comp(
        "Contacts", b.T_FF_SOURCE, SourceFilePath="C:\\Data\\contacts.csv", FirstRowHasHeader="true"
    )
    s2 = src2.output("Primary Output")
    name = s2.col("fullname", "wstr", external="fullname")
    zip_ = s2.col("zip", "wstr", external="zip")
    fg = g.comp("Group People", "Microsoft.Grouping", MinSimilarity="0.9")
    gi = fg.input("Fuzzy Grouping Input")
    gi.col(name, ToBeCleaned="true", ExactFuzzy="2")
    gi.col(zip_, ToBeCleaned="true", ExactFuzzy="1")
    go = fg.output("Fuzzy Grouping Output")
    go.col("fullname", "wstr")
    go.col("zip", "wstr")
    k_in = go.col("_key_in", "i4")
    k_out = go.col("_key_out", "i4")
    score = go.col("_score", "r4")
    clean = go.col("fullname_clean", "wstr")
    go.col("_Similarity_fullname", "r4")
    g.path(s2, gi)
    pct = g.comp("Ten Percent", "Microsoft.PctSampling", SamplingValue="50")
    pi = pct.input("Percentage Sampling Input 1")
    p_sel = pct.output("Sampling Selected Output")
    g.path(go, pi)
    _dest(g, "Grouped", p_sel, [k_in, k_out, score, clean])
    pkg.add(g)

    return pkg.xml()


@pytest.fixture
def jobs(tmp_path: Path) -> dict[str, tuple[Job, object]]:
    p = tmp_path / "src" / "DataQuality.dtsx"
    p.parent.mkdir(parents=True)
    p.write_text(package(), encoding="utf-8")
    res = import_ssis(p, tmp_path / "jobs")
    out = {}
    for fl in res.flows:
        assert fl.problems == []
        out[fl.job.job] = (fl.job, fl)
    return out


def _job(jobs, part: str) -> tuple[Job, object]:
    return next(v for k, v in jobs.items() if part in k)


def steps(job: Job) -> dict:
    return {s.name: s for s in job.steps}


def test_audit_fuzzy_lookup_sampling_and_character_map(jobs):
    job, fl = _job(jobs, "leads")
    st = steps(job)
    audit = st["add_audit"].transform
    assert audit.type == "audit_columns"
    assert audit.columns == {"ExecutionInstanceGUID": "run_id", "PackageName": "job"}
    assert any("PackageID" in t.reason for t in job.todo)

    wide = st["wide_chars"]
    assert 'to_full_width(lower("company")) AS "company_wide"' in wide.sql
    assert any("33554432" in t.reason for t in job.todo)

    fz = st["match_accounts"].transform
    assert (fz.type, fz.input, fz.match, fz.block, fz.threshold, fz.top) == (
        "fuzzy_lookup",
        "wide_chars",
        {"company": "name"},
        {"postcode": "postcode"},
        0.75,
        2,
    )
    assert (fz.reference, fz.columns, fz.score_column, fz.confidence_column) == (
        "dbo_accounts",
        {"accountid": "accountid"},
        "_Similarity",
        "_Confidence",
    )
    assert not any("_Confidence" in t.reason for t in job.todo)
    ref = st["dbo_accounts"]
    assert ref.todo and "Reference DB" in ref.todo[0]
    assert "WHERE 0" in ref.sql

    sample = st["pick_some"].transform
    assert (sample.type, sample.rows, sample.random, sample.seed) == ("sample", 2, True, 42)

    con, written = simulate(
        job,
        {
            "leads": [
                {"company": "Contoso", "postcode": "AB1"},
                {"company": "Fabrikam", "postcode": "CD2"},
                {"company": "Northwind", "postcode": "EF3"},
            ]
        },
    )
    matches = next(rows for i, rows in written if job.destinations[i].from_ == "match_accounts")
    assert [r for r in matches] and all(r["_Similarity"] is None for r in matches)
    sampled = next(rows for i, rows in written if job.destinations[i].from_ == "pick_some")
    assert len(sampled) == 2
    assert {r["company_wide"] for r in sampled} <= {
        "ｃｏｎｔｏｓｏ",
        "ｆａｂｒｉｋａｍ",
        "ｎｏｒｔｈｗｉｎｄ",
    }


def test_fuzzy_grouping_and_percentage_sampling(jobs):
    job, fl = _job(jobs, "contacts")
    st = steps(job)
    fg = st["group_people"].transform
    assert (fg.type, fg.columns, fg.block, fg.threshold) == (
        "fuzzy_group",
        ["fullname"],
        ["zip"],
        0.9,
    )
    assert (fg.row_column, fg.group_column, fg.score_column, fg.clean_suffix) == (
        "_key_in",
        "_key_out",
        "_score",
        "_clean",
    )
    assert fg.similarity_prefix == "_Similarity_"
    assert not any("_Similarity" in t.reason for t in job.todo)
    grouping = [c for c in fl.components if c.kind == "fuzzy_grouping"]
    assert grouping and all(c.status == "converted" for c in grouping)
    pct = st["ten_percent"].transform
    assert (pct.type, pct.percent, pct.random) == ("sample", 50.0, True)
    con, written = simulate(
        job,
        {
            "contacts": [
                {"fullname": "Ann Smith", "zip": "AB1"},
                {"fullname": "ann smith", "zip": "AB1"},
                {"fullname": "Bob Jones", "zip": "CD2"},
                {"fullname": "Ann Smith", "zip": "ZZ9"},
            ]
        },
    )
    rows = [
        tuple(r)
        for r in con.execute('SELECT _key_in, _key_out, fullname_clean FROM "group_people"')
    ]
    assert rows == [
        (1, 1, "Ann Smith"),
        (2, 1, "Ann Smith"),
        (3, 3, "Bob Jones"),
        (4, 4, "Ann Smith"),
    ]
