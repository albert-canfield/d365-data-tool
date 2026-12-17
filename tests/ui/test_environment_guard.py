# ruff: noqa: E501 - job YAML fixtures read best on one line
"""The environment guard in the app: the panel's environment field (badge, Use the job's
environment, no implicit `profile:`), the diagram badge, the run confirmation, and Check
environments for a folder."""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode

import pytest
from conftest import TOKEN
from designer_fixtures import wait_task, write

from d365tool import projects
from d365tool.config import AuthMode, Profile, save_profiles
from d365tool.metadata.models import AttributeMeta, EntityMeta
from d365tool.store import open_store

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}

PINNED = """\
# Contoso accounts, PROD copy
job: contoso-accounts
profile: prod
sources:
  subs:
    type: dataverse
    profile: uat   # picked by mistake
    sql: SELECT name FROM account
  contacts:
    type: dataverse
    sql: SELECT lastname FROM contact
  people:
    type: csv
    path: data/people.csv
destinations:
- name: load
  entity: contact
  from: people
  action: create
  columns:
    lastname: last
"""

WRITES_UAT = """\
job: contoso-contacts
profile: prod
sources:
  people:
    type: csv
    path: data/people.csv
destinations:
- name: load
  entity: contact
  from: people
  action: create
  profile: uat
  columns:
    lastname: last
"""


def env(url: str) -> Profile:
    return Profile(
        url=url,
        auth=AuthMode.SERVICE_PRINCIPAL,
        tenant="tenant-xyz",
        client_id="client-xyz",
        secret_ref="keychain:d365tool/supersecret",
        allow_writes=True,
    )


@pytest.fixture(autouse=True)
def envs(profiles, offline):
    save_profiles(
        {
            "dev": env("https://org.crm.dynamics.com"),
            "uat": env("https://contoso-uat.crm.dynamics.com"),
            "prod": env("https://contoso.crm.dynamics.com"),
        }
    )


def contact_meta(*names: str) -> None:
    contact = EntityMeta(
        logical_name="contact",
        entity_set_name="contacts",
        primary_id_attribute="contactid",
        attributes={
            "contactid": AttributeMeta(
                logical_name="contactid", attribute_type="Uniqueidentifier", is_primary_id=True
            ),
            "lastname": AttributeMeta(logical_name="lastname", attribute_type="String"),
        },
    )
    for n in names:
        with open_store(n) as s:
            s.put_meta_json("contact", "contacts", contact.model_dump_json())


class FormValues(HTMLParser):
    """What a browser submits for `#node-form` without the user touching anything."""

    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.values: list[tuple[str, str]] = []
        self._select: str | None = None
        self._options: list[tuple[str, bool]] = []
        self._option: tuple[str | None, bool] | None = None
        self._text: list[str] = []
        self._textarea: str | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form" and a.get("id") == "node-form":
            self.depth = 1
            return
        if not self.depth:
            return
        if tag == "form":
            self.depth += 1
        elif tag == "input" and a.get("name"):
            kind = (a.get("type") or "text").lower()
            if kind in ("checkbox", "radio") and "checked" not in a:
                return
            if kind in ("submit", "button", "file"):
                return
            self.values.append((a["name"], a.get("value") or ("on" if kind == "checkbox" else "")))
        elif tag == "select" and a.get("name"):
            self._select, self._options = a["name"], []
        elif tag == "option" and self._select is not None:
            self._option = (a.get("value"), "selected" in a)
            self._text = []
        elif tag == "textarea" and a.get("name"):
            self._textarea, self._text = a["name"], []

    def handle_data(self, data):
        if self._option is not None or self._textarea is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if tag == "form":
            self.depth -= 1
        elif tag == "option" and self._option is not None:
            value, sel = self._option
            self._options.append((value if value is not None else "".join(self._text), sel))
            self._option = None
        elif tag == "select" and self._select is not None:
            chosen = [v for v, s in self._options if s] or [v for v, _ in self._options[:1]]
            if chosen:
                self.values.append((self._select, chosen[0]))
            self._select = None
        elif tag == "textarea" and self._textarea is not None:
            text = "".join(self._text)
            self.values.append((self._textarea, text[1:] if text.startswith("\n") else text))
            self._textarea = None


def panel(client, job: str, node: str) -> str:
    r = client.get(f"/jobs/edit?job={job}&node={node}&panel=1", headers=HX)
    assert r.status_code == 200, r.text
    return r.text


def form_of(html: str) -> list[tuple[str, str]]:
    p = FormValues()
    p.feed(html)
    assert p.values, "no #node-form in the panel"
    return p.values


