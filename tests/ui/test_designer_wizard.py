from __future__ import annotations

import re
import uuid

import httpx
import pytest
from conftest import BASE, TOKEN
from designer_fixtures import LOAD_CSV, SIMPLE, wait_task, write
from engine.fixtures import ENTITY_LIST, mock_contact_metadata

from d365tool.config import AuthMode, Profile, save_profiles
from d365tool.jobs import load_job
from d365tool.metadata.models import AttributeMeta, EntityMeta
from d365tool.ui.mapping import auto_map, build_rows, check_rows, to_columns

H = {"X-CSRF-Token": TOKEN}


@pytest.fixture(autouse=True)
def world(offline):
    offline.get(BASE + "EntityDefinitions").respond(json=ENTITY_LIST)
    mock_contact_metadata(offline, BASE)
    return offline


@pytest.fixture
def load_job_file(jobs_dir):
    write(jobs_dir, "data/load.csv", LOAD_CSV)
    return write(jobs_dir, "load.yaml", SIMPLE)


def row_of(html: str, attr: str) -> str:
    assert '<table class="maptable"' in html and "</tbody>" in html
    body = html.split('<table class="maptable"')[1].split("</tbody>")[0]
    for chunk in body.split('<tr class="maprow')[1:]:
        if f'name="attr" value="{attr}">' in chunk:
            return chunk
    raise AssertionError(attr)


