from __future__ import annotations

import pytest
from connfixtures import metadata

from d365tool.jobs import load_job
from d365tool.jobs.validate import validate_job
from d365tool.metadata.models import UnknownEntityError

JOB = """
job: mixed
profile: dev
vars: {since: "2024-01-01"}
sources:
  changes: {type: dataverse_changes, entity: contact, columns: [contactid, firstname]}
  history: {type: dataverse_audit, entity: contact, since: ":since", until: "not a date"}
  attrs: {type: dataverse_metadata, kind: attributes, entities: [contact]}
  api: {type: http, url: "https://api.contoso.com/v1/x", columns: [id, name]}
  db: {type: sqlserver, connection: "Server=x", query: "SELECT Id, Name FROM t WHERE a = ?"}
steps:
  - name: joined
    sql: |
      SELECT c.contactid, h.old_value, d.id AS gone, a.attribute_type
      FROM changes c
      LEFT JOIN history h ON h.record_id = c.contactid
      LEFT JOIN changes__deleted d ON d.id = c.contactid
      LEFT JOIN attrs a ON a.logical_name = h.attribute
  - name: bad
    sql: SELECT h.nope FROM history h
destinations:
  - {type: http, name: sent, from: api, url: "https://api.contoso.com/v1/y", columns: {k: missing}}
  - {type: sqlserver, from: db, connection: "Server=x", table: T, mode: upsert, keys: [Code]}
  - {type: csv, from: sent, path: out.csv, columns: {s: _status}}
"""


async def test_offline_structure(tmp_path):
    findings = await validate_job(load_job(JOB), base_dir=tmp_path)
    msgs = [str(f) for f in findings]
    errors = [m for m in msgs if m.startswith("error")]
    assert any("step bad" in m and "nope" in m for m in errors)
    assert any("not a date" in m for m in errors)
    assert any("column(s) not in 'api': missing" in m for m in errors)
    assert any("upsert key column(s) not written: Code" in m for m in errors)
    assert not any("step joined" in m for m in msgs)
    assert any("placeholders, 0 params" in m for m in msgs)
    # `_status` is an output column of a named HTTP destination.
    assert not any("_status" in m for m in errors)


async def test_live_change_tracking_and_entities(tmp_path):
    meta = metadata()

    async def entity_of(n):
        try:
            return meta.get_entity(n)
        except UnknownEntityError:
            return None

    job = load_job(
        """
job: live
profile: dev
sources:
  a: {type: dataverse_changes, entity: account, columns: [name, nope]}
  b: {type: dataverse_audit, entity: nothing}
  c: {type: dataverse_metadata, kind: keys, entities: [contact, ghost]}
  d: {type: dataverse, profile: prod, fetchxml: "<fetch><entity name='contact'/></fetch>"}
"""
    )
    msgs = [str(f) for f in await validate_job(job, base_dir=tmp_path, entity_of=entity_of)]
    assert "error: source a: change tracking is not enabled on account" in msgs
    assert "error: source a: account has no attribute 'nope'" in msgs
    assert "error: source b: no entity 'nothing'" in msgs
    assert "error: source c: no entity 'ghost'" in msgs
    assert any("profile overrides (prod)" in m for m in msgs)


@pytest.mark.parametrize(
    "bad, msg",
    [
        ("{type: csv}", "exactly one of path or files"),
        ("{type: csv, path: a.csv, files: '*.csv'}", "exactly one of path or files"),
        ("{type: dataverse_metadata, kind: attributes}", "needs `entities`"),
        ("{type: http, url: x, pagination: {kind: offset, param: skip}}", "needs `size`"),
        ("{type: sqlserver, connection: x, query: q, auth: sql}", "needs user and password"),
    ],
)
def test_model_errors(bad, msg):
    with pytest.raises(ValueError, match=msg):
        load_job(f"job: x\nsources:\n  s: {bad}\n")


def test_deleted_table_name_is_reserved():
    with pytest.raises(ValueError, match="duplicate table name"):
        load_job(
            "job: x\nsources:\n  c: {type: dataverse_changes, entity: contact}\n"
            "steps:\n  - {name: c__deleted, sql: SELECT 1}\n"
        )
