"""The Jobs page as a folder explorer: the folder panel, opening folders, the breadcrumb,
search within a folder or below it, project actions, wide popovers and new files in the
open folder."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from cloud_fixtures import pretend_dataless
from conftest import TOKEN
from designer_fixtures import write

from d365tool import projects
from d365tool.ui import jobfolders

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}


def job(name: str) -> str:
    return f"job: {name}\nsources: {{}}\nsteps: []\ndestinations: []\n"


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


@pytest.fixture
def tree(jobs_dir: Path) -> Path:
    write(jobs_dir, "contacts.yaml", job("contoso-contacts"))
    write(jobs_dir, "nightly.flow.yaml", "flow: contoso-nightly\ntasks: []\n")
    write(jobs_dir, "TSG/tsg-load.yaml", job("tsg-load"))
    write(jobs_dir, "TSG/Price Increase/1.1 Cohort - prices.yaml", job("cohort-prices"))
    write(jobs_dir, "TSG/Price Increase/run-all.flow.yaml", "flow: run-all\ntasks: []\n")
    write(jobs_dir, "TSG/Price Increase/Wave 2/late.yaml", job("wave-late"))
    write(jobs_dir, "Archive/old.yaml", job("old-load"))
    write(jobs_dir, "data/in.csv", "a\n1\n")
    return jobs_dir


@pytest.fixture
def outside(tmp_path: Path, home: Path) -> projects.ProjectEntry:
    d = tmp_path / "elsewhere" / "Contoso Sales"
    write(d, "people.yaml", job("people-load"))
    write(d, "Monthly/orders.yaml", job("orders"))
    return projects.Registry().add(d)


def names_in_order(page: str) -> list[str]:
    body = page.split('id="jobs-table"', 1)[1]
    return re.findall(r"<strong>([^<]+)</strong>", body)


def current(page: str) -> list[str]:
    return re.findall(r'class="jf-item" href="([^"]*)" aria-current="page"', page)


def test_root_lists_its_jobs_then_its_folders(client, tree):
    page = client.get("/jobs").text
    assert names_in_order(page)[:4] == ["contoso-contacts", "contoso-nightly", "Archive", "TSG"]
    jobs_body, folders_body = page.split('<tbody class="jf-folders"', 1)
    assert "/jobs/edit?job=contacts.yaml" in jobs_body
    assert "tsg-load" not in page and "cohort-prices" not in page
    # Folders without jobs (data/) are not listed; folder rows have no delete.
    assert 'href="/jobs?folder=data"' not in page
    folders_body = folders_body.split("</tbody>", 1)[0]
    assert 'href="/jobs?folder=TSG"' in folders_body and "3 jobs, 1 flow" in folders_body
    assert "confirm-delete" not in folders_body
    assert current(page) == ["/jobs"]
    assert "1 job, 1 flow, 2 folders" in page


def test_folder_counts_in_the_panel(client, tree, outside):
    page = client.get("/jobs").text
    nav = page.split('id="jf-nav"', 1)[1].split("</nav>", 1)[0]

    def count(href: str) -> str:
        m = re.search(re.escape(f'href="{href}"') + r".*?</span>(\d+)</span>", nav, re.S)
        assert m, href
        return m.group(1)

    assert count("/jobs") == "7"
    assert count("/jobs?folder=TSG") == "4"
    assert count("/jobs?folder=TSG/Price%20Increase") == "3"
    assert count(f"/jobs?folder=@{outside.id}") == "2"
    assert 'aria-expanded="true"' in nav and "Contoso Sales" in nav


def test_opening_a_folder_and_drilling_down(client, tree):
    page = client.get("/jobs?folder=TSG").text
    assert names_in_order(page) == ["tsg-load", "Price Increase"]
    assert current(page) == ["/jobs?folder=TSG"]
    assert '<code class="muted">tsg-load.yaml</code>' in page
    page = client.get("/jobs?folder=TSG/Price%20Increase").text
    assert names_in_order(page) == ["cohort-prices", "run-all", "Wave 2"]
    assert '<code class="muted">1.1 Cohort - prices.yaml</code>' in page
    assert "wave-late" not in page
    page = client.get("/jobs?folder=TSG/Price%20Increase/Wave%202").text
    assert names_in_order(page) == ["wave-late"]
    assert current(page) == ["/jobs?folder=TSG/Price%20Increase/Wave%202"]
    # The panel is opened down to the selected folder.
    nav = page.split('id="jf-nav"', 1)[1].split("</nav>", 1)[0]
    assert nav.count('aria-expanded="true"') == 3


def test_breadcrumb_and_up(client, tree):
    page = client.get("/jobs?folder=TSG/Price%20Increase").text
    crumbs = page.split('class="jf-crumbs"', 1)[1].split("</nav>", 1)[0]
    assert re.findall(r'href="([^"]+)"', crumbs) == ["/jobs", "/jobs?folder=TSG"]
    assert 'aria-current="location"' in crumbs and "Price Increase</span>" in crumbs
    up = re.search(r'class="btn ghost small icon-only jf-up" href="([^"]+)"', page)
    assert up and up.group(1) == "/jobs?folder=TSG"
    root = client.get("/jobs").text
    assert "jf-up" not in root


def test_filter_within_the_folder_or_search_every_folder_below(client, tree):
    page = client.get("/jobs?folder=TSG&q=late").text
    assert 'value="late"' in page and "Filter this folder" in page
    assert "wave-late" not in page
    deep = client.get("/jobs?folder=TSG&deep=1&q=late").text
    assert re.search(r'id="jf-deep" checked', deep)
    assert names_in_order(deep) == ["cohort-prices", "run-all", "tsg-load", "wave-late"]
    assert '<code class="muted">Price Increase/Wave 2/late.yaml</code>' in deep
    assert '<tbody class="jf-folders"' not in deep and "<th>Path</th>" in deep
    everything = client.get("/jobs?deep=1").text
    assert "old-load" in everything and "wave-late" in everything


def test_a_second_project_outside_the_jobs_folder(client, tree, outside):
    page = client.get(f"/jobs?folder=@{outside.id}").text
    assert names_in_order(page) == ["people-load", "Monthly"]
    assert f"/jobs/edit?job=%40{outside.id}/people.yaml" in page
    assert "contoso-contacts" not in page
    page = client.get(f"/jobs?folder=@{outside.id}/Monthly").text
    assert names_in_order(page) == ["orders"]
    assert '<code class="muted">orders.yaml</code>' in page
    crumbs = page.split('class="jf-crumbs"', 1)[1].split("</nav>", 1)[0]
    assert f'href="/jobs?folder=@{outside.id}"' in crumbs and "Contoso Sales" in crumbs
    # The old ?project= URL opens the same folder.
    legacy = client.get(f"/jobs?project={outside.id}").text
    assert current(legacy) == [f"/jobs?folder=@{outside.id}"]


def test_project_inside_the_jobs_folder_is_a_folder_with_actions(client, tree):
    e = projects.Registry().add(tree / "TSG")
    projects.save_settings(tree / "TSG", projects.ProjectSettings(source="C:/legacy/TSG.dtproj"))
    page = client.get(f"/jobs?project={e.id}").text
    assert current(page) == ["/jobs?folder=TSG"]
    assert client.get(f"/jobs?folder=@{e.id}").status_code == 200
    actions = page.split('class="jf-actions"', 1)[1].split('<ul class="jf-sub"', 1)[0]
    assert f"/projects/settings?project={e.id}" in actions
    assert f"/projects/confirm-remove?project={e.id}" in actions
    assert f"/projects/confirm-reimport?project={e.id}" in actions
    assert f'data-reveal="{tree / "TSG"}"' in actions
    # The actions follow into sub-folders of the project.
    sub = client.get("/jobs?folder=TSG/Price%20Increase").text
    assert f"/projects/confirm-remove?project={e.id}" in sub
    assert client.get(f"/projects/confirm-remove?project={e.id}").status_code == 200
    assert client.get(f"/projects/confirm-reimport?project={e.id}").status_code == 200


def test_popovers_are_wide(client, tree, outside):
    page = client.get(f"/jobs?folder=@{outside.id}").text
    for pid in (
        "project-settings-pop",
        "bundle-pop",
        "new-job-pop",
        "new-flow-pop",
        "add-folder-pop",
        "new-folder-pop",
    ):
        m = re.search(r'<details class="([^"]+)" id="' + pid + '"', page)
        assert m and "pop-wide" in m.group(1) and "pop-float" in m.group(1), pid
    assert "projects-pop" not in page and "Jobs folder</option>" not in page
    css = (Path(jobfolders.__file__).parent / "static" / "app.css").read_text(encoding="utf-8")
    block = css.split("/* jobs page: folder sidebar and menus */", 1)[1]
    assert "min(26rem" in block and "min(36rem, 92vw)" in block
    assert block.rstrip().endswith("/* end jobs page */")


def test_unknown_or_escaping_folders_fall_back(client, tree, outside):
    for bad in ("nope", "../outside", "TSG/../../x", "@nope", "@nope/x", "/etc", "C:/x", "\x00"):
        r = client.get("/jobs", params={"folder": bad})
        assert r.status_code == 400, bad
        assert 'class="msg err"' in r.text and current(r.text) == ["/jobs"], bad
    # An existing folder without jobs opens (an empty one, just made).
    (tree / "Empty").mkdir()
    r = client.get("/jobs?folder=Empty")
    assert r.status_code == 200 and "No jobs in Empty" in r.text
    r = client.get("/jobs?folder=data")
    assert r.status_code == 200 and current(r.text) == ["/jobs?folder=data"]


def test_htmx_folder_switch_returns_the_page(client, tree):
    r = client.get("/jobs?folder=TSG", headers={"HX-Request": "true", "HX-Boosted": "true"})
    assert r.status_code == 200 and 'id="jobs-page"' in r.text
    assert 'hx-boost="true" hx-target="#jobs-page"' in r.text


def test_new_job_flow_and_folder_land_in_the_open_folder(client, tree, outside):
    r = client.post("/jobs/new?folder=TSG/Price%20Increase", data={"name": "fresh"}, headers=HX)
    assert r.status_code == 204
    assert r.headers["hx-redirect"] == "/jobs/edit?job=TSG%2FPrice+Increase%2Ffresh.yaml"
    assert (tree / "TSG" / "Price Increase" / "fresh.yaml").exists()
    r = client.post(
        f"/flows/new?folder=@{outside.id}/Monthly", data={"name": "monthly"}, headers=HX
    )
    assert r.status_code == 204
    assert (Path(outside.path) / "Monthly" / "monthly.flow.yaml").exists()
    r = client.post("/jobs/new?folder=../x", data={"name": "evil"}, headers=HX)
    assert r.status_code == 400 and not (tree.parent / "x").exists()
    page = client.get("/jobs?folder=TSG").text
    assert 'action="/jobs/new?folder=TSG&amp;profile=dev"' in page
    assert 'action="/flows/new?folder=TSG&amp;profile=dev"' in page
    r = client.post("/jobs/folders/new?folder=TSG", data={"name": "Wave 3"}, headers=HX)
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/jobs?folder=TSG/Wave%203"
    assert (tree / "TSG" / "Wave 3").is_dir()
    page = client.get("/jobs?folder=TSG").text
    assert 'href="/jobs?folder=TSG/Wave%203"' in page and ">empty<" in page
    for bad in ("../up", ".hidden", "Wave 3"):
        r = client.post("/jobs/folders/new?folder=TSG", data={"name": bad}, headers=HX)
        assert r.status_code == 400, bad
    assert client.post("/jobs/folders/new", data={"name": "x"}).status_code == 403


def test_duplicate_and_delete_stay_in_the_folder(client, tree):
    r = client.post(
        "/jobs/duplicate?job=TSG/tsg-load.yaml",
        data={"csrf": TOKEN, "name": "tsg-copy"},
        headers=HX,
    )
    assert r.status_code == 204 and (tree / "TSG" / "tsg-copy.yaml").exists()
    r = client.post("/jobs/delete?job=TSG/tsg-copy.yaml", headers=HX)
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/jobs?folder=TSG"


def test_cloud_only_folder_has_a_badge(client, tree, monkeypatch):
    write(tree, "Cloudy/later.yaml", job("later"))
    pretend_dataless(monkeypatch, {tree / "Cloudy"})
    page = client.get("/jobs").text
    nav = page.split('id="jf-nav"', 1)[1].split("</nav>", 1)[0]
    assert 'href="/jobs?folder=Cloudy"' in nav and "jf-cloud" in nav
    assert "still downloading" in page and 'hx-trigger="every 5s"' in page
