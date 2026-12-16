"""Quality gates (`checks:`), reconciliation and read-back verification."""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta

import pytest
import respx
from relfixtures import FakeServer, job_yaml, metadata

from d365tool.jobs import load_job
from d365tool.jobs.checks import run_check
from d365tool.jobs.models import Check
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.jobs.sqlfuncs import connect
from d365tool.store import Store


@pytest.fixture
def server():
    fake = FakeServer(30, page=10)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        fake.install(router)
        yield fake


@pytest.fixture
def meta():
    return metadata()


def go(job, store, client, profile, tmp_path, meta, **kw):
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", **kw)
    return run_job(
        job,
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=opts,
        metadata=meta,
    )


@pytest.fixture
def con():
    c = connect(":memory:")
    c.execute("CREATE TABLE people (id, name, email, kind, joined)")
    now = datetime.now(UTC)
    rows = [
        (1, "Ann", "ann@contoso.com", "A", (now - timedelta(hours=1)).isoformat()),
        (2, "Bob", "", "B", (now - timedelta(days=3)).isoformat()),
        (3, "Cy", "cy@contoso.com", "Z", (now - timedelta(days=9)).isoformat()),
        (3, None, "cy@contoso.com", "A", None),
    ]
    c.executemany("INSERT INTO people VALUES (?,?,?,?,?)", rows)
    c.execute("CREATE TABLE kinds (code)")
    c.executemany("INSERT INTO kinds VALUES (?)", [("a",), ("B",)])
    yield c
    c.close()


CASES = [
    ({"type": "row_count", "min": 1, "max": 4}, True, 0),
    ({"type": "row_count", "min": 5}, False, 0),
    ({"type": "not_null", "columns": ["id", "kind"]}, True, 0),
    ({"type": "not_null", "columns": ["name", "email"]}, False, 2),
    ({"type": "unique", "columns": ["name"]}, True, 0),
    ({"type": "unique", "columns": ["id"]}, False, 2),
    ({"type": "unique", "columns": ["id", "email"]}, False, 2),
    ({"type": "accepted_values", "column": "kind", "values": ["A", "B", "Z"]}, True, 0),
    ({"type": "accepted_values", "column": "kind", "values": ["A", "B"]}, False, 1),
    ({"type": "accepted_values", "column": "id", "values": [1, 2, 3]}, True, 0),
    ({"type": "references", "column": "kind", "to": "kinds.code"}, False, 1),
    ({"type": "expression", "expression": "[id] > 0 && [id] < 4"}, True, 0),
    ({"type": "expression", "expression": "[id] < @limit"}, False, 2),
    ({"type": "sql", "sql": "SELECT * FROM people WHERE id > 10"}, True, 0),
    ({"type": "sql", "sql": "SELECT * FROM people WHERE email LIKE '%contoso%'"}, False, 3),
    ({"type": "freshness", "column": "joined", "max_age": "2h"}, True, 0),
    ({"type": "freshness", "column": "joined", "max_age": "30m"}, False, 0),
]


@pytest.mark.parametrize(("spec", "passed", "failing"), CASES)
def test_check_types(con, tmp_path, spec, passed, failing):
    res = run_check(
        con,
        Check.model_validate(spec),
        node="step:people",
        table="people",
        vars={"limit": 3},
        sample_dir=tmp_path,
    )
    assert res.passed is passed, res.message
    assert res.failing == failing


def test_check_sample_and_bad_column(con, tmp_path):
    res = run_check(
        con,
        Check(type="not_null", columns=["email"], sample=5, name="emails"),
        node="source:people",
        table="people",
        vars={},
        sample_dir=tmp_path,
    )
    assert not res.passed and res.sample_file
    with open(res.sample_file, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["name"] for r in rows] == ["Bob"]
    bad = run_check(con, Check(type="unique", columns=["nope"]), node="x", table="people", vars={})
    assert not bad.passed and "could not run" in bad.message


def test_check_model_needs_its_settings():
    with pytest.raises(ValueError, match="needs column and values"):
        Check(type="accepted_values", column="x")
    with pytest.raises(ValueError, match="max_age"):
        Check(type="freshness", column="d", max_age="soon")
    with pytest.raises(ValueError, match="table.column"):
        Check(type="references", column="x", to="other")


CHECKS = """    checks:
    - {type: row_count, min: 1}
    - {type: unique, columns: [accountnumber], severity: warn}
    - {type: expression, expression: 'LEN([name]) > 50', sample: 3, name: long_names}
"""


async def test_error_check_blocks_every_write(store, client, profile, tmp_path, server, meta):
    rep = await go(load_job(job_yaml(checks=CHECKS)), store, client, profile, tmp_path, meta)
    assert rep.status == "failed"
    assert server.create_calls == 0, "nothing is written after a failed error check"
    assert not rep.destinations
    by = {c.check: c for c in rep.checks}
    assert by["row_count"].passed and by["unique(accountnumber)"].passed
    assert not by["long_names"].passed and by["long_names"].failing == 30
    assert by["long_names"].sample_file and "sample:" in rep.errors[0]
    assert rep.errors[0].startswith("check long_names on accounts")


