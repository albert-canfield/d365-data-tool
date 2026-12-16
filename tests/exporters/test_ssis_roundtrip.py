"""import(export(job)) gives an equivalent job: same constructs, same rows."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sim
from export_jobs import DATA, jobs
from sim import simulate
from ssis_fixtures import build_package

from d365tool.exporters.ssis import ExportOptions, export_ssis
from d365tool.exporters.ssis.normalize import diff_jobs
from d365tool.importers.ssis import import_ssis
from d365tool.jobs import DataverseDestination, Job

FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def cycle(jobs_in: list[Job], tmp: Path, single: bool = False):
    res = export_ssis(
        jobs_in,
        tmp / "ssis",
        ExportOptions(project_name="Contoso Export", single_package=single, created=FIXED),
    )
    assert res.problems == []
    back = import_ssis(res.solution, tmp / "back", files_folder=".")
    return res, {f.job.job: f.job for f in back.flows}


def rows(job: Job, data: dict) -> list:
    ids = iter(uuid.UUID(int=i) for i in range(1, 100_000))
    original = sim.uuid.uuid4
    sim.uuid.uuid4 = lambda: next(ids)  # deterministic SavedRecordId values
    try:
        _, written = simulate(job, data)
    finally:
        sim.uuid.uuid4 = original
    out = []
    for i, items in written:
        d = job.destinations[i]
        key = (d.entity, d.action) if isinstance(d, DataverseDestination) else (d.path,)
        out.append((key, sorted(repr(sorted(r.items())) for r in items)))
    return sorted(out)


@pytest.fixture
def imported(tmp_path: Path) -> dict[str, Job]:
    p = tmp_path / "src" / "Mini.dtsx"
    p.parent.mkdir(parents=True)
    p.write_text(build_package(), encoding="utf-8")
    return {f.job.job: f.job for f in import_ssis(p, tmp_path / "jobs", files_folder=".").flows}


FIXTURE_DATA = {
    "prices_csv": [
        {"Issue": "Incorrect price", "customer_bk": "C1", "line_id": "L1", "expected_value": "2"},
        {
            "Issue": "Incorrect price list",
            "customer_bk": "C2",
            "line_id": "L2",
            "expected_value": "3",
        },
        {"Issue": "Other", "customer_bk": "C3", "line_id": "L3", "expected_value": "4"},
    ],
    "line_lookup_data": [
        {"new_subscriptionlineid": "l1", "new_quantity": 5, "new_billingid": "shop-a-77"},
    ],
    "coupon_lookup_data": [],
    "subs": [
        {"con.contactid": "c1", "new_billingfrequency": 1, "new_billingid": "B1"},
        {"con.contactid": "c1", "new_billingfrequency": 1, "new_billingid": "B2"},
        {"con.contactid": "c2", "new_billingfrequency": 3, "new_billingid": "B3"},
    ],
    "active_lines": [{"new_unitprice": 2.5, "prod.name": "Eggs", "con.new_billingid": "X"}],
}


@pytest.mark.parametrize("single", [False, True])
def test_imported_fixture_round_trips(imported, tmp_path, single):
    res, again = cycle(list(imported.values()), tmp_path, single)
    assert set(again) == set(imported)
    approximate = {i.construct for i in res.items if i.status == "approximate"}
    assert approximate == {
        "step line_lookup + source line_lookup_data",
        "step generate_csv_input",
    }
    statuses = {i.construct: (i.component, i.status) for i in res.items}
    assert statuses["step generate_csv"] == ("Script Component", "exact")
    for name, job in imported.items():
        diffs = diff_jobs(job, again[name])
        if name == "load-prices":
            # Only the lookup's `u.*` becomes an explicit column list.
            assert len(diffs) == 1 and "steps[" in diffs[0] and '"u".*' in diffs[0], diffs
        elif name == "export-billing":
            # The script's input step (renamed columns) comes back as SELECT *, ...; the
            # C# script step itself comes back unchanged.
            assert len(diffs) == 1 and "SELECT *" in diffs[0], diffs
        else:
            assert diffs == [], diffs
        assert rows(job, FIXTURE_DATA) == rows(again[name], FIXTURE_DATA)


def test_second_cycle_is_a_fixed_point(imported, tmp_path):
    _, once = cycle(list(imported.values()), tmp_path / "one")
    res, twice = cycle(list(once.values()), tmp_path / "two")
    assert all(i.status != "approximate" for i in res.items)
    for name, job in once.items():
        assert diff_jobs(job, twice[name]) == []


@pytest.mark.parametrize("single", [False, True])
def test_generated_jobs_round_trip_exactly(tmp_path, single):
    original = {j.job: j for j in jobs()}
    res, again = cycle(list(original.values()), tmp_path, single)
    statuses = {i.construct: i.status for i in res.items}
    assert statuses["step ranked"] == "placeholder"
    assert "approximate" not in statuses.values(), [
        i for i in res.items if i.status == "approximate"
    ]
    for name, job in original.items():
        assert diff_jobs(job, again[name]) == [], name
    assert rows(original["contoso-accounts"], DATA) == rows(again["contoso-accounts"], DATA)


def test_placeholder_keeps_the_sql_and_todos(tmp_path):
    job = jobs()[0]
    _, again = cycle([job], tmp_path)
    ranked = next(s for s in again["contoso-accounts"].steps if s.name == "ranked")
    assert "row_number() OVER" in ranked.sql


def test_approximate_constructs_keep_rows(tmp_path):
    from d365tool.jobs import load_job

    job = load_job(
        """
job: contoso-shapes
sources:
  a:
    type: csv
    path: ./a.csv
    columns: [k, v, w]
  b:
    type: csv
    path: ./b.csv
    columns: [k, x]
steps:
- name: picked
  sql: SELECT "k", "v" AS "value" FROM a WHERE "w" = 'y'
- name: joined
  sql: SELECT l."k", l."value", r."x" FROM picked l INNER JOIN b r ON l."k" = r."k"
- name: distinct_k
  sql: SELECT DISTINCT "k" FROM a
destinations:
- type: csv
  from: joined
  path: ./out.csv
  columns: {k: k, value: value, x: x}
- type: csv
  from: distinct_k
  path: ./k.csv
  columns: {k: k}
- entity: new_thing
  from: a
  action: create
  columns:
    new_k: k
    new_kind:
      value: fixed
"""
    )
    res, again = cycle([job], tmp_path)
    status = {i.construct: i.status for i in res.items}
    assert status["step joined"] == "approximate"  # sorts are added before the join
    assert status["step picked"] == "approximate"
    data = {
        "a": [
            {"k": "1", "v": "p", "w": "y"},
            {"k": "2", "v": "q", "w": "n"},
            {"k": "1", "v": "r", "w": "y"},
        ],
        "b": [{"k": "1", "x": "X1"}, {"k": "3", "x": "X3"}],
    }
    back = again["contoso-shapes"]
    kept = next(d for d in back.destinations if isinstance(d, DataverseDestination))
    assert kept.columns["new_kind"] == "new_kind"  # the constant became a computed column

    def files_only(j: Job) -> Job:
        dests = [d for d in j.destinations if not isinstance(d, DataverseDestination)]
        return j.model_copy(update={"destinations": dests})

    assert rows(files_only(job), data) == rows(files_only(back), data)
