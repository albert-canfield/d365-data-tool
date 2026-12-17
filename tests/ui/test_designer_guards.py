"""The app and guards: the destination panel's Guards editor (rendered, saved, errors), the
task view and run page with guard results, and the reviewed plan's confirmation."""

from __future__ import annotations

import json
import re
import uuid

import httpx
import pytest
from conftest import BASE, TOKEN
from designer_fixtures import SIMPLE, wait_task, write
from engine.fixtures import ENTITY_LIST, mock_contact_metadata
from test_runs_control import REPORT, job_run_with_report

from d365tool.config import AuthMode, Profile, save_profiles
from d365tool.jobs import load_job
from d365tool.ui import guardforms
from d365tool.ui.forms import FormErrors

HX = {"X-CSRF-Token": TOKEN, "HX-Request": "true"}
H = {"X-CSRF-Token": TOKEN}

JOB = """\
# Contoso price load
job: contoso-prices
profile: dev   # the dev profile
sources:
  input:
    type: csv
    path: data/prices.csv
destinations:
# prices go to Dataverse
- name: prices
  entity: product
  from: input
  action: update
  match: {primary_key: productid}
  columns:
    productid: id
    price: price
  guards:
  - {field: price, min: 0.05, max_change_pct: 10, on_fail: review}   # no big jumps
"""


@pytest.fixture
def world(offline):
    offline.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    mock_contact_metadata(offline, BASE)
    return offline


@pytest.fixture
def job(jobs_dir, offline):
    write(jobs_dir, "data/prices.csv", "id,price\n1,2\n")
    return write(jobs_dir, "prices.yaml", JOB)


