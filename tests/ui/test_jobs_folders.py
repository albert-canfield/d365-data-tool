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
    write(jobs_dir, "Fabrikam/fabrikam-load.yaml", job("fabrikam-load"))
    write(jobs_dir, "Fabrikam/Spring prices/1.1 Cohort - prices.yaml", job("cohort-prices"))
    write(jobs_dir, "Fabrikam/Spring prices/run-all.flow.yaml", "flow: run-all\ntasks: []\n")
    write(jobs_dir, "Fabrikam/Spring prices/Wave 2/late.yaml", job("wave-late"))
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
    assert names_in_order(page)[:4] == [
        "contoso-contacts",
        "contoso-nightly",
        "Archive",
        "Fabrikam",
    ]
    jobs_body, folders_body = page.split('<tbody class="jf-folders"', 1)
    assert "/jobs/edit?job=contacts.yaml" in jobs_body
    assert "fabrikam-load" not in page and "cohort-prices" not in page
    # Folders without jobs (data/) are not listed; folder rows have no delete.
    assert 'href="/jobs?folder=data"' not in page
    folders_body = folders_body.split("</tbody>", 1)[0]
    assert 'href="/jobs?folder=Fabrikam"' in folders_body and "3 jobs, 1 flow" in folders_body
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
    assert count("/jobs?folder=Fabrikam") == "4"
    assert count("/jobs?folder=Fabrikam/Spring%20prices") == "3"
    assert count(f"/jobs?folder=@{outside.id}") == "2"
    assert 'aria-expanded="true"' in nav and "Contoso Sales" in nav


def test_opening_a_folder_and_drilling_down(client, tree):
    page = client.get("/jobs?folder=Fabrikam").text
    assert names_in_order(page) == ["fabrikam-load", "Spring prices"]
    assert current(page) == ["/jobs?folder=Fabrikam"]
    assert '<code class="muted">fabrikam-load.yaml</code>' in page
    page = client.get("/jobs?folder=Fabrikam/Spring%20prices").text
    assert names_in_order(page) == ["cohort-prices", "run-all", "Wave 2"]
    assert '<code class="muted">1.1 Cohort - prices.yaml</code>' in page
    assert "wave-late" not in page
    page = client.get("/jobs?folder=Fabrikam/Spring%20prices/Wave%202").text
    assert names_in_order(page) == ["wave-late"]
    assert current(page) == ["/jobs?folder=Fabrikam/Spring%20prices/Wave%202"]
    # The panel is opened down to the selected folder.
    nav = page.split('id="jf-nav"', 1)[1].split("</nav>", 1)[0]
    assert nav.count('aria-expanded="true"') == 3


def test_breadcrumb_and_up(client, tree):
    page = client.get("/jobs?folder=Fabrikam/Spring%20prices").text
    crumbs = page.split('class="jf-crumbs"', 1)[1].split("</nav>", 1)[0]
    assert re.findall(r'href="([^"]+)"', crumbs) == ["/jobs", "/jobs?folder=Fabrikam"]
    assert 'aria-current="location"' in crumbs and "Spring prices</span>" in crumbs
    up = re.search(r'class="btn ghost small icon-only jf-up" href="([^"]+)"', page)
    assert up and up.group(1) == "/jobs?folder=Fabrikam"
    root = client.get("/jobs").text
    assert "jf-up" not in root


