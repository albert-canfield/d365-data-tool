"""Project folders in the UI: the list, jobs in a second folder, the folder browser, the
Files & folders section and re-import."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from conftest import TOKEN
from designer_fixtures import write

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "importers"))

from ssis_fixtures import build_package  # noqa: E402

from d365tool import projects  # noqa: E402
from d365tool.jobs import history, load_job  # noqa: E402

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}

PEOPLE = "id,name\n1,Ana\n2,Ben\n"
JOB = """\
job: people-load
sources:
  people:
    type: csv
    path: files/people.csv
steps: []
destinations: []
"""
SCRIPT_JOB = """\
job: exporter
sources:
  people:
    type: csv
    path: files/people.csv
steps:
  - name: out
    script:
      language: csharp
      inputs: [people]
      output: none
      code: |
        public override void PreExecute() {
            var w = new System.IO.StreamWriter(@"C:\\Contoso\\Exports\\out.csv");
            var u = @"\\\\fileserver\\share\\in.csv";
            var e = "E:\\\\Other\\\\z.csv";
        }
destinations: []
"""


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


@pytest.fixture
def user_home(tmp_path, monkeypatch):
    h = tmp_path / "userhome"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    return h


@pytest.fixture
def second(tmp_path):
    """A project folder outside the jobs folder, on the project list."""
    d = tmp_path / "elsewhere" / "Contoso Sales"
    write(d, "files/people.csv", PEOPLE)
    write(d, "people.yaml", JOB)
    write(
        d,
        "nightly.flow.yaml",
        "flow: nightly\ntasks:\n  - name: load\n    type: job\n    job: people.yaml\n",
    )
    e = projects.Registry().add(d)
    return e


def test_unknown_and_traversing_refs_are_refused(client, second):
    assert client.get("/jobs/edit?job=@nope/people.yaml").status_code == 400
    assert client.get(f"/jobs/edit?job=@{second.id}/../outside.yaml").status_code == 400
    assert client.get(f"/jobs/edit?job=@{second.id}/%2e%2e/x.yaml").status_code == 400
    assert client.get("/jobs?project=nope").status_code == 400
    r = client.get(f"/jobs/edit?job=@{second.id}/d365-project.yaml")
    assert r.status_code == 400


def test_jobs_page_lists_and_switches_projects(client, jobs_dir, second):
    write(jobs_dir, "root.yaml", "job: root-job\nsteps: []\n")
    page = client.get("/jobs").text
    assert "root.yaml" in page and "people.yaml" not in page
    assert f'href="/jobs?folder=@{second.id}"' in page and "Contoso Sales" in page
    assert "Add an existing folder" in page and "data-folder-pick" in page
    page = client.get(f"/jobs?project={second.id}").text
    assert f"/jobs/edit?job=%40{second.id}/people.yaml" in page and "root.yaml" not in page
    assert '<code class="muted">people.yaml</code>' in page
    assert f"/flows/edit?flow=%40{second.id}/nightly.flow.yaml" in page
    assert projects.Registry().get(second.id).last_opened is not None
    # The list shows counts; removing keeps the files.
    assert '<span class="sr-only">, </span>2</span>' in page
    r = client.post(f"/projects/remove?project={second.id}", headers=HX)
    assert r.status_code == 204
    assert projects.Registry().get(second.id) is None
    assert (Path(second.path) / "people.yaml").exists()
    assert client.get(f"/jobs/edit?job=@{second.id}/people.yaml").status_code == 400


def test_designer_code_runs_and_new_job_in_a_second_project(client, second):
    ref = f"@{second.id}/people.yaml"
    r = client.get(f"/jobs/edit?job={ref}")
    assert r.status_code == 200 and "people-load" in r.text
    r = client.post(f"/jobs/preview?job={ref}&node=source:people", headers=H)
    assert "Ana" in r.text, r.text[:800]
    r = client.get(f"/jobs/code?job={ref}")
    assert r.status_code == 200 and "people-load" in r.text
    r = client.post(f"/flows/validate?flow=@{second.id}/nightly.flow.yaml", headers=HX)
    assert r.status_code == 200
    r = client.post(f"/jobs/new?project={second.id}", data={"name": "fresh"}, headers=HX)
    assert r.status_code == 204
    assert r.headers["hx-redirect"] == f"/jobs/edit?job=%40{second.id}%2Ffresh.yaml"
    assert load_job(Path(second.path) / "fresh.yaml").job == "fresh"
    r = client.post(f"/flows/new?project={second.id}", data={"name": "later"}, headers=HX)
    assert (Path(second.path) / "later.flow.yaml").exists()
    # Saving through the designer records a version in that folder.
    r = client.post(
        f"/jobs/node?job={ref}&node=job",
        data={"csrf": TOKEN, "f.job": "people-load", "f.description": "Loads people"},
        headers=HX,
    )
    assert "Saved." in r.text, r.text[:800]
    assert history.FileHistory(Path(second.path) / "people.yaml").versions()


def test_existing_job_urls_for_the_jobs_folder_still_work(client, jobs_dir, second):
    write(jobs_dir, "imported/mini/a.yaml", "job: a\nsteps: []\n")
    projects.Registry().add(jobs_dir / "imported" / "mini")
    assert client.get("/jobs/edit?job=imported/mini/a.yaml").status_code == 200
    mini = projects.Registry().by_path(jobs_dir / "imported" / "mini")
    page = client.get(f"/jobs?project={mini.id}").text
    # A project inside the jobs folder keeps its plain refs.
    assert "imported/mini/a.yaml" in page and f"@{mini.id}/a.yaml" not in page


def test_add_project_folder(client, user_home, tmp_path):
    d = user_home / "Projects" / "Contoso"
    d.mkdir(parents=True)
    r = client.post("/projects/add", data={"path": str(d)}, headers=HX)
    assert r.status_code == 204
    e = projects.Registry().by_path(d)
    assert e is not None and r.headers["hx-redirect"] == f"/jobs?project={e.id}"
    outside = tmp_path / "not-home"
    outside.mkdir()
    r = client.post("/projects/add", data={"path": str(outside)}, headers=HX)
    assert "Choose folder" in r.text and projects.Registry().by_path(outside) is None
    r = client.post("/projects/add", data={"path": "relative/folder"}, headers=HX)
    assert "full path" in r.text
    projects.grant(outside)
    r = client.post("/projects/add", data={"path": str(outside)}, headers=HX)
    assert r.status_code == 204 and projects.Registry().by_path(outside) is not None


def test_project_settings_saved_in_the_folder(client, second):
    r = client.post(
        f"/projects/settings?project={second.id}",
        data={"csrf": TOKEN, "name": "Contoso", "files_folder": "data\\in", "profile": "dev"},
        headers=HX,
    )
    assert r.status_code == 204
    s = projects.load_settings(Path(second.path))
    assert (s.files_folder, s.profile, s.name) == ("data/in", "dev", "Contoso")
    assert projects.Registry().get(second.id).name == "Contoso"
    r = client.post(
        f"/projects/settings?project={second.id}",
        data={"csrf": TOKEN, "files_folder": "../outside"},
        headers=HX,
    )
    assert "inside the project" in r.text


# folder browser


def test_folder_browser_stays_in_the_home_folder(client, user_home, tmp_path):
    (user_home / "Documents" / "Jobs").mkdir(parents=True)
    (user_home / ".hidden").mkdir()
    (tmp_path / "secret").mkdir()
    (user_home / "link").symlink_to(tmp_path / "secret")
    r = client.get("/projects/browse")
    assert r.status_code == 200
    assert "<span>Documents</span>" in r.text
    assert "<span>.hidden</span>" not in r.text and "<span>link</span>" not in r.text
    r = client.get("/projects/browse", params={"path": str(user_home / "Documents")})
    assert "Jobs" in r.text and f'data-path="{user_home / "Documents"}"' in r.text
    for bad in (str(tmp_path / "secret"), str(user_home / ".." / "secret"), "../secret", "/"):
        r = client.get("/projects/browse", params={"path": bad})
        assert "outside the area you can browse" in r.text, bad
        assert f'data-path="{user_home}"' in r.text
    r = client.get("/projects/browse", params={"path": str(user_home / "link")})
    assert "outside the area you can browse" in r.text


def test_folder_browser_creates_folders(client, user_home):
    r = client.post(
        "/projects/mkdir", params={"path": str(user_home)}, data={"name": "Contoso"}, headers=H
    )
    assert (user_home / "Contoso").is_dir() and f'data-path="{user_home / "Contoso"}"' in r.text
    for bad in ("..", "a/b", "a\\b", ".hidden", ""):
        r = client.post(
            "/projects/mkdir", params={"path": str(user_home)}, data={"name": bad}, headers=H
        )
        assert "Folder names use" in r.text or "already exists" in r.text, bad
    assert client.post("/projects/mkdir", params={"path": str(user_home)}).status_code == 403


def test_folder_browser_limited_to_the_project(client, user_home, second):
    ref = f"@{second.id}/people.yaml"
    r = client.get("/projects/browse", params={"scope": "project", "job": ref})
    assert "files" in r.text and 'data-rel="."' in r.text
    r = client.get(
        "/projects/browse",
        params={"scope": "project", "job": ref, "path": str(Path(second.path) / "files")},
    )
    assert 'data-rel="files"' in r.text
    r = client.get(
        "/projects/browse",
        params={"scope": "project", "job": ref, "path": str(user_home)},
    )
    assert "outside the area you can browse" in r.text
    r = client.get("/projects/relpath", params={"job": ref, "path": str(user_home)})
    assert r.json()["inside"] is False and r.json()["rel"] == str(user_home)
    r = client.get(
        "/projects/relpath", params={"job": ref, "path": str(Path(second.path) / "files" / "in")}
    )
    assert r.json() == {
        "rel": "files/in",
        "inside": True,
        "path": str(Path(second.path) / "files" / "in"),
    }


# Files & folders


def test_script_panel_lists_paths_and_saves_the_path_map(client, second):
    write(Path(second.path), "export.yaml", SCRIPT_JOB)
    ref = f"@{second.id}/export.yaml"
    r = client.get(f"/jobs/edit?job={ref}&node=step:0&panel=1", headers=HX)
    assert "Files &amp; folders" in r.text and "3 not mapped" in r.text
    assert "C:\\Contoso\\Exports\\out.csv" in r.text and "\\\\fileserver\\share\\in.csv" in r.text
    assert 'data-src="C:\\Contoso\\Exports\\"' in r.text and 'data-dst="files"' in r.text
    assert 'name="f.script.path_map"' not in r.text
    data = {
        "csrf": TOKEN,
        "f.name": "out",
        "f.script.language": "csharp",
        "f.script.inputs": "people",
        "f.script.output": "none",
        "f.script.code": load_job(Path(second.path) / "export.yaml").steps[0].script.code,
        "pm.present": "1",
        "pm.src": ["C:\\Contoso\\Exports", "\\\\fileserver\\share\\"],
        "pm.dst": ["files", "files/in"],
    }
    r = client.post(f"/jobs/node?job={ref}&node=step:0", data=data, headers=HX)
    assert "Saved." in r.text, r.text[:1500]
    spec = load_job(Path(second.path) / "export.yaml").steps[0].script
    assert spec.path_map == {
        "C:\\Contoso\\Exports\\": "files",
        "\\\\fileserver\\share\\": "files/in",
    }
    assert "1 not mapped" in r.text and "files/out.csv" in r.text and "files/in/in.csv" in r.text
    assert history.FileHistory(Path(second.path) / "export.yaml").versions()
    # A folder outside the project needs the explicit option.
    outside = Path(second.path).parent / "shared"
    data |= {"pm.src": ["E:\\Other\\"], "pm.dst": [str(outside)]}
    r = client.post(f"/jobs/node?job={ref}&node=step:0", data=data, headers=HX)
    assert "outside the project" in r.text and "Saved." not in r.text
    r = client.post(
        f"/jobs/node?job={ref}&node=step:0", data={**data, "pm.outside": "1"}, headers=HX
    )
    assert "Saved." in r.text
    assert load_job(Path(second.path) / "export.yaml").steps[0].script.path_map == {
        "E:\\Other\\": str(outside)
    }
    data |= {"pm.src": ["E:\\Other\\"], "pm.dst": ["../shared"]}
    r = client.post(f"/jobs/node?job={ref}&node=step:0", data=data, headers=HX)
    assert "outside the project" in r.text


def test_script_panel_keeps_the_path_map_without_the_section(client, jobs_dir):
    write(jobs_dir, "files/people.csv", PEOPLE)
    write(
        jobs_dir,
        "s.yaml",
        SCRIPT_JOB.replace(
            "      code: |",
            "      path_map:\n        'C:\\Contoso\\Exports\\': files\n      code: |",
        ),
    )
    data = {
        "csrf": TOKEN,
        "f.name": "out",
        "f.script.language": "csharp",
        "f.script.inputs": "people",
        "f.script.output": "none",
        "f.script.code": load_job(jobs_dir / "s.yaml").steps[0].script.code,
    }
    r = client.post("/jobs/node?job=s.yaml&node=step:0", data=data, headers=HX)
    assert "Saved." in r.text
    assert load_job(jobs_dir / "s.yaml").steps[0].script.path_map == {
        "C:\\Contoso\\Exports\\": "files"
    }


def test_flat_file_source_shows_its_folder(client, second):
    ref = f"@{second.id}/people.yaml"
    r = client.get(f"/jobs/edit?job={ref}&node=source:people&panel=1", headers=HX)
    assert "Files &amp; folders" in r.text and "<code>files</code>" in r.text
    assert "Change folder" in r.text and "data-keep-name" in r.text
    assert "file not found" not in r.text
    (Path(second.path) / "files" / "people.csv").unlink()
    r = client.get(f"/jobs/edit?job={ref}&node=source:people&panel=1", headers=HX)
    assert "file not found" in r.text


# SSIS import destination and re-import


def _pkg(tmp_path: Path) -> Path:
    p = tmp_path / "legacy" / "Mini.dtsx"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(build_package(), encoding="utf-8")
    return p


def test_import_into_a_chosen_folder_and_reimport(client, user_home, tmp_path, jobs_dir):
    src = _pkg(user_home)
    dest = user_home / "Projects" / "Mini"
    (jobs_dir / "legacy").mkdir()
    (jobs_dir / "legacy" / "Mini.dtsx").write_text(src.read_text(encoding="utf-8"), "utf-8")
    r = client.post(
        "/jobs/import-ssis",
        data={"path": "legacy/Mini.dtsx", "dest": str(dest), "files_folder": "files"},
        headers=H,
    )
    assert r.status_code == 200, r.text
    e = projects.Registry().by_path(dest)
    assert e is not None and f"/jobs?project={e.id}" in r.text
    assert f"into <code>{dest}</code>" in r.text
    assert f"/jobs/edit?job=%40{e.id}/load-prices.yaml" in r.text
    s = projects.load_settings(dest)
    assert s.files_folder == "files" and s.source == str(jobs_dir / "legacy" / "Mini.dtsx")
    assert (dest / "files").is_dir()
    assert load_job(dest / "load-prices.yaml").sources["prices_csv"].path == "files/prices.csv"
    # The user's files survive a re-import; changed jobs keep their old content as a version.
    write(dest, "files/prices.csv", "Issue\n1\n")
    write(dest, "mine.yaml", "job: mine\nsteps: []\n")
    job = dest / "load-prices.yaml"
    job.write_text(job.read_text(encoding="utf-8") + "# my note\n", encoding="utf-8")
    page = client.get(f"/jobs?project={e.id}").text
    assert ">SSIS</span>" in page
    menu = client.get(f"/jobs/folders/menu?folder=@{e.id}").text
    assert f"/projects/confirm-reimport?project={e.id}" in menu and "Re-import" in menu
    assert "Import " in client.get(f"/projects/confirm-reimport?project={e.id}").text
    r = client.post(f"/projects/reimport?project={e.id}", headers=H)
    assert r.status_code == 200, r.text
    assert "load-prices.yaml" in r.text.split("<h3>Changed</h3>")[1]
    assert "left alone" in r.text
    assert (dest / "files" / "prices.csv").read_text(encoding="utf-8") == "Issue\n1\n"
    assert (dest / "mine.yaml").exists()
    assert "# my note" not in job.read_text(encoding="utf-8")
    fh = history.FileHistory(job)
    assert any("# my note" in fh.text(v) for v in fh.versions())


def test_import_destination_outside_home_is_refused(client, user_home, tmp_path, jobs_dir):
    (jobs_dir / "legacy").mkdir()
    (jobs_dir / "legacy" / "Mini.dtsx").write_text(build_package(), encoding="utf-8")
    outside = tmp_path / "srv" / "Mini"
    r = client.post(
        "/jobs/import-ssis",
        data={"path": "legacy/Mini.dtsx", "dest": str(outside)},
        headers=H,
    )
    assert "Choose folder" in r.text and not outside.exists()
    r = client.post(
        "/jobs/import-ssis",
        data={"path": "legacy/Mini.dtsx", "dest": "relative/path"},
        headers=H,
    )
    assert "full path" in r.text
    projects.grant(tmp_path / "srv")
    r = client.post(
        "/jobs/import-ssis",
        data={"path": "legacy/Mini.dtsx", "dest": str(outside), "files_folder": "."},
        headers=H,
    )
    assert "Imported <strong>Mini</strong>" in r.text
    assert load_job(outside / "load-prices.yaml").sources["prices_csv"].path == "./prices.csv"


def test_default_import_registers_the_project(client, jobs_dir):
    (jobs_dir / "legacy").mkdir()
    (jobs_dir / "legacy" / "Mini.dtsx").write_text(build_package(), encoding="utf-8")
    r = client.post("/jobs/import-ssis", data={"path": "legacy/Mini.dtsx"}, headers=H)
    assert "into <code>imported/mini</code>" in r.text
    e = projects.Registry().by_path(jobs_dir / "imported" / "mini")
    assert e is not None
    data = json.loads(projects.registry_path().read_text(encoding="utf-8"))
    assert data["projects"][0]["path"] == str((jobs_dir / "imported" / "mini").resolve())