def rows(*guards: dict[str, str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {f"gd.{f}": [] for f in guardforms.FIELDS}
    for g in guards:
        for f in guardforms.FIELDS:
            out[f"gd.{f}"].append(g.get(f, "field" if f == "kind" else ""))
    return {"gd.present": ["1"], **out}


DEST = {
    "csrf": TOKEN,
    "type": "dataverse",
    "f.name": "prices",
    "f.entity": "product",
    "f.from": "input",
    "f.action": "update",
    "f.match.primary_key": "productid",
}


def test_the_destination_panel_has_a_guards_section(client, job):
    t = client.get("/jobs/edit?job=prices.yaml&node=dest:0&panel=1", headers=HX).text
    assert 'name="gd.present"' in t and "guards-ed" in t and "<legend>Guards" in t
    assert 'name="gd.min" value="0.05"' in t and 'name="gd.max_change_pct" value="10"' in t
    assert '<option value="review" selected>' in t
    assert "price: min 0.05, max_change_pct 10 → review" in t
    assert 'name="f.guards' not in t


TOTAL = "sum_change: {field: price, max: 5000}\noutliers: {field: price, change_vs_median: 5}"


def test_saving_guards_keeps_comments(client, job):
    form = {
        **DEST,
        **rows(
            {"field": "price", "min": "0.05", "max_change_pct": "10", "direction": "no_decrease",
             "decimals": "2", "when": "was < 0.25", "on_fail": "clamp"},
            {"kind": "expression", "expression": "new_price >= 0", "on_fail": "warn"},
            {"kind": "total", "on_fail": "stop", "total": TOTAL},
        ),
    }  # fmt: skip
    r = client.post("/jobs/node?job=prices.yaml&node=dest:0", data=form, headers=HX)
    assert r.status_code == 200 and "Saved." in r.text, r.text
    text = job.read_text()
    assert text.splitlines()[0] == "# Contoso price load" and "# prices go to Dataverse" in text
    guards = load_job(job).destinations[0].guards
    assert [g.kind for g in guards] == ["field", "expression", "total"]
    first = guards[0]
    assert (first.min, first.max_change_pct, first.no_decrease, first.decimals) == (
        0.05,
        10,
        True,
        2,
    )
    assert first.when == "was < 0.25" and first.on_fail == "clamp"
    assert guards[2].total.sum_change.max == 5000 and guards[2].total.outliers.change_vs_median == 5


def test_blank_rows_remove_the_guards_and_other_forms_keep_them(client, job):
    r = client.post("/jobs/node?job=prices.yaml&node=dest:0", data=DEST, headers=HX)
    assert "Saved." in r.text, r.text
    assert len(load_job(job).destinations[0].guards) == 1
    r = client.post("/jobs/node?job=prices.yaml&node=dest:0", data={**DEST, **rows({})}, headers=HX)
    assert "Saved." in r.text, r.text
    assert "guards" not in job.read_text()


@pytest.mark.parametrize(
    "row, message",
    [
        ({"field": "price", "min": "cheap"}, "Guard 1 min: &#39;cheap&#39; is not a number"),
        ({"field": "price", "decimals": "1.5"}, "is not a whole number"),
        ({"kind": "expression", "expression": "x > 1", "min": "1"}, "min go with a field guard"),
        ({"kind": "total", "total": "[1, 2"}, "Guard 1 total: not YAML"),
        ({"kind": "total", "total": "- a"}, "give e.g. sum_change"),
        ({"kind": "total", "total": "sum_change: {field: price, maxx: 1}"}, "Guard 1 total"),
        ({"kind": "expression", "name": "x"}, "exactly one of"),
    ],
)
def test_editor_errors(client, job, row, message):
    r = client.post(
        "/jobs/node?job=prices.yaml&node=dest:0", data={**DEST, **rows(row)}, headers=HX
    )
    assert message in r.text, r.text
    assert "max_change_pct: 10" in job.read_text()


def test_view_and_parse_round_trip():
    guards = [
        {"field": "price", "max": 100, "no_increase": True, "on_fail": "warn"},
        {"expression": "new_a <= new_b"},
        {"total": {"changed_rows": {"max": 10}}, "on_fail": "stop"},
    ]
    form = rows(*guardforms.view(guards))
    assert guardforms.parse(form) == guards
    assert guardforms.view([]) == [guardforms.blank()]
    with pytest.raises(FormErrors):
        guardforms.parse(rows({"kind": "bogus", "name": "x"}))
    assert guardforms.parse({}) is None


def test_the_job_problems_list_guard_errors(client, job, jobs_dir):
    write(jobs_dir, "prices.yaml", JOB.replace("min: 0.05", "min: 50, max: 1"))
    r = client.post("/jobs/validate?job=prices.yaml", data={"offline": "1"}, headers=H)
    assert "impossible bounds: min 50 &gt; max 1" in r.text, r.text


def test_destination_types_without_guards_have_no_editor(client, jobs_dir, offline):
    write(jobs_dir, "data/prices.csv", "id,price\n1,2\n")
    write(
        jobs_dir,
        "mail.yaml",
        "job: mail\nsources:\n  input: {type: csv, path: data/prices.csv}\ndestinations:\n"
        "- type: http\n  from: input\n  url: https://example.invalid/x\n",
    )
    t = client.get("/jobs/edit?job=mail.yaml&node=dest:0&panel=1", headers=HX).text
    assert "gd.present" not in t


# results in the app


def test_the_run_page_shows_guard_results(client, tmp_path):
    rep = json.loads(json.dumps(REPORT))
    d = rep["destinations"][0]
    d["held_by_guard"] = 2
    d["guard_clamped"] = 1
    d["reconciliation"]["held_by_guard"] = 2
    d["reconciliation"]["skipped"] = 0
    d["guards"] = [
        {"guard": "price", "field": "price", "rule": "max_change_pct 10", "on_fail": "review",
         "kind": "row", "checked": 9, "passed": 7, "failed": 2, "clamped": 0, "held": 2,
         "warned": 0, "not_checked": 0, "value": None, "examples": ["row 4: 1 → 2 (+100.0%)"]},
        {"guard": "total 2", "field": "price", "rule": "sum_change price max 5000",
         "on_fail": "stop", "kind": "total", "checked": 7, "passed": 1, "failed": 0,
         "clamped": 0, "held": 0, "warned": 0, "not_checked": 0, "value": 120,
         "examples": []},
    ]  # fmt: skip
    rid = job_run_with_report(tmp_path, rep)
    t = client.get(f"/runs/{rid}?profile=dev").text
    card = t.split('<h2 class="flush">Guards', 1)[1].split("</table>", 1)[0]
    assert "2 held by guards" in card and "1 clamped" in card
    assert "max_change_pct 10" in card and "row 4: 1 → 2 (+100.0%)" in card
    assert "sum_change price max 5000" in card and "= 120" in card
    assert "held by guard" in t.split("every input row accounted for", 1)[1]
    row = t.split("<td>load", 1)[1].split("</tr>", 1)[0]
    nums = [c.split(">")[-1] for c in row.split("</td>") if 'class="num' in c]
    assert nums[-1] == "2"


def test_the_task_view_and_the_confirmation_show_rows_held_by_guards(client, jobs_dir, world):
    save_profiles(
        {"dev": Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI, allow_writes=True)}
    )
    sent: list[dict] = []

    def create(request: httpx.Request) -> httpx.Response:
        targets = json.loads(request.content)["Targets"]
        sent.extend(targets)
        return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})

    world.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(side_effect=create)
    job = SIMPLE.replace(
        "columns: {}",
        "columns:\n    lastname: LastName\n  guards:\n"
        "  - {expression: \"new_lastname <> 'Hopper'\", on_fail: review}",
    )
    write(jobs_dir, "data/load.csv", "LastName\nLovelace\nHopper\n")
    write(jobs_dir, "load.yaml", job)
    r = client.post("/jobs/dryrun?job=load.yaml", headers=H)
    html = wait_task(client, re.search(r'id="task-([0-9a-f]+)"', r.text).group(1))
    assert "held by guards: 1" in html
    assert "Guards <small" in html and "new_lastname &lt;&gt; &#39;Hopper&#39;" in html
    dry = int(re.search(r'href="/runs/(\d+)\?', html).group(1))
    r = client.post(f"/jobs/apply/confirm?job=load.yaml&profile=dev&run={dry}", headers=H)
    assert "<code>contact</code>: 1 create" in r.text and "held by guards: 1" in r.text
    assert not sent