def test_filter_within_the_folder_or_search_every_folder_below(client, tree):
    page = client.get("/jobs?folder=Fabrikam&q=late").text
    assert 'value="late"' in page and "Filter this folder" in page
    assert "wave-late" not in page
    deep = client.get("/jobs?folder=Fabrikam&deep=1&q=late").text
    assert re.search(r'id="jf-deep" checked', deep)
    assert names_in_order(deep) == ["cohort-prices", "fabrikam-load", "run-all", "wave-late"]
    assert '<code class="muted">Spring prices/Wave 2/late.yaml</code>' in deep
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
    e = projects.Registry().add(tree / "Fabrikam")
    projects.save_settings(
        tree / "Fabrikam", projects.ProjectSettings(source="C:/legacy/Fabrikam.dtproj")
    )
    page = client.get(f"/jobs?project={e.id}").text
    assert current(page) == ["/jobs?folder=Fabrikam"]
    assert client.get(f"/jobs?folder=@{e.id}").status_code == 200
    row = nav_row(page, "/jobs?folder=Fabrikam")
    assert ">SSIS</span>" in row and 'hx-get="/jobs/folders/menu?folder=Fabrikam"' in row
    menu = items(client, "Fabrikam")
    assert menu == [
        "Settings",
        "Check environments",
        "Reveal",
        "Re-import",
        "New folder here",
        "Remove from list",
    ]
    text = client.get("/jobs/folders/menu?folder=Fabrikam").text
    assert f"/projects/confirm-remove?project={e.id}" in text
    assert f"/projects/confirm-reimport?project={e.id}" in text
    assert f'data-reveal="{tree / "Fabrikam"}"' in text and "files are kept" in text
    form = client.get("/jobs/folders/menu?folder=Fabrikam&panel=settings").text
    assert f'action="/projects/settings?project={e.id}"' in form
    assert f'name="csrf" value="{TOKEN}"' in form
    # The same menu through the project ref.
    assert items(client, f"@{e.id}")[0] == "Settings"
    # Its sub-folders are plain folders.
    assert items(client, "Fabrikam/Spring%20prices")[1:4] == ["Reveal", "New folder here", "Rename"]
    assert client.get(f"/projects/confirm-remove?project={e.id}").status_code == 200
    assert client.get(f"/projects/confirm-reimport?project={e.id}").status_code == 200


def nav_row(page: str, href: str) -> str:
    nav = page.split('id="jf-nav"', 1)[1].split("</nav>", 1)[0]
    m = re.search(
        r'<div class="jf-row[^"]*"[^>]*>(?:(?!<div class="jf-row).)*?href="'
        + re.escape(href)
        + r'".*?</details>',
        nav,
        re.S,
    )
    assert m, href
    return m.group(0)


def items(client, ref: str) -> list[str]:
    """The menu items a folder's cog opens, by their first word or two."""
    text = client.get(f"/jobs/folders/menu?folder={ref}").text
    out = []
    for label in re.findall(r'role="menuitem"[^>]*>\s*<svg.*?</svg>\s*([^<&]+)', text, re.S):
        label = label.strip()
        for short in ("Reveal", "Re-import"):
            if label.startswith(short):
                label = short
        out.append(label)
    return out


def test_every_folder_has_a_cog_menu(client, tree, outside):
    page = client.get("/jobs?folder=Fabrikam").text
    nav = page.split('id="jf-nav"', 1)[1].split("</nav>", 1)[0]
    rows = nav.count('class="jf-row')
    assert rows >= 7 and nav.count('class="pop pop-float jf-menu"') == rows
    assert nav.count("#settings") == rows and 'aria-label="Actions for All jobs"' in nav
    assert "jf-actions" not in page
    root = nav_row(page, "/jobs")
    assert 'hx-get="/jobs/folders/menu"' in root and 'hx-trigger="toggle[this.open]"' in root
    assert 'hx-select="unset"' in root and 'hx-boost="false"' in root
    assert items(client, "") == ["Check environments", "Reveal", "New folder here"]
    assert items(client, "Fabrikam") == [
        "Check environments",
        "Reveal",
        "New folder here",
        "Rename",
        "Delete folder",
    ]
    assert items(client, f"@{outside.id}") == [
        "Settings",
        "Check environments",
        "Reveal",
        "New folder here",
        "Remove from list",
    ]
    assert items(client, f"@{outside.id}/Monthly")[3] == "Rename"
    # A listed project whose folder is gone can only be removed from the list.
    gone = Path(outside.path)
    for p in sorted(gone.rglob("*"), reverse=True):
        p.unlink() if p.is_file() else p.rmdir()
    gone.rmdir()
    assert items(client, f"@{outside.id}") == ["Remove from list"]
    bad = client.get("/jobs/folders/menu?folder=../x")
    assert "msg err" in bad.text and "menuitem" not in bad.text
    # Panels only for the folders they suit.
    assert "Create folder" in client.get("/jobs/folders/menu?panel=new").text
    assert (
        "/projects/settings"
        not in client.get("/jobs/folders/menu?folder=Fabrikam&panel=settings").text
    )
    assert "Rename" not in client.get("/jobs/folders/menu?panel=rename").text


