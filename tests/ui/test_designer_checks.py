"""Designer: the `checks:` editor on sources, steps and job settings, and `verify:` on
Dataverse destinations (rendered, saved, comments kept)."""

from __future__ import annotations

from html.parser import HTMLParser

import pytest
from conftest import TOKEN
from designer_fixtures import PEOPLE_CSV, write

from d365tool.jobs import load_job
from d365tool.ui import checkforms
from d365tool.ui.forms import FormErrors

HX = {"X-CSRF-Token": TOKEN, "HX-Request": "true"}

JOB = """\
# Contoso people load
job: contoso-people
profile: dev   # the dev profile
sources:
  people:
    type: csv
    path: data/people.csv
    checks:
    - {type: not_null, columns: [last]}   # every person has a surname
steps:
- name: clean
  sql: SELECT trim(first) AS firstname, trim(last) AS lastname FROM people
destinations:
# contacts go to Dataverse
- name: load_contacts
  entity: contact
  from: clean
  action: create
  columns:
    lastname: lastname
"""


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


@pytest.fixture
def job(jobs_dir):
    write(jobs_dir, "data/people.csv", PEOPLE_CSV)
    return write(jobs_dir, "people.yaml", JOB)


def rows(*checks: dict[str, str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {f"ck.{f}": [] for f in (*checkforms.FIELDS, "description")}
    for c in checks:
        for f in (*checkforms.FIELDS, "description"):
            out[f"ck.{f}"].append(c.get(f, "error" if f == "severity" else ""))
    return {"ck.present": ["1"], **out}


SOURCE = {"csrf": TOKEN, "type": "csv", "name": "people", "f.path": "data/people.csv"}


def test_source_panel_shows_the_checks(client, job):
    t = client.get("/jobs/edit?job=people.yaml&node=source:people&panel=1", headers=HX).text
    assert 'name="ck.present"' in t and "checks-ed" in t
    assert '<option value="not_null" selected>' in t and 'value="last"' in t
    assert 'name="ck.table"' not in t  # the table is the source itself
    assert 'name="f.checks"' not in t


def test_save_source_checks_keeps_comments(client, job):
    form = {
        **SOURCE,
        **rows(
            {"type": "not_null", "columns": "last, first"},
            {"type": "row_count", "min": "1", "max": "5000", "severity": "warn", "name": "size"},
            {"type": "accepted_values", "columns": "company_no", "rule": "C001, C002, 7"},
        ),
    }
    r = client.post("/jobs/node?job=people.yaml&node=source:people", data=form, headers=HX)
    assert r.status_code == 200 and "Saved." in r.text, r.text
    text = job.read_text()
    assert text.splitlines()[0] == "# Contoso people load"
    assert "profile: dev   # the dev profile" in text and "# contacts go to Dataverse" in text
    checks = load_job(job).sources["people"].checks
    assert [c.type for c in checks] == ["not_null", "row_count", "accepted_values"]
    assert checks[0].columns == ["last", "first"]
    assert (checks[1].min, checks[1].max, checks[1].severity, checks[1].name) == (
        1,
        5000,
        "warn",
        "size",
    )
    assert checks[2].column == "company_no" and checks[2].values == ["C001", "C002", 7]


def test_blank_rows_remove_the_checks(client, job):
    form = {**SOURCE, **rows({"type": ""})}
    r = client.post("/jobs/node?job=people.yaml&node=source:people", data=form, headers=HX)
    assert "Saved." in r.text, r.text
    assert "checks" not in job.read_text()
    assert "# Contoso people load" in job.read_text()


def test_forms_without_the_editor_keep_checks(client, job):
    r = client.post("/jobs/node?job=people.yaml&node=source:people", data=SOURCE, headers=HX)
    assert "Saved." in r.text
    assert load_job(job).sources["people"].checks[0].columns == ["last"]


@pytest.mark.parametrize(
    "row, message",
    [
        ({"columns": "last"}, "Check 1: choose a type"),
        ({"type": "freshness", "columns": "a, b", "rule": "2d"}, "one column, got a, b"),
        ({"type": "row_count", "min": "many"}, "is not a whole number"),
        ({"type": "row_count", "columns": "a"}, "takes no columns"),
        ({"type": "unique", "rule": "x"}, "takes no rule"),
    ],
)
def test_invalid_checks_are_refused(client, job, row, message):
    before = job.read_text()
    form = {**SOURCE, **rows(row)}
    r = client.post("/jobs/node?job=people.yaml&node=source:people", data=form, headers=HX)
    assert "msg err" in r.text and message in r.text, r.text
    assert job.read_text() == before


def test_step_and_job_level_checks(client, job):
    r = client.post(
        "/jobs/node?job=people.yaml&node=step:0",
        data={
            "csrf": TOKEN,
            "f.name": "clean",
            "f.sql": "SELECT trim(first) AS firstname, trim(last) AS lastname FROM people",
            **rows({"type": "expression", "rule": "lastname <> ''"}),
        },
        headers=HX,
    )
    assert "Saved." in r.text, r.text
    page = client.get("/jobs/edit?job=people.yaml&node=job&panel=1", headers=HX).text
    assert 'name="ck.table"' in page
    r = client.post(
        "/jobs/node?job=people.yaml&node=job",
        data={
            "csrf": TOKEN,
            "f.job": "contoso-people",
            "f.profile": "dev",
            **rows({"type": "sql", "table": "clean", "rule": "SELECT 1 FROM clean WHERE 0"}),
        },
        headers=HX,
    )
    assert "Saved." in r.text, r.text
    j = load_job(job)
    assert j.steps[0].checks[0].expression == "lastname <> ''"
    assert j.checks[0].table == "clean" and j.checks[0].sql.startswith("SELECT 1")
    assert "# Contoso people load" in job.read_text()


class _Form(HTMLParser):
    """The fields a browser posts for `#node-form` (checked boxes, selected options)."""

    def __init__(self) -> None:
        super().__init__()
        self.inside = False
        self.pairs: list[tuple[str, str]] = []
        self._select: str | None = None
        self._first: str | None = None
        self._chosen = False
        self._option: list | None = None  # [value or None, selected]

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.inside = a.get("id") == "node-form"
        if not self.inside or "disabled" in a:
            return
        if tag == "input" and a.get("name") and a.get("type") != "file":
            if a.get("type") == "checkbox" and "checked" not in a:
                return
            self.pairs.append((a["name"], a.get("value") or ""))
        elif tag == "select" and a.get("name"):
            self._select, self._first, self._chosen = a["name"], None, False
        elif tag == "option" and self._select:
            self._option = [a.get("value"), "selected" in a, ""]

    def handle_data(self, data):
        if self._option is not None:
            self._option[2] += data

    def _end_option(self) -> None:
        if self._option is None or self._select is None:
            return
        value, selected, text = self._option
        v = value if value is not None else text.strip()
        if self._first is None:
            self._first = v
        if selected:
            self.pairs.append((self._select, v))
            self._chosen = True
        self._option = None

    def handle_endtag(self, tag):
        if tag in ("option", "select"):
            self._end_option()
        if tag == "form":
            self.inside = False
        if tag == "select" and self._select:
            if not self._chosen and self._first is not None:
                self.pairs.append((self._select, self._first))
            self._select = None


def browser_form(html: str, **changes: str | list[str]) -> dict[str, list[str]]:
    f = _Form()
    f.feed(html)
    out: dict[str, list[str]] = {}
    for k, v in f.pairs:
        out.setdefault(k, []).append(v)
    for k, v in changes.items():
        out[k] = v if isinstance(v, list) else [v]
    return out


def test_dataverse_destination_verify_renders_and_saves(client, job):
    url = "/jobs/edit?job=people.yaml&node=dest:0&panel=1"
    t = client.get(url, headers=HX).text
    assert 'name="f.verify.__use"' in t and 'name="f.verify.sample"' in t
    form = browser_form(
        t,
        **{"f.verify.__use": ["0", "1"], "f.verify.sample": "25", "f.verify.severity": "warn"},
    )
    r = client.post("/jobs/node?job=people.yaml&node=dest:0", data=form, headers=HX)
    assert "Saved." in r.text, r.text
    d = load_job(job).destinations[0]
    assert d.verify is not None and (d.verify.sample, d.verify.severity) == (25, "warn")
    text = job.read_text()
    assert "# contacts go to Dataverse" in text and "    lastname: lastname" in text
    assert "  verify:\n    sample: 25\n    severity: warn\n" in text
    assert "enabled" not in text and "options" not in text
    form = browser_form(client.get(url, headers=HX).text, **{"f.verify.__use": "0"})
    r = client.post("/jobs/node?job=people.yaml&node=dest:0", data=form, headers=HX)
    assert "Saved." in r.text and load_job(job).destinations[0].verify is None


def test_verify_switched_on_with_defaults_is_kept(client, job):
    url = "/jobs/edit?job=people.yaml&node=dest:0&panel=1"
    form = browser_form(client.get(url, headers=HX).text, **{"f.verify.__use": ["0", "1"]})
    r = client.post("/jobs/node?job=people.yaml&node=dest:0", data=form, headers=HX)
    assert "Saved." in r.text, r.text
    assert "  verify: {}\n" in job.read_text()
    assert load_job(job).destinations[0].verify.count is True


def test_source_form_as_posted_by_a_browser(client, job):
    url = "/jobs/edit?job=people.yaml&node=source:people&panel=1"
    form = browser_form(client.get(url, headers=HX).text, **{"ck.rule": "", "ck.min": "2"})
    form["ck.type"] = ["row_count"]
    form["ck.columns"] = [""]
    r = client.post("/jobs/node?job=people.yaml&node=source:people", data=form, headers=HX)
    assert "Saved." in r.text, r.text
    text = job.read_text()
    assert load_job(job).sources["people"].checks[0].model_dump(exclude_defaults=True) == {
        "type": "row_count",
        "min": 2,
    }
    assert text.count("# ") == JOB.count("# ")
    assert text.replace("{type: row_count, min: 2}", "X") != text


def test_parse_and_view_round_trip():
    checks = [
        {"type": "unique", "columns": ["a", "b"], "severity": "warn"},
        {"type": "references", "column": "acct", "to": "accounts.id", "sample": 10},
        {"type": "freshness", "column": "modifiedon", "max_age": "2d", "description": "daily"},
    ]
    view = checkforms.view(checks)
    form = rows(*view)
    assert checkforms.parse(form) == checks
    assert checkforms.parse({}) is None
    with pytest.raises(FormErrors):
        checkforms.parse(rows({"type": "row_count", "min": "-1"}))


def test_dataverse_destination_value_options_render_and_save(client, job):
    url = "/jobs/edit?job=people.yaml&node=dest:0&panel=1"
    t = client.get(url, headers=HX).text
    for name in ("strip_invalid_chars", "truncate_text", "disable_workflows", "disable_auditing"):
        assert f'name="f.options.{name}"' in t, name
    assert "Remove characters Dataverse can" in t
    form = browser_form(
        t, **{"f.options.strip_invalid_chars": ["0", "1"], "f.options.truncate_text": ["0", "1"]}
    )
    r = client.post("/jobs/node?job=people.yaml&node=dest:0", data=form, headers=HX)
    assert "Saved." in r.text, r.text
    o = load_job(job).destinations[0].options
    assert o.strip_invalid_chars and o.truncate_text and not o.disable_workflows
