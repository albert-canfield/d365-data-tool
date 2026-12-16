from __future__ import annotations

import json

from conftest import TOKEN
from designer_fixtures import SIMPLE, write

from d365tool.config import AuthMode, Profile, ProfileKind, load_profiles, save_profiles
from d365tool.ui.shell import (
    env_view,
    guess_env_type,
    normalise_env_type,
    set_env_type,
    stored_env_type,
)

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}


def test_home_dashboard(client, jobs_dir):
    write(jobs_dir, "load.yaml", SIMPLE)
    r = client.get("/?profile=dev")
    assert r.status_code == 200
    t = r.text
    assert "Current environment" in t and "Start something" in t
    assert "contoso-load" in t and "/jobs/edit?job=load.yaml" in t
    assert 'aria-current="page"' in t and 'data-nav="home"' in t
    assert "/connections/dev/test" in t


def test_shell_navigation_and_palette_data(client):
    t = client.get("/runs?profile=dev").text
    for href in (
        "/explorer?profile=dev",
        "/query?profile=dev",
        "/fetch?profile=dev",
        "/jobs?profile=dev",
    ):
        assert f'href="{href}"' in t
    assert 'href="/connections"' in t and 'href="/help"' in t
    data = json.loads(t.split('id="palette-data">', 1)[1].split("</script>", 1)[0])
    assert data["profile"] == "dev"
    assert {"Home", "Explorer", "Jobs", "Runs"} <= {p["label"] for p in data["pages"]}
    assert any(a["label"] == "Import SSIS project" for a in data["actions"])


def test_switch_keeps_the_page(client, jobs_dir):
    profiles = load_profiles()
    profiles["uat"] = Profile(url="https://uat.crm.dynamics.com", auth=AuthMode.AZCLI)
    save_profiles(profiles)
    t = client.get("/query?profile=dev&sql=SELECT%201").text
    assert 'href="/query?sql=SELECT+1&amp;profile=uat"' in t


def test_help_page_and_nav_jobs(client, jobs_dir):
    r = client.get("/help/reference")
    assert r.status_code == 200 and "Keyboard shortcuts" in r.text and "cheat sheet" in r.text
    assert client.get("/help").status_code == 200
    assert "${" not in r.text.split('id="hp-sql"', 1)[1].split('id="hp-about"', 1)[0]
    write(jobs_dir, "load.yaml", SIMPLE)
    j = client.get("/api/nav/jobs").json()
    assert j["jobs"] == [
        {"ref": "load.yaml", "name": "contoso-load", "description": "", "profile": "dev"}
    ]


def test_rename_job(client, jobs_dir):
    path = write(jobs_dir, "load.yaml", SIMPLE)
    assert client.post("/jobs/rename?job=load.yaml", data={"name": "x"}).status_code == 403
    assert (
        client.post("/jobs/rename?job=../x.yaml", headers=H, data={"name": "x"}).status_code == 400
    )
    r = client.post("/jobs/rename?job=load.yaml", headers=HX, data={"name": "  people   load "})
    assert r.status_code == 200 and "Renamed to people load." in r.text
    assert 'id="crumb-job" hx-swap-oob="true"' in r.text
    assert path.read_text().startswith("job: people load\n")
    r = client.post("/jobs/rename?job=load.yaml", headers=HX, data={"name": " "})
    assert "Give the job a name." in r.text and path.read_text().startswith("job: people load\n")


def test_writes_switch_returns_only_to_local_pages(client):
    data = {"csrf": TOKEN, "state": "on", "confirm_name": "dev"}
    r = client.post(
        "/connections/dev/writes", data={**data, "next": "/connections/dev/edit"}, headers=HX
    )
    assert r.headers["HX-Redirect"] == "/connections/dev/edit"
    bad_targets = (
        "https://evil.example.com/",
        "//evil.example.com",
        "/connections/../edit",
        "/jobs",
    )
    for bad in bad_targets:
        r = client.post(
            "/connections/dev/writes", data={**data, "state": "off", "next": bad}, headers=HX
        )
        assert r.headers["HX-Redirect"] == "/connections"
    assert load_profiles()["dev"].allow_writes is False
    confirm = client.get("/connections/dev/writes/confirm?next=//evil.example.com").text
    assert "evil" not in confirm


def test_environment_type(client, home):
    assert stored_env_type("dev") is None
    data = {"csrf": TOKEN, "name": "uat", "url": "https://uat.crm.dynamics.com", "auth": "azcli"}
    r = client.post(
        "/connections/add", data={**data, "env_type": "Sandbox"}, follow_redirects=False
    )
    assert r.status_code == 303 and stored_env_type("uat") == "Sandbox"
    assert "<option selected>Sandbox</option>" in client.get("/connections/uat/edit").text
    t = client.get("/connections").text
    assert 'class="badge envtype t-sandbox"' in t
    set_env_type("uat", "nonsense")
    assert stored_env_type("uat") is None
    set_env_type("dev", "Production")
    t = client.get("/explorer?profile=dev").text
    assert "envbtn t-production" in t


def test_env_type_guesses():
    dv = Profile(url="https://contoso-uat.crm4.dynamics.com", auth=AuthMode.AZCLI)
    assert guess_env_type("contoso", dv) == "UAT"
    sbx = Profile(url="https://contoso-sbx.crm4.dynamics.com", auth=AuthMode.AZCLI)
    assert guess_env_type("contoso", sbx) == "Sandbox"
    assert normalise_env_type("uat") == "UAT"
    assert guess_env_type("contoso-prod", Profile(url="https://x.crm.dynamics.com")) == "Production"
    assert guess_env_type("x", Profile(url="https://x.crm.dynamics.com")) is None
    fo = Profile(kind=ProfileKind.FO, url="https://c.sandbox.operations.dynamics.com")
    assert guess_env_type("fo", fo) == "Sandbox"
    bc = Profile(kind=ProfileKind.BC, tenant="t", environment="Production")
    assert guess_env_type("bc", bc) == "Production"
    v = env_view("contoso-uat", dv)
    assert v["type"] == "UAT" and v["guessed"] and v["where"] == "contoso-uat.crm4.dynamics.com"


def test_explorer_opens_an_entity_from_the_url(client):
    t = client.get("/explorer?profile=dev&entity=contact").text
    assert 'hx-get="/explorer/entity/contact?profile=dev" hx-trigger="load"' in t


def test_add_node_after_the_selected_one(client, jobs_dir):
    import yaml
    from designer_fixtures import CHAINED, PEOPLE_CSV

    write(jobs_dir, "data/people.csv", PEOPLE_CSV)
    path = write(jobs_dir, "people.yaml", CHAINED)
    r = client.post("/jobs/add?job=people.yaml&kind=step", headers=HX, data={"after": "step:0"})
    assert r.headers["HX-Redirect"].endswith("node=step%3A1")
    steps = yaml.safe_load(path.read_text())["steps"]
    assert [s["name"] for s in steps] == ["clean", "step1", "joined"]
    assert steps[1]["sql"] == 'SELECT * FROM "clean"'
    r = client.post(
        "/jobs/add?job=people.yaml&kind=dest", headers=HX, data={"after": "source:people"}
    )
    dests = yaml.safe_load(path.read_text())["destinations"]
    assert dests[-1]["from"] == "people"
    r = client.post("/jobs/add?job=people.yaml&kind=step", headers=HX, data={"after": "dest:0"})
    assert yaml.safe_load(path.read_text())["steps"][-1]["sql"] == 'SELECT * FROM "joined"'