def form_of(pairs: list[tuple[str, str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for k, v in pairs:
        out.setdefault(k, []).append(v)
    return out


def test_mapping_editor_auto_map_and_save(client, load_job_file):
    r = client.get("/jobs/mapping?job=load.yaml&dest=0")
    assert r.status_code == 200
    assert "<code>LastName</code>" in r.text and "Lovelace" in r.text
    assert 'data-mode="none"' in row_of(r.text, "lastname")
    r = client.get("/jobs/mapping?job=load.yaml&dest=0&auto=1")
    assert "Auto-mapped 3 column(s)" in r.text
    last = row_of(r.text, "lastname")
    assert 'data-mode="column"' in last and "<option selected>LastName</option>" in last
    gender = row_of(r.text, "gendercode")
    assert 'data-mode="optionset"' in gender and "Picklist" in gender
    assert "labels not in the option set: Robot" in gender and "Female" in gender
    assert 'data-mode="column"' in row_of(r.text, "birthdate")
    assert 'name="attr" value="fullname"' not in r.text  # not writable
    assert 'value="lookup"' in row_of(r.text, "parentcustomerid")

    form = [
        ("csrf", TOKEN),
        ("do", "save"),
        ("attr", "lastname"),
        ("m.lastname.mode", "column"),
        ("m.lastname.column", "LastName"),
        ("attr", "gendercode"),
        ("m.gendercode.mode", "optionset"),
        ("m.gendercode.label_column", "Gender"),
        ("m.gendercode.on_unknown", "null"),
        ("attr", "birthdate"),
        ("m.birthdate.mode", "column"),
        ("m.birthdate.column", "Birthday"),
        ("attr", "donotemail"),
        ("m.donotemail.mode", "value"),
        ("m.donotemail.value", "true"),
        ("attr", "parentcustomerid"),
        ("m.parentcustomerid.mode", "lookup"),
        ("m.parentcustomerid.lookup_entity", "account"),
        ("m.parentcustomerid.lookup_by", ""),
        ("m.parentcustomerid.lookup_value", "Notes"),
    ]
    r = client.post("/jobs/mapping/save?job=load.yaml&dest=0", data=form_of(form))
    assert r.status_code == 200 and "Saved 5 mapped field(s)" in r.text
    assert "pick the field to match the lookup by" in row_of(r.text, "parentcustomerid")
    assert "labels not in the option set: Robot" in row_of(r.text, "gendercode")
    job = load_job(load_job_file)
    cols = job.destinations[0].columns
    assert cols["lastname"] == "LastName"
    assert cols["gendercode"].optionset.from_label == "Gender"
    assert cols["gendercode"].optionset.on_unknown == "null"
    assert cols["donotemail"].value is True
    assert cols["parentcustomerid"].lookup.entity == "account"
    text = load_job_file.read_text()
    assert text.index("lastname:") < text.index("gendercode:") < text.index("birthdate:")
    # "Check" re-validates without writing.
    before = load_job_file.read_text()
    r = client.post(
        "/jobs/mapping/save?job=load.yaml&dest=0",
        data={
            "csrf": TOKEN,
            "do": "check",
            "attr": "lastname",
            "m.lastname.mode": "column",
            "m.lastname.column": "Nope",
        },
    )
    assert "column &#39;Nope&#39; is not in the input" in r.text
    assert load_job_file.read_text() == before


def test_mapping_flags_required_and_type_errors():
    class Attr(AttributeMeta):
        required_level: str | None = None

    meta = EntityMeta(
        logical_name="new_widget",
        entity_set_name="new_widgets",
        primary_id_attribute="new_widgetid",
        attributes={
            "new_widgetid": Attr(
                logical_name="new_widgetid",
                attribute_type="Uniqueidentifier",
                is_primary_id=True,
                is_valid_for_update=False,
            ),
            "new_name": Attr(
                logical_name="new_name",
                attribute_type="String",
                display_name="Widget Name",
                required_level="ApplicationRequired",
            ),
            "new_size": Attr(
                logical_name="new_size", attribute_type="Integer", display_name="Size"
            ),
            "new_code": Attr(logical_name="new_code", attribute_type="String", max_length=3),
        },
    )
    rows = build_rows(meta, {})
    samples = [{"size": "12", "code": "ABC"}, {"size": "big", "code": "ABCD"}]
    check_rows(rows, ["size", "code"], samples, "create", meta)
    by = {r.attr: r for r in rows}
    assert by["new_name"].errors == ["required for create and not mapped"]
    assert auto_map(rows, ["size", "Code", "widget name"], samples) == 3
    check_rows(rows, ["size", "Code", "widget name"], samples, "create", meta)
    assert by["new_name"].mode == "column" and not by["new_name"].errors
    assert "don't fit Integer" in by["new_size"].errors[0]
    assert to_columns(rows) == {"new_name": "widget name", "new_size": "size", "new_code": "Code"}


def test_mapping_editor_change_flag(client, load_job_file):
    form = [
        ("csrf", TOKEN),
        ("do", "save"),
        ("attr", "lastname"),
        ("m.lastname.mode", "column"),
        ("m.lastname.column", "LastName"),
        ("m.lastname.changed_from", "Notes"),
    ]
    r = client.post("/jobs/mapping/save?job=load.yaml&dest=0", data=form_of(form))
    assert r.status_code == 200 and "Saved 1 mapped field(s)" in r.text
    row = row_of(r.text, "lastname")
    assert '<option value="Notes" selected>Notes is true</option>' in row
    # "first" / "second" aren't true/false.
    assert "change flag &#39;Notes&#39; aren&#39;t true/false" in row
    cols = load_job(load_job_file).destinations[0].columns
    assert cols["lastname"].column == "LastName" and cols["lastname"].changed_from == "Notes"


def test_mapping_rows_round_trip_change_flags():
    rows = build_rows(None, {"name": {"column": "n", "changed_from": "n_chg"}, "city": "c"})
    assert rows[0].changed_from == "n_chg" and rows[0].source_columns() == ["n", "n_chg"]
    assert to_columns(rows) == {"name": {"column": "n", "changed_from": "n_chg"}, "city": "c"}


def test_wizard_end_to_end(client, jobs_dir):
    assert "Upload one" in client.get("/wizard").text
    r = client.post(
        "/wizard/start",
        data={"csrf": TOKEN},
        files={"file": ("contoso people.csv", LOAD_CSV.encode(), "text/csv")},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    loc = r.headers["location"]
    assert loc.startswith("/wizard/target?job=.drafts%2F")
    draft_ref = re.search(r"job=([^&]+)", loc).group(1).replace("%2F", "/")
    assert (jobs_dir / "data" / "contoso_people.csv").exists()
    page = client.get(loc)
    assert "Lovelace" in page.text and "Where should the rows go?" in page.text
    q = f"job={draft_ref}&profile=dev"

    r = client.post(
        f"/wizard/target?{q}",
        data={
            "csrf": TOKEN,
            "entity": "contact",
            "action": "create",
            "profile": "dev",
            "name": "contoso-people-load",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    assert r.headers["location"].startswith("/wizard/mapping?")
    page = client.get(f"/wizard/mapping?{q}")
    assert "Save and continue" in page.text
    assert 'data-mode="optionset"' in row_of(page.text, "gendercode")

    form = [
        ("csrf", TOKEN),
        ("do", "next"),
        ("attr", "lastname"),
        ("m.lastname.mode", "column"),
        ("m.lastname.column", "LastName"),
        ("attr", "gendercode"),
        ("m.gendercode.mode", "optionset"),
        ("m.gendercode.label_column", "Gender"),
        ("m.gendercode.on_unknown", "error"),
        ("attr", "birthdate"),
        ("m.birthdate.mode", "column"),
        ("m.birthdate.column", "Birthday"),
    ]
    r = client.post(f"/wizard/mapping?{q}", data=form_of(form), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/wizard/match?")
    page = client.get(f"/wizard/match?{q}")
    assert "emailkey" in page.text and "contactid" in page.text
    r = client.post(
        f"/wizard/match?{q}",
        data={"csrf": TOKEN, "action": "create", "match": "none", "errors": "redirect"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/wizard/dryrun?")
    assert "Save job" in client.get(f"/wizard/dryrun?{q}").text

    r = client.post(f"/jobs/dryrun?{q}", headers=H)
    assert r.status_code == 200 and "Dry run" in r.text, r.text
    task_id = re.search(r'id="task-([0-9a-f]+)"', r.text).group(1)
    html = wait_task(client, task_id)
    assert "planned" in html and "create 2" in html, html
    assert "UNKNOWN_OPTION" in html and "Robot" in html and "Nothing was written" in html
    assert "/runs/" in html

    r = client.post(
        f"/wizard/save?{q}",
        data={"csrf": TOKEN, "name": "contoso-people-load"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs/edit?job=contoso-people-load.yaml&saved=1"
    saved = jobs_dir / "contoso-people-load.yaml"
    job = load_job(saved)
    assert job.job == "contoso-people-load" and job.profile == "dev"
    assert job.sources["input"].path == "data/contoso_people.csv"
    d = job.destinations[0]
    assert d.entity == "contact" and d.action == "create" and d.errors.mode == "redirect"
    assert d.columns["lastname"] == "LastName" and d.columns["birthdate"] == "Birthday"
    assert not list((jobs_dir / ".drafts").glob("*.yaml"))
    page = client.get(r.headers["location"])
    assert "Saved as contoso-people-load.yaml" in page.text


def test_run_with_writes_after_dry_run(client, jobs_dir, world):
    save_profiles(
        {"dev": Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI, allow_writes=True)}
    )
    write(jobs_dir, "data/load.csv", "LastName\nLovelace\nHopper\n")
    p = write(
        jobs_dir, "load.yaml", SIMPLE.replace("columns: {}", "columns:\n    lastname: LastName")
    )
    sent: list[dict] = []

    def create(request: httpx.Request) -> httpx.Response:
        targets = __import__("json").loads(request.content)["Targets"]
        sent.extend(targets)
        return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})

    world.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(side_effect=create)
    r = client.post("/jobs/run?job=load.yaml", headers=H)
    plan_id = re.search(r'id="task-([0-9a-f]+)"', r.text).group(1)
    html = wait_task(client, plan_id)
    assert "Yes, run it" in html and not sent
    p.write_text(p.read_text() + "# edited\n", newline="\n")
    stale = client.post(f"/jobs/run/confirm?job=load.yaml&task={plan_id}", headers=H)
    assert "changed since the dry run" in stale.text and not sent
    r = client.post("/jobs/run?job=load.yaml", headers=H)
    plan_id = re.search(r'id="task-([0-9a-f]+)"', r.text).group(1)
    wait_task(client, plan_id)
    r = client.post(f"/jobs/run/confirm?job=load.yaml&task={plan_id}", headers=H)
    run_id = re.search(r'id="task-([0-9a-f]+)"', r.text).group(1)
    html = wait_task(client, run_id)
    assert ">ok<" in html and "written 2" in html, html
    assert [t["lastname"] for t in sent] == ["Lovelace", "Hopper"]
    lst = client.get("/jobs")
    assert 'badge ok">ok</span>' in lst.text
