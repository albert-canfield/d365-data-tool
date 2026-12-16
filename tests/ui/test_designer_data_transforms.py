"""Designer forms for the data transforms: palette, saving the row editors with their
settings, previews of extra outputs, and steps that can't become plain SQL."""

from __future__ import annotations

import pytest
from conftest import TOKEN
from designer_fixtures import write

from d365tool.jobs import load_job
from d365tool.ui import stepforms

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}

ORDERS_CSV = (
    "order_id,customer,email,region,amount\n"
    "1,Contoso,ann@contoso.com,North,120\n"
    "2,Fabrikam,not-an-email,South,30\n"
    "3,Contoso Ltd,bob@contoso.com,South,75\n"
)
ACCOUNTS_CSV = "accountid,name,region\na1,Contoso Limited,North\na2,Fabrikam,South\n"

JOB = """\
job: contoso-quality
profile: dev
sources:
  orders:
    type: csv
    path: data/orders.csv
  accounts:
    type: csv
    path: data/accounts.csv
steps: []
destinations: []
"""


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


@pytest.fixture
def job_file(jobs_dir):
    write(jobs_dir, "data/orders.csv", ORDERS_CSV)
    write(jobs_dir, "data/accounts.csv", ACCOUNTS_CSV)
    return write(jobs_dir, "quality.yaml", JOB)


def add(client, typ: str) -> None:
    r = client.post(f"/jobs/add?job=quality.yaml&kind=transform&type={typ}", headers=HX)
    assert r.status_code == 204, r.text


def save(client, data: dict) -> str:
    r = client.post(
        "/jobs/node?job=quality.yaml&node=step:0", data={"csrf": TOKEN, **data}, headers=HX
    )
    assert r.status_code == 200
    return r.text


def test_palette_groups_the_new_transforms(client, job_file):
    groups = dict(stepforms.palette())
    assert [t for t, _ in groups["Data quality"]] == [
        "validate",
        "mask",
        "fuzzy_lookup",
        "fuzzy_group",
        "profile",
    ]
    r = client.get("/jobs/edit?job=quality.yaml")
    assert "Data quality" in r.text and "kind=transform&amp;type=compare" in r.text.replace(
        "&type", "&amp;type"
    )


def test_mask_form_rows_with_settings(client, job_file):
    add(client, "mask")
    panel = client.get("/jobs/edit?job=quality.yaml&node=step:0&panel=1", headers=HX)
    assert 'name="t.mk.strategy"' in panel.text and "fake email" in panel.text
    text = save(
        client,
        {
            "f.name": "masked",
            "ttype": "mask",
            "t.input": "orders",
            "t.mk.col": ["email", "customer", "amount"],
            "t.mk.strategy": ["fake_email", "partial", "random_number_in_range"],
            "t.mk.opts": ["keep_domain: true", "keep_first: 2, mask_char: '#'", "min: 1, max: 9"],
            "t.seed": "@mask_seed",
        },
    )
    assert "Saved." in text, text[:1500]
    t = load_job(job_file).steps[0].transform
    assert [(c.column, c.strategy) for c in t.columns] == [
        ("email", "fake_email"),
        ("customer", "partial"),
        ("amount", "random_number_in_range"),
    ]
    assert t.columns[0].keep_domain and t.columns[1].mask_char == "#" and t.columns[2].max == 9
    assert t.seed == "@mask_seed"
    # The settings come back in the form.
    panel = client.get("/jobs/edit?job=quality.yaml&node=step:0&panel=1", headers=HX)
    assert 'value="keep_domain: true"' in panel.text
    bad = save(
        client,
        {
            "f.name": "masked",
            "ttype": "mask",
            "t.input": "orders",
            "t.mk.col": "email",
            "t.mk.strategy": "redact",
            "t.mk.opts": "text: [x",
        },
    )
    assert "expected &#39;name: value, name: value&#39;" in bad or "name: value" in bad


def test_validate_form_and_outputs_preview(client, job_file):
    add(client, "validate")
    text = save(
        client,
        {
            "f.name": "checked",
            "ttype": "validate",
            "t.input": "orders",
            "t.rule.col": ["email", "amount"],
            "t.rule.rule": ["email", "range"],
            "t.rule.opts": ["", "min: 50"],
        },
    )
    assert "Saved." in text, text[:1500]
    rules = load_job(job_file).steps[0].transform.rules
    assert [(r.column, r.rule, r.min) for r in rules] == [
        ("email", "email", None),
        ("amount", "range", 50),
    ]
    r = client.post(
        "/jobs/preview?job=quality.yaml&node=step:0", data={"table": "checked__invalid"}, headers=H
    )
    assert "<code>checked__invalid</code>: 1 of 1 row " in r.text and "<th>_errors</th>" in r.text


def test_compare_and_fuzzy_lookup_forms(client, job_file):
    add(client, "compare")
    panel = client.get("/jobs/edit?job=quality.yaml&node=step:0&panel=1", headers=HX)
    assert "Compare with" in panel.text and "Generated SQL" in panel.text
    text = save(
        client,
        {
            "f.name": "near",
            "ttype": "fuzzy_lookup",
            "t.input": "orders",
            "t.reference": "accounts",
            "t.m.in": "customer",
            "t.m.ref": "name",
            "t.m.w": "",
            "t.b.in": "region",
            "t.b.ref": "region",
            "t.threshold": "0.7",
            "t.method": "combined",
            "t.top": "1",
            "t.ignore_accents": ["0", "1"],
            "t.ignore_punctuation": ["0", "1"],
            "t.remove_suffixes": ["0", "1"],
            "t.prefix": "ref_",
            "t.score_column": "_score",
        },
    )
    assert "Saved." in text, text[:1500]
    t = load_job(job_file).steps[0].transform
    assert (t.type, t.match, t.block, t.threshold) == (
        "fuzzy_lookup",
        {"customer": "name"},
        {"region": "region"},
        0.7,
    )
    pv = client.post("/jobs/preview?job=quality.yaml&node=step:0", headers=H)
    assert "<code>near</code>: 3 of 3 rows" in pv.text and "<th>ref_accountid</th>" in pv.text
    assert "a1" in pv.text
    # Fuzzy matching runs Python, so it can't become a plain SQL step.
    r = client.post("/jobs/step/to-sql?job=quality.yaml&node=step:0", headers=HX)
    assert "runs Python" in r.text
    assert load_job(job_file).steps[0].transform is not None


def test_expression_help_lists_new_functions(client, job_file):
    add(client, "derived_column")
    panel = client.get("/jobs/edit?job=quality.yaml&node=step:0&panel=1", headers=HX)
    for fn in ("REGEX_REPLACE", "PROPER", "FORMAT_DATE", "TZ_CONVERT", "UUID5", "JSON_VALUE"):
        assert f">{fn}</button>" in panel.text, fn
    ok = client.post(
        "/jobs/expr/check?job=quality.yaml&node=step:0",
        data={"t.col.expr": "PROPER(REMOVE_ACCENTS([customer]))", "t.input": "orders"},
        headers=H,
    )
    assert "OK" in ok.text and "proper(remove_accents(" in ok.text.replace("&#34;", '"')
