from __future__ import annotations

import pytest
from designer_fixtures import CHAINED
from pydantic import ValidationError

from d365tool.jobs import load_job
from d365tool.jobs.io import (
    JobDocument,
    append_item,
    detect_indent,
    merge_into,
    rename_key,
    to_plain,
)


def test_untouched_document_is_byte_identical():
    assert JobDocument(CHAINED).text() == CHAINED


def test_edit_keeps_comments_key_order_and_styles():
    doc = JobDocument(CHAINED)
    d0 = doc.doc["destinations"][0]
    merge_into(d0, {"action": "upsert", "match": {"primary_key": "contactid"}})
    merge_into(d0["columns"], {"firstname": "firstname"})
    out = doc.text()
    assert out.startswith("# Contoso nightly people load\njob: contoso-people\n")
    assert "profile: dev   # the dev profile" in out
    assert "key_filter: {attribute: accountnumber, from: clean, column: company_no}" in out
    assert "    fetchxml: |-\n      <fetch>" in out
    keys = list(doc.doc["destinations"][0])
    assert keys == ["name", "entity", "from", "action", "columns", "errors", "match"]
    added = [x for x in out.splitlines() if x not in CHAINED.splitlines()]
    assert added == [
        "  action: upsert",
        "    firstname: firstname",
        "  match:",
        "    primary_key: contactid",
    ]
    assert doc.job().destinations[0].match.primary_key == "contactid"


def test_comment_before_next_key_stays_put_when_appending():
    doc = JobDocument(CHAINED)
    merge_into(doc.doc["sources"]["people"], {"trim": True})
    append_item(doc.doc["steps"], {"name": "extra", "sql": "SELECT 1 AS x"})
    out = doc.text()
    assert "    trim: true\n  # existing accounts, only those the file mentions\n  accounts:" in out
    assert "- name: extra\n  sql: SELECT 1 AS x\ndestinations:" in out


def test_rename_key_keeps_position():
    doc = JobDocument(CHAINED)
    rename_key(doc.doc["sources"], "people", "staff")
    assert list(doc.doc["sources"]) == ["staff", "accounts"]
    with pytest.raises(ValueError):
        rename_key(doc.doc["sources"], "staff", "accounts")


def test_save_validates_writes_atomically_and_keeps_backup(tmp_path):
    p = tmp_path / "job.yaml"
    p.write_text(CHAINED, newline="\n")
    doc = JobDocument.open(p)
    doc.doc["description"] = "Changed"
    job = doc.save()
    assert job.description == "Changed" and load_job(p).description == "Changed"
    assert (tmp_path / "job.yaml.bak").read_text() == CHAINED
    doc.doc["destinations"][0]["action"] = "explode"
    with pytest.raises(ValidationError):
        doc.save()
    assert load_job(p).description == "Changed"
    assert sorted(x.name for x in tmp_path.iterdir()) == [
        ".d365-history",
        "job.yaml",
        "job.yaml.bak",
    ]


def test_indented_sequences_keep_their_style():
    text = "job: x\nsteps:\n  - name: a\n    sql: SELECT 1 AS x\n"
    assert detect_indent(text) == (2, 4, 2)
    doc = JobDocument(text)
    doc.doc["steps"][0]["sql"] = "SELECT 2 AS x"
    assert doc.text() == text.replace("1 AS", "2 AS")


def test_new_document_and_plain_values():
    doc = JobDocument.new({"job": "n", "sources": {}, "steps": []})
    sources = doc.section("sources", type(doc.doc))
    merge_into(sources, {"a": {"type": "csv", "path": "x.csv"}})
    steps = doc.section("steps", list)
    append_item(steps, {"name": "s", "sql": "SELECT *\nFROM a"})
    out = doc.text()
    assert "sources:\n  a:\n    type: csv" in out and "  sql: |-\n    SELECT *\n    FROM a" in out
    assert to_plain(doc.doc)["steps"][0]["sql"] == "SELECT *\nFROM a"
    assert load_job(out).steps[0].name == "s"
