"""Numbers read from files compare as numbers; names YAML could read as booleans."""

from __future__ import annotations

import csv

import pytest
from pydantic import ValidationError

from d365tool.jobs import load_job
from d365tool.jobs.files import FileError, apply_types
from d365tool.jobs.io import JobDocument
from d365tool.jobs.models import CsvSource
from d365tool.jobs.runner import RunOptions, run_job

SPLIT_JOB = """
job: contoso-split
sources:
  orders: {type: csv, path: orders.csv}
steps:
- name: sized
  transform:
    type: conditional_split
    input: orders
    outputs:
    - {name: large, condition: "amount >= 10"}
destinations:
- {type: csv, from: sized.large, path: out/large.csv}
- {type: csv, from: sized.default, path: out/small.csv}
"""


def read(p):
    with p.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


async def test_split_on_text_numbers_compares_numerically(tmp_path, store, client, profile):
    (tmp_path / "orders.csv").write_text(
        "name,amount,code\nA,10,007\nB,25,010\nC,7,100\n", encoding="utf-8"
    )
    job = load_job(SPLIT_JOB)
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs")
    rep = await run_job(
        job, profile_name="dev", profile=profile, store=store, client=client, options=opts
    )
    assert rep.status == "ok", rep.errors
    large = read(tmp_path / "out" / "large.csv")
    assert [r["name"] for r in large] == ["A", "B"]
    assert [r["code"] for r in large] == ["007", "010"]  # ids keep their leading zeros
    assert [r["name"] for r in read(tmp_path / "out" / "small.csv")] == ["C"]


async def test_typed_sources_sort_numerically(tmp_path, store, client, profile):
    (tmp_path / "orders.csv").write_text(
        "name,amount,code,when\nA,10,007,2024-01-02\nB,9.5,010,2024-01-01\nC,100,100,\n",
        encoding="utf-8",
    )
    job = load_job(
        """
job: contoso-sort
sources:
  orders: {type: csv, path: orders.csv, infer_types: true, types: {when: date}}
steps:
- name: by_amount
  transform: {type: sort, input: orders, by: [amount]}
- name: top
  transform:
    type: aggregate
    input: orders
    aggregations: [{name: hi, function: max, column: amount}]
destinations:
- {type: csv, from: by_amount, path: out/sorted.csv}
- {type: csv, from: top, path: out/top.csv}
"""
    )
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs")
    rep = await run_job(
        job, profile_name="dev", profile=profile, store=store, client=client, options=opts
    )
    assert rep.status == "ok", rep.errors
    rows = read(tmp_path / "out" / "sorted.csv")
    assert [r["name"] for r in rows] == ["B", "A", "C"]
    assert [r["code"] for r in rows] == ["010", "007", "100"]  # leading zeros: stays text
    assert read(tmp_path / "out" / "top.csv") == [{"hi": "100.0"}]  # 9.5 made it real


def test_apply_types_rules():
    src = CsvSource(type="csv", path="x.csv", infer_types=True, types={"Flag": "boolean"})
    cols = ["n", "r", "zip", "mixed", "flag"]
    rows = [
        {"n": "1", "r": "2", "zip": "02134", "mixed": "1", "flag": "Yes"},
        {"n": "-3", "r": "2.5", "zip": "10001", "mixed": "x", "flag": ""},
        {"n": "", "r": "0.25", "zip": "", "mixed": "", "flag": "0"},
    ]
    out = apply_types(src, cols, rows)
    assert [r["n"] for r in out] == [1, -3, None]
    assert [r["r"] for r in out] == [2.0, 2.5, 0.25]
    assert [r["zip"] for r in out] == ["02134", "10001", ""]
    assert [r["mixed"] for r in out] == ["1", "x", ""]
    assert [r["flag"] for r in out] == [1, None, 0]
    bad = CsvSource(type="csv", path="x.csv", types={"n": "integer"})
    with pytest.raises(FileError, match="row 2, column n: 'abc' is not integer"):
        apply_types(bad, ["n"], [{"n": "4"}, {"n": "abc"}])
    with pytest.raises(FileError, match="no column nope"):
        apply_types(CsvSource(type="csv", path="x", types={"nope": "text"}), ["n"], [])
    untouched = [{"n": "007"}]
    assert apply_types(CsvSource(type="csv", path="x"), ["n"], untouched) == [{"n": "007"}]


def test_yes_no_on_off_names_stay_names():
    job = load_job(
        """
job: contoso-yaml
vars: {flag: yes, label: "yes"}
sources:
  on: {type: csv, path: a.csv}
steps:
- name: no
  transform:
    type: conditional_split
    input: on
    outputs: [{name: yes, condition: "TRUE"}]
    default_output: off
destinations:
- {type: csv, from: no.yes, path: out.csv, enabled: off}
"""
    )
    assert list(job.sources) == ["on"]
    assert job.steps[0].name == "no" and job.steps[0].outputs() == ["no", "no__yes", "no__off"]
    assert job.destinations[0].from_ == "no__yes" and job.destinations[0].enabled is False
    assert job.vars == {"flag": True, "label": "yes"}  # values keep reading yes as true


def test_boolean_names_get_a_clear_error():
    with pytest.raises(ValidationError, match="Put the name in quotes, e.g. name: 'true'"):
        load_job(
            "job: x\nsources: {a: {type: csv, path: a.csv}}\n"
            "steps:\n- {name: true, sql: SELECT 1}\n"
        )
    with pytest.raises(ValidationError, match="boolean false"):
        load_job(
            "job: x\nsources: {a: {type: csv, path: a.csv}}\nsteps:\n- name: s\n  transform:\n"
            "    {type: conditional_split, input: a, outputs: [{name: false, condition: '1'}]}\n"
        )


def test_designer_documents_keep_yes_as_a_name(tmp_path):
    doc = JobDocument.new(
        {
            "job": "contoso",
            "sources": {"a": {"type": "csv", "path": "a.csv"}},
            "steps": [{"name": "yes", "sql": "SELECT * FROM a"}],
        },
        tmp_path / "j.yaml",
    )
    job = doc.save()
    assert job.steps[0].name == "yes"
    assert load_job(tmp_path / "j.yaml").steps[0].name == "yes"
