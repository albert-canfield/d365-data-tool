from __future__ import annotations

import sqlite3

import pytest
from pydantic import ValidationError

from d365tool.jobs import (
    DataverseDestination,
    FileDestination,
    Job,
    dump_job,
    load_job,
    sql_tables,
)
from d365tool.jobs.sqlfuncs import findstring, register, tokencount
from d365tool.write import Action, WriteSpec

PLAN_EXAMPLE = """
job: load-contacts-from-crm-export
profile: dev

sources:
  raw_contacts:
    type: csv
    path: ./input/contacts.csv
  existing_accounts:
    type: dataverse
    sql: SELECT accountid, accountnumber FROM account WHERE statecode = 0

steps:
  - name: clean
    sql: |
      SELECT trim(first) AS firstname,
             trim(last)  AS lastname,
             lower(email) AS emailaddress1,
             company_no  AS account_no,
             tier
      FROM raw_contacts
      WHERE email IS NOT NULL

destinations:
  - entity: contact
    from: clean
    action: upsert
    match:
      alternate_key: emailaddress1   # or: fields: [emailaddress1]
    columns:
      firstname: firstname
      lastname: lastname
      emailaddress1: emailaddress1
      parentcustomerid:
        lookup: { entity: account, by: accountnumber, value: account_no }
        on_missing: skip_row       # like KingswaySoft "skip if lookup fails"
      new_tier:
        optionset: { from_label: tier, on_unknown: error }
    options:
      batch_size: 100
      concurrency: auto            # backs off on 429
      ignore_unchanged: true
      ignore_nulls: true
      bypass: [custom_sync, power_automate]
    errors:
      mode: redirect
      file: ./out/contacts_rejected.csv
"""

EXTENDED = """
job: chained
profile: <set me>
enabled: false
after: [other-job]
vars: {batch: B1}
sources:
  lines:
    type: dataverse
    fetchxml: |
      <fetch><entity name="new_subscriptionline"><attribute name="new_subscriptionlineid" />
      </entity></fetch>
  coupons:
    type: dataverse
    fetchxml: <fetch><entity name="new_coupon" /></fetch>
    key_filter: {attribute: new_subscriptionline, from: created, column: new_subscriptionlineid}
steps:
  - name: priced
    sql: SELECT *, 1.5 AS price, :batch AS batch FROM lines
  - name: joined
    sql: |
      WITH c AS (SELECT * FROM coupons)
      SELECT p.*, c.statecode FROM created p LEFT JOIN c ON c.new_subscriptionline = p.rid
destinations:
  - name: created
    entity: new_subscriptionline
    from: priced
    action: create
    columns: {new_unitprice: price, new_name: {value: fixed}, new_total: {expression: price * 2}}
    output: {record_id: rid, is_new: new}
    errors: {mode: redirect}
  - type: xlsx
    from: created_errors
    path: ./errors.xlsx
    mode: append
    columns: {Error: ErrorMessage}
  - entity: new_coupon
    from: joined
    when: statecode = 1
    action: upsert
    match: {primary_key: new_couponid}
post:
  - {action: rename, from: ./x.partial, to: ./x, overwrite: true}
todo:
  - {component: Script, kind: script, reason: rewrite by hand, file: scripts/x.cs}
"""


def test_plan_example_round_trips():
    job = load_job(PLAN_EXAMPLE)
    again = load_job(dump_job(job))
    assert again == job
    dest = job.destinations[0]
    assert isinstance(dest, DataverseDestination)
    assert dest.columns["parentcustomerid"].lookup.entity == "account"
    assert dest.columns["new_tier"].optionset.from_label == "tier"
    assert job.problems() == []
    assert job.execution_order() == ["raw_contacts", "existing_accounts", "clean", "dest[0]"]


def test_extended_job_round_trips_and_orders_by_reads():
    job = load_job(EXTENDED)
    assert load_job(dump_job(job, header="generated\nline two")) == job
    assert isinstance(job.destinations[1], FileDestination)
    assert job.problems() == []
    order = job.execution_order()
    assert order.index("dest[0]") < order.index("coupons") < order.index("joined")
    assert order.index("dest[0]") < order.index("dest[1]")
    assert "created_errors" in job.tables()


def test_dump_writes_header_and_block_sql():
    text = dump_job(load_job(EXTENDED), header="Imported\nsecond")
    assert text.startswith("# Imported\n# second\n\njob: chained")
    assert "sql: |-\n" in text or "sql: |\n" in text
    assert "type: dataverse" not in text.split("destinations:")[1].split("- type: xlsx")[0]