def test_rename_a_folder(client, tree, outside):
    form = client.get("/jobs/folders/menu?folder=Fabrikam/Spring%20prices&panel=rename").text
    assert 'action="/jobs/folders/rename?folder=Fabrikam/Spring%20prices"' in form
    assert 'value="Spring prices"' in form and f'name="csrf" value="{TOKEN}"' in form
    r = client.post(
        "/jobs/folders/rename?folder=Fabrikam/Spring%20prices", data={"name": "Prices"}, headers=HX
    )
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/jobs?folder=Fabrikam/Prices"
    assert (tree / "Fabrikam" / "Prices" / "Wave 2" / "late.yaml").exists()
    assert not (tree / "Fabrikam" / "Spring prices").exists()
    r = client.post(
        f"/jobs/folders/rename?folder=@{outside.id}/Monthly",
        data={"name": "Monthly runs"},
        headers=HX,
    )
    assert r.status_code == 204
    assert r.headers["hx-redirect"] == f"/jobs?folder=@{outside.id}/Monthly%20runs"
    assert (Path(outside.path) / "Monthly runs" / "orders.yaml").exists()


def test_rename_refuses_clashes_bad_names_and_escapes(client, tree, outside):
    for name in ("Archive", "../up", ".hidden", "a/b", "trailing.", ""):
        r = client.post("/jobs/folders/rename?folder=Fabrikam", data={"name": name}, headers=HX)
        assert r.status_code == 400, name
        assert 'class="msg err"' in r.text, name
    assert (tree / "Fabrikam").is_dir() and (tree / "Archive" / "old.yaml").exists()
    for ref in ("", "../x", "Fabrikam/../..", "/etc", "@nope/x", f"@{outside.id}", ".git"):
        r = client.post(
            "/jobs/folders/rename", params={"folder": ref}, data={"name": "Moved"}, headers=HX
        )
        assert r.status_code == 400, ref
    assert not (tree / "Moved").exists() and not (tree.parent / "Moved").exists()
    # A listed project inside the jobs folder, or a folder holding one, keeps its name.
    projects.Registry().add(tree / "Fabrikam" / "Spring prices")
    for ref in ("Fabrikam", "Fabrikam/Spring prices"):
        r = client.post(
            "/jobs/folders/rename", params={"folder": ref}, data={"name": "Moved"}, headers=HX
        )
        assert r.status_code == 400 and "listed project" in r.text, ref
    assert client.post("/jobs/folders/rename?folder=Archive", data={"name": "x"}).status_code == 403


def test_delete_only_empty_folders(client, tree, outside):
    (tree / "Archive" / "Empty" / "Deeper").mkdir(parents=True)
    (tree / "Archive" / "Empty" / ".DS_Store").write_text("", encoding="utf-8")
    text = client.get("/jobs/folders/menu?folder=Archive/Empty").text
    assert 'hx-get="/jobs/folders/confirm-delete?folder=Archive/Empty"' in text
    assert 'aria-disabled="true"' not in text
    confirm = client.get("/jobs/folders/confirm-delete?folder=Archive/Empty", headers=HX).text
    assert (
        'role="alertdialog"' in confirm and "/jobs/folders/delete?folder=Archive%2FEmpty" in confirm
    )
    r = client.post("/jobs/folders/delete?folder=Archive/Empty", headers=HX)
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/jobs?folder=Archive"
    assert not (tree / "Archive" / "Empty").exists() and (tree / "Archive" / "old.yaml").exists()
    # A folder with jobs, or with any other file, is kept: the item is disabled and the
    # server refuses too.
    text = client.get("/jobs/folders/menu?folder=Archive").text
    assert 'aria-disabled="true"' in text and "Move or delete its jobs first" in text
    assert "confirm-delete" not in text
    write(tree, "Archive/Notes/readme.txt", "keep me\n")
    text = client.get("/jobs/folders/menu?folder=Archive/Notes").text
    assert 'aria-disabled="true"' in text and "files in it" in text
    write(tree, "Archive/Versions/.history/v1.yaml", "job: v1\n")
    for ref in ("Archive", "Archive/Notes", "Archive/Versions", "Fabrikam"):
        assert "msg err" in client.get("/jobs/folders/confirm-delete", params={"folder": ref}).text
        r = client.post("/jobs/folders/delete", params={"folder": ref}, headers=HX)
        assert r.status_code == 204 and "error=" in r.headers["hx-redirect"], ref
    assert (tree / "Archive" / "Notes" / "readme.txt").exists()
    assert (tree / "Archive" / "Versions" / ".history" / "v1.yaml").exists()
    assert (tree / "Fabrikam" / "fabrikam-load.yaml").exists()
    # Tops, projects and escaping refs are never deleted.
    (tree.parent / "victim").mkdir()
    for ref in ("", f"@{outside.id}", "../victim", "/tmp", "@nope/x"):
        r = client.post("/jobs/folders/delete", params={"folder": ref}, headers=HX)
        assert "error=" in r.headers["hx-redirect"], ref
    assert (tree.parent / "victim").is_dir() and Path(outside.path).is_dir()
    empty = Path(outside.path) / "Later"
    empty.mkdir()
    projects.Registry().add(empty)
    r = client.post(f"/jobs/folders/delete?folder=@{outside.id}/Later", headers=HX)
    assert "error=" in r.headers["hx-redirect"] and empty.is_dir()
    assert client.post("/jobs/folders/delete?folder=Archive/Notes").status_code == 403