def submit(client, url: str, values: list[tuple[str, str]] | dict[str, str]):
    """POST the fields as a browser does (repeated names kept, in order)."""
    items = list(values.items()) if isinstance(values, dict) else values
    headers = {**HX, "Content-Type": "application/x-www-form-urlencoded"}
    return client.post(url, content=urlencode(items), headers=headers)


@pytest.mark.parametrize("node", ["source:subs", "source:contacts", "source:people", "dest:0"])
def test_saving_a_panel_without_changes_leaves_the_file_byte_identical(client, jobs_dir, node):
    write(jobs_dir, "data/people.csv", "first,last\nAda,Lovelace\n")
    path = write(jobs_dir, "accounts.yaml", PINNED)
    before = path.read_bytes()
    values = form_of(panel(client, "accounts.yaml", node))
    r = submit(client, f"/jobs/node?job=accounts.yaml&node={node}", values)
    assert r.status_code == 200 and "Saved." in r.text, r.text
    assert path.read_bytes() == before


def test_the_environment_field_writes_profile_only_when_changed(client, jobs_dir):
    write(jobs_dir, "data/people.csv", "first,last\nAda,Lovelace\n")
    path = write(jobs_dir, "accounts.yaml", PINNED)
    html = panel(client, "accounts.yaml", "source:contacts")
    assert 'name="f.profile" autocomplete="off"' in html and 'name="env.orig" value=""' in html
    assert 'list="dl-profiles"' not in html.split('id="envfield"', 1)[1].split("</div>", 1)[0]
    url = "/jobs/node?job=accounts.yaml&node=source:contacts"
    # picking an environment (a value other than the one the panel showed) writes it
    values = [(k, "uat" if k == "f.profile" else v) for k, v in form_of(html)]
    submit(client, url, values)
    assert "profile: uat" in path.read_text().split("contacts:", 1)[1]
    values = form_of(panel(client, "accounts.yaml", "source:contacts"))
    assert ("env.orig", "uat") in values and ("f.profile", "uat") in values
    # a value equal to the one shown is never (re)written: the file keeps its own text
    before = path.read_bytes()
    submit(client, url, values)
    assert path.read_bytes() == before
    submit(client, url, [(k, "" if k == "f.profile" else v) for k, v in values])
    assert "profile: uat" not in path.read_text().split("contacts:", 1)[1]


def test_panel_badge_and_use_the_jobs_environment(client, jobs_dir):
    path = write(jobs_dir, "accounts.yaml", PINNED)
    html = panel(client, "accounts.yaml", "source:subs")
    assert "other environment: uat (contoso-uat.crm.dynamics.com)" in html
    assert 'data-env-status="other"' in html and 'class="badge bad"' in html
    assert "A real run is refused while this differs from the job's environment" in html
    assert "Use the job's environment" in html
    r = client.post("/jobs/node/use-job-env?job=accounts.yaml&node=source:subs", headers=HX)
    assert r.status_code == 200
    assert "Removed the environment override" in r.text
    text = path.read_text()
    assert "profile: uat" not in text and "profile: prod" in text
    assert "# Contoso accounts, PROD copy" in text
    assert "data-env-status" not in panel(client, "accounts.yaml", "source:subs")


def test_redundant_pin_is_a_hint(client, jobs_dir):
    write(
        jobs_dir,
        "accounts.yaml",
        PINNED.replace("profile: uat   # picked by mistake", "profile: prod"),
    )
    html = panel(client, "accounts.yaml", "source:subs")
    assert 'data-env-status="same"' in html and "names the job's own environment" in html


def test_diagram_badge_and_designer_banner(client, jobs_dir):
    write(jobs_dir, "accounts.yaml", PINNED)
    page = client.get("/jobs/edit?job=accounts.yaml").text
    assert 'class="nbadge b-env b-err"' in page and ">env uat</text>" in page
    assert "A real run on prod is refused" in page
    write(jobs_dir, "export.yaml", PINNED.replace("    profile: uat   # picked by mistake\n", ""))
    page = client.get("/jobs/edit?job=export.yaml&profile=uat").text
    assert "A real run on uat is refused" in page and "Open on prod" in page
    assert "b-env" not in page
    write(
        jobs_dir,
        "copy.yaml",
        PINNED.replace("profile: prod\n", "profile: prod\ncross_environment: true\n", 1),
    )
    page = client.get("/jobs/edit?job=copy.yaml").text
    assert 'class="nbadge b-env b-warn"' in page and "allowed" in page