async def test_dry_run_reports_failed_checks_and_carries_on(
    store, client, profile, tmp_path, server, meta
):
    rep = await go(
        load_job(job_yaml(checks=CHECKS)), store, client, profile, tmp_path, meta, dry_run=True
    )
    assert rep.status == "failed"
    assert rep.destinations and rep.destinations[0].status == "planned"
    assert any("long_names" in e for e in rep.errors)


async def test_warn_check_and_job_level_check(store, client, profile, tmp_path, server, meta):
    text = job_yaml(
        checks="""    checks:
    - {type: row_count, max: 5, severity: warn}
"""
    )
    text += """checks:
- {type: sql, sql: "SELECT * FROM people p JOIN accounts a ON a.name = p.lastname WHERE 0"}
- {type: references, table: people, column: lastname, to: accounts.name}
"""
    rep = await go(load_job(text), store, client, profile, tmp_path, meta)
    assert rep.status == "ok", rep.errors
    assert any("row_count" in w for w in rep.warnings)
    job_checks = [c for c in rep.checks if c.node == "job"]
    assert len(job_checks) == 2 and all(c.passed for c in job_checks)
    assert len(server.contacts) == 30


async def test_reconciliation_flags_an_unaccounted_row(
    store, client, profile, tmp_path, server, meta, monkeypatch
):
    real = Store.write_ops

    def lossy(self, run_id):
        return real(self, run_id)[:-1]

    monkeypatch.setattr(Store, "write_ops", lossy)
    rep = await go(load_job(job_yaml()), store, client, profile, tmp_path, meta)
    d = rep.destinations[0]
    assert d.reconciled is False and rep.reconciled is False
    assert d.reconciliation["not_sent"] == 1
    assert rep.status == "failed"
    assert any("reconciliation failed" in e for e in rep.errors)


async def test_reconciliation_counts_filtered_rows(store, client, profile, tmp_path, server, meta):
    text = job_yaml().replace(
        "  from: people\n", "  from: people\n  when: lastname < 'Contoso 000010'\n"
    )
    rep = await go(load_job(text), store, client, profile, tmp_path, meta)
    d = rep.destinations[0]
    assert rep.status == "ok", rep.errors
    assert d.reconciliation == {
        "input": 30,
        "filtered": 20,
        "written": 10,
        "unchanged": 0,
        "skipped": 0,
        "rejected": 0,
        "not_sent": 0,
        "expected_outcomes": 10,
        "stored_outcomes": 10,
    }


async def test_verify_reads_back_what_was_written(store, client, profile, tmp_path, server, meta):
    extra = "  verify: {count: true, sample: 3}\n"
    rep = await go(load_job(job_yaml(extra_dest=extra)), store, client, profile, tmp_path, meta)
    d = rep.destinations[0]
    assert rep.status == "ok", rep.errors
    assert d.verify == {
        "present": 30,
        "missing": 0,
        "deleted_still_there": 0,
        "sampled": 3,
        "differences": [],
    }


async def test_verify_reports_missing_and_changed_records(
    store, client, profile, tmp_path, server, meta
):
    def tamper(n: int) -> None:
        if n == 3:
            ids = list(server.contacts)
            del server.contacts[ids[-1]]
            server.contacts[ids[0]]["lastname"] = "Changed by a plug-in"

    server.after_create = tamper
    extra = "  verify: {count: true, sample: 2}\n"
    rep = await go(load_job(job_yaml(extra_dest=extra)), store, client, profile, tmp_path, meta)
    d = rep.destinations[0]
    assert d.verify["missing"] == 1
    assert d.verify["differences"][0]["attribute"] == "lastname"
    assert rep.status == "failed" and any("verify:" in e for e in rep.errors)


async def test_validate_reports_bad_checks(tmp_path):
    from d365tool.jobs.validate import validate_job

    text = """
job: contoso-check
sources:
  people:
    type: csv
    path: ./people.csv
    columns: [id, name]
    checks:
    - {type: not_null, columns: [id, nope]}
    - {type: expression, expression: '[missing] > 1'}
    - {type: references, column: id, to: ghosts.id}
steps:
- name: ids
  sql: SELECT id FROM people
  checks:
  - {type: sql, sql: SELECT * FROM ids WHERE bogus = 1}
  - {type: unique, columns: [id]}
checks:
- {type: row_count, min: 1}
"""
    (tmp_path / "people.csv").write_text("id,name\n1,Contoso\n", encoding="utf-8")
    findings = await validate_job(load_job(text), base_dir=tmp_path)
    errors = {(f.where, f.message.split(":")[0]) for f in findings if f.level == "error"}
    msgs = " | ".join(f"{f.where}: {f.message}" for f in findings if f.level == "error")
    assert "column(s) not in people" in msgs and "nope" in msgs
    assert "unknown column [missing]" in msgs
    assert "unknown table(s) ghosts" in msgs
    assert "sql: no such column: bogus" in msgs
    assert "needs `table`" in msgs
    assert not any("unique(id)" in w for w, _ in errors)