def test_load_from_path(tmp_path):
    p = tmp_path / "job.yaml"
    p.write_text(PLAN_EXAMPLE)
    assert load_job(p).job == "load-contacts-from-crm-export"
    assert load_job(str(p)).job == "load-contacts-from-crm-export"


@pytest.mark.parametrize(
    "patch",
    [
        {"sources": {"s": {"type": "dataverse", "sql": "x", "fetchxml": "<fetch/>"}}},
        {"sources": {"s": {"type": "dataverse"}}},
        {"sources": {"bad name": {"type": "csv", "path": "a.csv"}}},
        {"steps": [{"name": "a", "sql": "SELECT 1"}, {"name": "A", "sql": "SELECT 2"}]},
        {"destinations": [{"entity": "x", "from": "a", "action": "merge"}]},
        {
            "destinations": [
                {
                    "entity": "x",
                    "from": "a",
                    "action": "create",
                    "columns": {"a": {"value": 1, "column": "b"}},
                }
            ]
        },
        {
            "destinations": [
                {
                    "entity": "x",
                    "from": "a",
                    "action": "update",
                    "match": {"primary_key": "xid", "fields": ["a"]},
                }
            ]
        },
        {
            "destinations": [
                {"entity": "x", "from": "a", "action": "create", "options": {"concurrency": 500}}
            ]
        },
        {"unknown_key": 1},
    ],
)
def test_invalid_jobs_are_rejected(patch):
    with pytest.raises(ValidationError):
        Job.model_validate({"job": "j", **patch})


def test_problems_report_unknown_tables_and_cycles():
    job = Job.model_validate(
        {
            "job": "j",
            "steps": [
                {"name": "a", "sql": "SELECT * FROM b"},
                {"name": "b", "sql": "SELECT * FROM a"},
                {"name": "c", "sql": "SELECT * FROM nowhere"},
            ],
            "destinations": [{"entity": "x", "from": "missing", "action": "create"}],
        }
    )
    probs = job.problems()
    assert "step c: unknown table 'nowhere'" in probs
    assert "destinations[0]: unknown table 'missing'" in probs
    job.steps.pop()
    job.destinations.clear()
    assert any(p.startswith("cycle:") for p in job.problems())


def test_unparsable_sql_is_a_problem():
    job = Job.model_validate({"job": "j", "steps": [{"name": "a", "sql": "SELEC oops FROM"}]})
    assert job.problems()


def test_sql_tables_ignores_ctes():
    assert sql_tables("WITH x AS (SELECT * FROM a) SELECT * FROM x JOIN b ON 1") == {"a", "b"}


def test_sql_tables_ignores_table_valued_functions():
    sql = (
        "SELECT r.id, (SELECT json_extract(j.value, '$.price') FROM json_each(r.reply) j) AS price "
        "FROM results r JOIN json_tree(r.reply) t ON 1"
    )
    assert sql_tables(sql) == {"results"}


def test_destination_converts_to_write_spec():
    job = load_job(PLAN_EXAMPLE)
    plain = job.destinations[0].model_copy(
        update={"columns": {"firstname": "first", "emailaddress1": "email"}}
    )
    spec = plain.to_write_spec(job="contacts")
    assert isinstance(spec, WriteSpec)
    assert spec.action == Action.UPSERT
    assert spec.columns == {"first": "firstname", "email": "emailaddress1"}
    assert spec.match.alternate_key == ["emailaddress1"]
    assert spec.errors.mode == "redirect"
    assert [b.value for b in spec.options.bypass] == ["custom_sync", "power_automate"]
    with pytest.raises(ValueError, match="plain column"):
        job.destinations[0].to_write_spec()


def test_sqlfuncs():
    assert findstring("a-b-c", "-", 2) == 4
    assert findstring("a-b", "-", 3) == 0
    assert tokencount("a||b|c", "|") == 3
    con = sqlite3.connect(":memory:")
    register(con)
    row = con.execute(
        "SELECT ceiling(1.2), floor(-1.2), findstring('x-y', '-', 1), ceiling(NULL), "
        "replicate('ab', 2), reverse('abc'), sign(-3), power(2, 3)"
    ).fetchone()
    assert row == (2, -2, 2, None, "abab", "cba", -1, 8.0)