def test_new_folder_inside_a_project(client, tree, outside):
    form = client.get(f"/jobs/folders/menu?folder=@{outside.id}/Monthly&panel=new").text
    assert f'action="/jobs/folders/new?folder=%40{outside.id}/Monthly"' in form
    assert f'name="csrf" value="{TOKEN}"' in form
    r = client.post(
        f"/jobs/folders/new?folder=@{outside.id}/Monthly", data={"name": "2027"}, headers=HX
    )
    assert r.status_code == 204
    assert r.headers["hx-redirect"] == f"/jobs?folder=@{outside.id}/Monthly/2027"
    assert (Path(outside.path) / "Monthly" / "2027").is_dir()
    r = client.post(f"/jobs/folders/new?folder=@{outside.id}", data={"name": "Weekly"}, headers=HX)
    assert r.status_code == 204 and (Path(outside.path) / "Weekly").is_dir()
    r = client.post(f"/jobs/folders/new?folder=@{outside.id}/../x", data={"name": "y"}, headers=HX)
    assert r.status_code == 400


def test_popovers_are_wide(client, tree, outside):
    page = client.get(f"/jobs?folder=@{outside.id}").text
    for pid in (
        "bundle-pop",
        "new-job-pop",
        "new-flow-pop",
        "add-folder-pop",
    ):
        m = re.search(r'<details class="([^"]+)" id="' + pid + '"', page)
        assert m and "pop-wide" in m.group(1) and "pop-float" in m.group(1), pid
    assert "projects-pop" not in page and "Jobs folder</option>" not in page
    css = (Path(jobfolders.__file__).parent / "static" / "app.css").read_text(encoding="utf-8")
    block = css.split("/* jobs page: folder sidebar and menus */", 1)[1]
    assert "min(26rem" in block and "min(36rem, 92vw)" in block
    assert block.rstrip().endswith("/* end jobs page */")


def test_unknown_or_escaping_folders_fall_back(client, tree, outside):
    for bad in (
        "nope",
        "../outside",
        "Fabrikam/../../x",
        "@nope",
        "@nope/x",
        "/etc",
        "C:/x",
        "\x00",
    ):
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
    r = client.get("/jobs?folder=Fabrikam", headers={"HX-Request": "true", "HX-Boosted": "true"})
    assert r.status_code == 200 and 'id="jobs-page"' in r.text
    assert 'hx-boost="true" hx-target="#jobs-page"' in r.text


def test_new_job_flow_and_folder_land_in_the_open_folder(client, tree, outside):
    r = client.post("/jobs/new?folder=Fabrikam/Spring%20prices", data={"name": "fresh"}, headers=HX)
    assert r.status_code == 204
    assert r.headers["hx-redirect"] == "/jobs/edit?job=Fabrikam%2FSpring+prices%2Ffresh.yaml"
    assert (tree / "Fabrikam" / "Spring prices" / "fresh.yaml").exists()
    r = client.post(
        f"/flows/new?folder=@{outside.id}/Monthly", data={"name": "monthly"}, headers=HX
    )
    assert r.status_code == 204
    assert (Path(outside.path) / "Monthly" / "monthly.flow.yaml").exists()
    r = client.post("/jobs/new?folder=../x", data={"name": "evil"}, headers=HX)
    assert r.status_code == 400 and not (tree.parent / "x").exists()
    page = client.get("/jobs?folder=Fabrikam").text
    assert 'action="/jobs/new?folder=Fabrikam&amp;profile=dev"' in page
    assert 'action="/flows/new?folder=Fabrikam&amp;profile=dev"' in page
    r = client.post("/jobs/folders/new?folder=Fabrikam", data={"name": "Wave 3"}, headers=HX)
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/jobs?folder=Fabrikam/Wave%203"
    assert (tree / "Fabrikam" / "Wave 3").is_dir()
    page = client.get("/jobs?folder=Fabrikam").text
    assert 'href="/jobs?folder=Fabrikam/Wave%203"' in page and ">empty<" in page
    for bad in ("../up", ".hidden", "Wave 3"):
        r = client.post("/jobs/folders/new?folder=Fabrikam", data={"name": bad}, headers=HX)
        assert r.status_code == 400, bad
    assert client.post("/jobs/folders/new", data={"name": "x"}).status_code == 403