def test_run_confirmation_shows_the_refusal_and_refuses_to_write(client, jobs_dir, offline):
    write(jobs_dir, "data/people.csv", "first,last\nAda,Lovelace\n")
    write(jobs_dir, "contacts.yaml", WRITES_UAT)
    contact_meta("prod", "uat")
    r = client.post("/jobs/run?job=contacts.yaml", headers=H)
    assert r.status_code == 200, r.text
    task_id = r.text.split('id="task-', 1)[1].split('"', 1)[0]
    html = wait_task(client, task_id)
    assert "Environment mismatch: a real run of this job is refused" in html, html
    assert "destination load writes to environment uat (contoso-uat.crm.dynamics.com)" in html
    assert "Yes, run it" not in html
    assert "another environment: refused" in html
    r = client.post(f"/jobs/run/confirm?job=contacts.yaml&task={task_id}", headers=H)
    assert "Refused" in r.text and "environment mismatch" in r.text
    assert not [c for c in offline.calls if c.request.method != "GET"]


def test_run_confirmation_lists_the_other_environment_when_allowed(client, jobs_dir):
    write(jobs_dir, "data/people.csv", "first,last\nAda,Lovelace\n")
    write(
        jobs_dir,
        "contacts.yaml",
        WRITES_UAT.replace("profile: prod\n", "profile: prod\ncross_environment: true\n", 1),
    )
    contact_meta("prod", "uat")
    r = client.post("/jobs/run?job=contacts.yaml", headers=H)
    task_id = r.text.split('id="task-', 1)[1].split('"', 1)[0]
    html = wait_task(client, task_id)
    assert "Environment mismatch" not in html
    assert "Environments this run reads and writes" in html
    assert 'data-env-role="writes"' in html and "another environment</span>" in html
    assert "(allowed: cross_environment: true)" in html
    assert "Yes, run it" in html


def test_check_environments_for_a_folder(client, jobs_dir):
    write(jobs_dir, "PROD/data/people.csv", "first,last\nAda,Lovelace\n")
    write(jobs_dir, "PROD/accounts.yaml", PINNED)
    write(jobs_dir, "UAT/data/people.csv", "first,last\nAda,Lovelace\n")
    uat = PINNED.replace("profile: prod", "profile: uat").replace(
        "    profile: uat   # picked by mistake\n", ""
    )
    write(jobs_dir, "UAT/accounts.yaml", uat)
    menu = client.get("/jobs/folders/menu?folder=PROD", headers=HX).text
    assert "Check environments" in menu and "/jobs/folders/check?folder=PROD" in menu
    r = client.get("/jobs/folders/check?folder=PROD", headers=HX)
    assert r.status_code == 200
    assert 'data-envcheck-status="error"' in r.text
    assert "/jobs/edit?job=PROD%2Faccounts.yaml&amp;node=source%3Asubs" in r.text
    assert "reads from environment uat" in r.text
    assert '<option value="UAT">UAT</option>' in r.text
    r = client.get("/jobs/folders/check?folder=PROD&compare=UAT", headers=HX)
    assert "differs from UAT/accounts.yaml" in r.text
    page = client.get("/jobs?folder=PROD").text
    assert "data-envcheck-badge" in page and "environment error" in page
    clean = client.get("/jobs/folders/check?folder=UAT", headers=HX)
    assert "0 error(s)" in clean.text and 'data-envcheck-status="ok"' in clean.text


def test_project_settings_save_the_expected_environment(client, tmp_path):
    d = tmp_path / "elsewhere" / "Contoso PROD"
    write(d, "accounts.yaml", PINNED)
    e = projects.Registry().add(d)
    menu = client.get(f"/jobs/folders/menu?folder=@{e.id}&panel=settings", headers=HX).text
    assert 'name="environment"' in menu and "Expected environment" in menu
    r = client.post(
        f"/projects/settings?project={e.id}",
        data={"csrf": TOKEN, "files_folder": ".", "profile": "prod", "environment": "prod"},
        headers=HX,
    )
    assert r.status_code == 204
    assert projects.load_settings(Path(d)).environment == "prod"
    assert projects.expected_environment(d) == ("prod", d)


def test_flow_write_alert_lists_the_mismatch_per_task(client, jobs_dir):
    write(jobs_dir, "data/people.csv", "first,last\nAda,Lovelace\n")
    write(jobs_dir, "contacts.yaml", WRITES_UAT.replace("  profile: uat\n", ""))
    write(
        jobs_dir,
        "nightly.flow.yaml",
        "flow: nightly\ntasks:\n  - {name: load, type: job, job: contacts.yaml, profile: uat}\n",
    )
    r = client.post("/flows/run?flow=nightly.flow.yaml", data={"dry": "0"}, headers=HX)
    assert r.status_code == 200
    assert "Environment mismatch in task load: the job&#39;s environment is prod" in r.text
    assert "Yes, run it" not in r.text
    assert "(task load)" in r.text and "another environment: refused" in r.text
    r = client.post(
        "/flows/run?flow=nightly.flow.yaml", data={"dry": "0", "confirm": "1"}, headers=HX
    )
    assert "Yes, run it" not in r.text and "Environment mismatch in task load" in r.text
