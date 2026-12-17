"""Designer form for the adjust transform: pick lists from the rules table, save, preview."""

from __future__ import annotations

import pytest
from conftest import TOKEN
from designer_fixtures import write

from d365tool.jobs import load_job
from d365tool.jobs.models import Step
from d365tool.ui import stepforms

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}

LINES_CSV = (
    "sku,product_group,price\n101,Cream,2.00\n104,Cream,2.00\n201,Soap,1.175\n301,Brush,9.50\n"
)
RULES_CSV = (
    "product_group,item,increase_type,increase_value,rounding\n"
    "Cream,,percent,5,up\nCream,104,pence,6,\nSoap,,percent,0,half_up\n"
)

JOB = """\
job: contoso-prices
profile: dev
sources:
  rules:
    type: csv
    path: data/rules.csv
  lines:
    type: csv
    path: data/lines.csv
steps: []
destinations: []
"""


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


@pytest.fixture
def job_file(jobs_dir):
    write(jobs_dir, "data/lines.csv", LINES_CSV)
    write(jobs_dir, "data/rules.csv", RULES_CSV)
    return write(jobs_dir, "prices.yaml", JOB)


def panel(client) -> str:
    return client.get("/jobs/edit?job=prices.yaml&node=step:0&panel=1", headers=HX).text


def test_default_transform_is_valid_and_in_the_palette():
    groups = {t for _, items in stepforms.palette() for t, _ in items}
    assert "adjust" in groups
    t = stepforms.default_transform("adjust", ["rules", "lines"], ["sku", "group", "price"], set())
    assert t == {
        "type": "adjust",
        "input": "lines",
        "rules": "rules",
        "match": ["sku"],
        "value": "price",
    }
    Step.model_validate({"name": "s", "transform": t})


def test_adjust_form_save_and_preview(client, job_file):
    r = client.post("/jobs/add?job=prices.yaml&kind=transform&type=adjust", headers=HX)
    assert r.status_code == 204, r.text
    text = panel(client)
    # Pick lists offer the rules table's columns.
    assert 'name="t.am.rule"' in text and ">increase_type</option>" in text
    assert 'name="t.kind_column"' in text and "half even (1.165 to 1.16)" in text
    r = client.post(
        "/jobs/node?job=prices.yaml&node=step:0",
        data={
            "csrf": TOKEN,
            "f.name": "priced",
            "ttype": "adjust",
            "t.input": "lines",
            "t.rules": "rules",
            "t.am.rule": ["product_group", "item"],
            "t.am.in": ["product_group", "sku"],
            "t.value": "price",
            "t.output": "new_price",
            "t.specific_first": ["0", "1"],
            "t.on_tie": "error",
            "t.ignore_case": ["0", "1"],
            "t.kind_column": "increase_type",
            "t.amount_column": "increase_value",
            "t.rounding_column": "rounding",
            "t.rounding": "half_up",
            "t.step": "0.01",
            "t.amount_unit": "1",
            "t.ending": "",
            "t.keep_unmatched": ["0", "1"],
            "t.rule_column": "adjust_rule",
            "t.change_column": "adjust_change",
            "t.note_column": "adjust_note",
        },
        headers=HX,
    )
    assert r.status_code == 200 and "Saved." in r.text, r.text[:1500]
    t = load_job(job_file).steps[0].transform
    assert t.type == "adjust"
    assert t.match == {"product_group": "product_group", "item": "sku"}
    assert (t.kind_column, t.amount_column, t.rounding_column) == (
        "increase_type",
        "increase_value",
        "rounding",
    )
    assert t.output == "new_price" and t.step == 0.01 and t.unit_column is None
    text = panel(client)
    assert "selected>item</option>" in text
    assert "add_pct(" in text  # the generated SQL
    pv = client.post(
        "/jobs/preview?job=prices.yaml&node=step:0", data={"table": "priced"}, headers=H
    ).text
    assert "<th>new_price</th>" in pv and "<th>adjust_note</th>" in pv
    assert "<td>2.1</td>" in pv and "<td>2.06</td>" in pv and "<td>1.18</td>" in pv
    assert "product_group=Cream, item=104" in pv and "no rule" in pv


def test_same_names_save_as_a_list(client, job_file):
    form = {
        "t.input": "lines",
        "t.rules": "rules",
        "t.am.rule": ["product_group", ""],
        "t.am.in": ["product_group", ""],
        "t.value": "price",
        "t.specific_first": ["0"],
        "t.ignore_case": ["0", "1"],
        "t.keep_unmatched": ["0"],
        "t.step": "0.05",
        "t.ending": "0.99",
    }
    t = stepforms.parse_transform("adjust", form)
    assert t["match"] == ["product_group"]
    assert t["specific_first"] is False and t["keep_unmatched"] is False
    assert "ignore_case" not in t and t["step"] == 0.05 and t["ending"] == 0.99
    Step.model_validate({"name": "s", "transform": t})
