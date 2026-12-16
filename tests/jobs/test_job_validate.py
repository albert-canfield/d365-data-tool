from __future__ import annotations

from pathlib import Path

import pytest
from jobfixtures import JOB_YAML, entities

from d365tool.jobs import load_job
from d365tool.jobs.validate import check_structure, validate_job

REPO = Path(__file__).resolve().parents[2]
OG_JOB = REPO / "docs" / "vs_project" / "imported" / "og-data-fix.yaml"


def errors(findings):
    return [f for f in findings if f.level == "error"]


async def entity_of_factory():
    by = {e.logical_name: e for e in entities()}

    async def entity_of(name):
        return by.get(name.lower())

    return entity_of


async def test_synthetic_job_is_valid_offline_and_live(workdir):
    job = load_job(JOB_YAML)
    findings = await validate_job(job, base_dir=workdir, entity_of=await entity_of_factory())
    assert errors(findings) == []
    assert any("turns x_line plug-in steps off" in f.message for f in findings)


def test_offline_structure_catches_mapping_and_sql_errors(workdir):
    text = (
        JOB_YAML.replace("x_subtotal: SubTotal", "x_subtotal: SubTotl")
        .replace('"L.statecode" = 1 END', '"L.statecod" = 1 END')
        .replace("Error: ErrorMessage", "Error: ErrorMsg")
    )
    findings, st = check_structure(load_job(text), base_dir=workdir)
    msgs = [str(f) for f in errors(findings)]
    assert any("update_old_line" in m and "'SubTotl'" in m for m in msgs)
    assert any("Coupon Update" in m and "L.statecod" in m for m in msgs)
    assert any("Error log" in m and "ErrorMsg" in m for m in msgs)
    assert st.columns["create_line"][-4:] == ["SavedRecordId", "IsNew", "_result", "_error"]


def test_offline_step_errors_make_downstream_unknown(workdir):
    job = load_job(JOB_YAML.replace('AS "PL" FROM input_csv', 'AS "PL", nope FROM input_csv'))
    findings, st = check_structure(job, base_dir=workdir)
    assert [str(f) for f in errors(findings)] == ["error: step list_rows: no such column: nope"]
    assert st.columns["contact_update"] is None
    assert any(f.where == "contact_update" and "unknown" in f.message for f in findings)


def test_offline_reports_missing_vars_and_todos(workdir):
    job = load_job(JOB_YAML.replace("vars:\n  inactive: 1\n", ""))
    job.steps[0].todo.append("rewrite the script")
    msgs = [str(f) for f in errors(check_structure(job, base_dir=workdir)[0])]
    assert any("TODO" in m for m in msgs)
    assert any("with_line" in m and "inactive" in m for m in msgs)


async def test_live_checks(workdir):
    text = (
        JOB_YAML.replace("900 AS", "12345 AS")
        .replace("key_name: x_extid_key", "key_name: no_such_key")
        .replace("x_cbid: CB-ID", "x_cbid: CB-ID\n    x_bogus: CB-ID")
        .replace('<attribute name="x_override" />', '<attribute name="x_overide" />')
    )
    job = load_job(text)
    msgs = [
        str(f)
        for f in errors(
            await validate_job(job, base_dir=workdir, entity_of=await entity_of_factory())
        )
    ]
    assert any("create_line" in m and "12345" in m for m in msgs), msgs
    assert any("no alternate key 'no_such_key'" in m for m in msgs)
    assert any("update_old_line" in m and "x_bogus" in m for m in msgs)
    assert any("line_data" in m and "x_overide" in m for m in msgs)


async def test_live_flags_unknown_entities_and_polymorphic_lookups(workdir):
    job = load_job(JOB_YAML.replace("entity: x_coupon", "entity: x_nothing"))
    msgs = [
        str(f)
        for f in errors(
            await validate_job(job, base_dir=workdir, entity_of=await entity_of_factory())
        )
    ]
    assert msgs == ["error: Coupon Update: no entity 'x_nothing'"]


@pytest.mark.skipif(not OG_JOB.exists(), reason="imported job not present (gitignored)")
def test_imported_og_data_fix_structure_offline():
    job = load_job(OG_JOB)
    assert job.problems() == []
    findings, st = check_structure(job, base_dir=OG_JOB.parent)
    assert errors(findings) == [], [str(f) for f in errors(findings)]
    # Every destination input resolves to known columns, chained outputs included.
    for d in job.destinations:
        assert st.columns[d.from_.lower()] is not None, d.from_
