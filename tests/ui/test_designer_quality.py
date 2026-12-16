"""Designer forms for the slowly changing dimension, profile and net changes steps, and the
fuzzy lookup's confidence and per-column similarity settings."""

from __future__ import annotations

import pytest
from conftest import TOKEN
from designer_fixtures import write

from d365tool.jobs import load_job
from d365tool.ui import stepforms

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}

CUSTOMERS_CSV = "number,name,city\nC1,Contoso,Leeds\nC2,Fabrikam,York\nC3,Northwind,Hull\n"
DIM_CSV = "dim_id,number,name,city,current\n1,C1,Contoso,Leeds,1\n2,C2,Fabrikam,Selby,1\n"

JOB = """\
job: contoso-dims
profile: dev
sources:
  customers:
    type: csv
    path: data/customers.csv
  dim_customer:
    type: csv
    path: data/dim.csv
steps: []
destinations: []
"""


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


@pytest.fixture
def job_file(jobs_dir):
    write(jobs_dir, "data/customers.csv", CUSTOMERS_CSV)
    write(jobs_dir, "data/dim.csv", DIM_CSV)
    return write(jobs_dir, "dims.yaml", JOB)


def add(client, typ: str) -> None:
    r = client.post(f"/jobs/add?job=dims.yaml&kind=transform&type={typ}", headers=HX)
    assert r.status_code == 204, r.text


def panel(client) -> str:
    return client.get("/jobs/edit?job=dims.yaml&node=step:0&panel=1", headers=HX).text


def save(client, data: dict) -> str:
    r = client.post(
        "/jobs/node?job=dims.yaml&node=step:0", data={"csrf": TOKEN, **data}, headers=HX
    )
    assert r.status_code == 200
    return r.text


def preview(client, table: str) -> str:
    return client.post(
        "/jobs/preview?job=dims.yaml&node=step:0", data={"table": table}, headers=H
    ).text


def test_palette_has_the_quality_steps():
    groups = {g: [t for t, _ in items] for g, items in stepforms.palette()}
    assert "scd" in groups["Combine"] and "net_changes" in groups["Combine"]
    assert "profile" in groups["Data quality"]


def test_default_transforms_are_valid():
    from d365tool.jobs.models import Step

    for typ in ("scd", "profile", "net_changes"):
        t = stepforms.default_transform(typ, ["dim", "rows"], ["id", "name", "city"], set())
        Step.model_validate({"name": "s", "transform": t})


def test_scd_form(client, job_file):
    add(client, "scd")
    text = panel(client)
    assert 'name="t.sc.kind"' in text and "historical (type 2: new version)" in text
    text = save(
        client,
        {
            "f.name": "customer_dim",
            "ttype": "scd",
            "t.input": "customers",
            "t.dimension": "dim_customer",
            "t.keys": "number",
            "t.sc.col": ["name", "city"],
            "t.sc.kind": ["changing", "historical"],
            "t.current_column": "current",
            "t.current_value": "1",
            "t.expired_value": "0",
            "t.surrogate_key": "dim_id",
            "t.fixed_change": "error",
            "t.empty_as_null": ["0", "1"],
            "t.action_column": "_scd_action",
            "t.changes_column": "_changes",
        },
    )
    assert "Saved." in text, text[:1500]
    t = load_job(job_file).steps[0].transform
    assert (t.type, t.dimension, t.keys, t.columns) == (
        "scd",
        "dim_customer",
        ["number"],
        {"name": "changing", "city": "historical"},
    )
    assert (t.current_column, t.surrogate_key, t.fixed_change) == ("current", "dim_id", "error")
    assert 'value="current" selected' in panel(client) or "<option selected>current" in panel(
        client
    )
    pv = preview(client, "customer_dim__type2")
    assert "<code>customer_dim__type2</code>: 1 of 1 row" in pv and "<td>York</td>" in pv
    assert "C3" in preview(client, "customer_dim__new")


def test_profile_form_and_preview(client, job_file):
    add(client, "profile")
    assert "Columns to profile" in panel(client)
    text = save(
        client,
        {
            "f.name": "profiled",
            "ttype": "profile",
            "t.input": "customers",
            "t.top": "3",
            "t.patterns": "5",
            "t.keys": ["0", "1"],
            "t.dependencies": ["0"],
            "t.key_threshold": "1.0",
            "t.dependency_threshold": "0.95",
            "t.max_pair_columns": "12",
            "t.file": "out/profile.json",
        },
    )
    assert "Saved." in text, text[:1500]
    t = load_job(job_file).steps[0].transform
    assert (t.type, t.top, t.dependencies, t.file) == ("profile", 3, False, "out/profile.json")
    pv = preview(client, "profiled__columns")
    assert "<th>inferred_type</th>" in pv and "number" in pv


def test_net_changes_form(client, job_file):
    add(client, "net_changes")
    text = save(
        client,
        {
            "f.name": "changes",
            "ttype": "net_changes",
            "t.input": "customers",
            "t.keys": "number",
            "t.snapshot": "customers",
            "t.detect_deletes": ["0"],
            "t.trim": ["0", "1"],
            "t.normalize_numbers": ["0", "1"],
            "t.empty_as_null": ["0", "1"],
        },
    )
    assert "Saved." in text, text[:1500]
    t = load_job(job_file).steps[0].transform
    assert (t.keys, t.snapshot, t.detect_deletes) == (["number"], "customers", False)
    assert "<code>changes__inserted</code>: 3 of 3 rows" in preview(client, "changes__inserted")


def test_fuzzy_lookup_confidence_settings(client, job_file):
    add(client, "fuzzy_lookup")
    assert 'name="t.confidence_column"' in panel(client)
    text = save(
        client,
        {
            "f.name": "near",
            "ttype": "fuzzy_lookup",
            "t.input": "customers",
            "t.reference": "dim_customer",
            "t.m.in": "name",
            "t.m.ref": "name",
            "t.threshold": "0.8",
            "t.ignore_accents": ["0", "1"],
            "t.ignore_punctuation": ["0", "1"],
            "t.remove_suffixes": ["0", "1"],
            "t.score_column": "_Similarity",
            "t.confidence_column": "_Confidence",
            "t.similarity_prefix": "_Similarity_",
        },
    )
    assert "Saved." in text, text[:1500]
    t = load_job(job_file).steps[0].transform
    assert (t.score_column, t.confidence_column, t.similarity_prefix) == (
        "_Similarity",
        "_Confidence",
        "_Similarity_",
    )
    assert "<th>_Confidence</th>" in preview(client, "near")