def test_duplicate_and_delete_stay_in_the_folder(client, tree):
    r = client.post(
        "/jobs/duplicate?job=Fabrikam/fabrikam-load.yaml",
        data={"csrf": TOKEN, "name": "fabrikam-copy"},
        headers=HX,
    )
    assert r.status_code == 204 and (tree / "Fabrikam" / "fabrikam-copy.yaml").exists()
    r = client.post("/jobs/delete?job=Fabrikam/fabrikam-copy.yaml", headers=HX)
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/jobs?folder=Fabrikam"


def test_duplicate_a_flow_next_to_it(client, tree):
    page = client.get("/jobs?folder=Fabrikam/Spring%20prices").text
    assert 'action="/jobs/duplicate?job=Fabrikam/Spring%20prices/run-all.flow.yaml"' in page
    r = client.post(
        "/jobs/duplicate?job=Fabrikam/Spring%20prices/run-all.flow.yaml",
        data={"csrf": TOKEN, "name": "run-all copy"},
        headers=HX,
    )
    copy = tree / "Fabrikam" / "Spring prices" / "run-all-copy.flow.yaml"
    assert r.status_code == 204 and copy.read_text().startswith("flow: run-all copy")
    assert r.headers["hx-redirect"].startswith("/flows/edit?flow=Fabrikam")
    again = client.post(
        "/jobs/duplicate?job=Fabrikam/Spring%20prices/run-all.flow.yaml",
        data={"csrf": TOKEN, "name": "run-all copy"},
        headers=HX,
    )
    assert "already exists" in again.text


def test_cloud_only_folder_has_a_badge(client, tree, monkeypatch):
    write(tree, "Cloudy/later.yaml", job("later"))
    pretend_dataless(monkeypatch, {tree / "Cloudy"})
    page = client.get("/jobs").text
    nav = page.split('id="jf-nav"', 1)[1].split("</nav>", 1)[0]
    assert 'href="/jobs?folder=Cloudy"' in nav and "jf-cloud" in nav
    assert "still downloading" in page and 'hx-trigger="every 5s"' in page


def test_rename_is_greyed_out_on_folders_holding_a_project(client, tree, home):
    projects.Registry().add(tree / "Fabrikam" / "Spring prices")
    menu = client.get("/jobs/folders/menu?folder=Fabrikam").text
    assert 'aria-disabled="true" title="Fabrikam is or holds the listed project' in menu
    assert "panel=rename" not in menu
    assert (
        "Rename Fabrikam" not in client.get("/jobs/folders/menu?folder=Fabrikam&panel=rename").text
    )
    assert "panel=rename" in client.get("/jobs/folders/menu?folder=Archive").text


def test_open_job_and_flow_show_their_folders_in_the_breadcrumb(client, tree, outside):
    def crumbs(url: str) -> list[str]:
        page = client.get(url).text
        nav = page.split('class="crumbs"', 1)[1].split("</ol>", 1)[0]
        links = re.findall(r'<a href="(/jobs\?[^"]*|/jobs)"', nav)
        return [re.sub(r"[?&](amp;)?profile=[^&]*$", "", u) for u in links]

    job = crumbs("/jobs/edit?job=Fabrikam/Spring%20prices/Wave%202/late.yaml")
    assert job == [
        "/jobs",
        "/jobs?folder=Fabrikam",
        "/jobs?folder=Fabrikam/Spring%20prices",
        "/jobs?folder=Fabrikam/Spring%20prices/Wave%202",
    ]
    flow = crumbs("/flows/edit?flow=Fabrikam/Spring%20prices/run-all.flow.yaml")
    assert flow[-1] == "/jobs?folder=Fabrikam/Spring%20prices"
    assert crumbs(f"/jobs/edit?job=@{outside.id}/Monthly/orders.yaml") == [
        "/jobs",
        f"/jobs?folder=@{outside.id}",
        f"/jobs?folder=@{outside.id}/Monthly",
    ]
    assert crumbs("/jobs/edit?job=contacts.yaml") == ["/jobs"]
