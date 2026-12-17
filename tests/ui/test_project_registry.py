"""The project list and project-aware job refs."""

from __future__ import annotations

from pathlib import Path

import pytest

from d365tool import projects
from d365tool.ui.workspace import PathError, Workspace


@pytest.fixture
def reg(home):
    return projects.Registry()


def test_add_remove_and_lookups(reg, tmp_path):
    d = tmp_path / "Contoso Sales"
    d.mkdir()
    e = reg.add(d)
    assert e.name == "Contoso Sales" and e.id.startswith("contoso-sales-")
    assert reg.add(d) == e and len(reg.list()) == 1
    assert reg.get(e.id) == e and reg.by_path(d / ".") == e
    (d / "sub").mkdir()
    assert reg.containing(d / "sub" / "x.yaml") == e
    assert reg.containing(tmp_path / "other") is None
    with pytest.raises(projects.ProjectError, match="not a folder"):
        reg.add(tmp_path / "missing")
    with pytest.raises(projects.ProjectError, match="unknown project"):
        reg.require("nope")
    with pytest.raises(projects.ProjectError, match="no project"):
        reg.remove("nope")
    assert reg.remove(str(d)) == e and reg.list() == []
    assert d.is_dir()


def test_registry_file_survives_damage(reg, home):
    reg.path.parent.mkdir(parents=True, exist_ok=True)
    reg.path.write_text("{not json", encoding="utf-8")
    assert reg.list() == []
    reg.path.write_text('{"projects": [{"id": "x"}, {"nope": 1}]}', encoding="utf-8")
    assert reg.list() == []


def test_settings_names_its_folder(tmp_path):
    d = tmp_path / "p"
    d.mkdir()
    projects.save_settings(d, projects.ProjectSettings(name="Contoso", files_folder="in\\data"))
    s = projects.load_settings(d)
    assert (s.name, s.files_folder) == ("Contoso", "in/data")
    assert projects.files_dir(d) == d / "in" / "data"
    assert projects.Registry().add(d).name == "Contoso"
    (d / projects.PROJECT_FILE).write_text("- a list\n", encoding="utf-8")
    with pytest.raises(projects.ProjectError):
        projects.load_settings(d)


@pytest.mark.parametrize(
    "bad", ["..", "../x", "a/../../x", "/abs", "C:\\Contoso", "c:/x", "~/x", "\\\\srv\\share"]
)
def test_files_folder_stays_inside(bad):
    with pytest.raises(ValueError, match="inside the project"):
        projects.check_files_folder(bad)


@pytest.mark.parametrize(
    ("raw", "norm"), [("files", "files"), ("a\\b\\", "a/b"), ("", "."), ("./", ".")]
)
def test_files_folder_normalised(raw, norm):
    assert projects.check_files_folder(raw) == norm


def test_allowed_folders(reg, tmp_path, monkeypatch):
    h = tmp_path / "userhome"
    (h / "Documents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    other = tmp_path / "srv"
    other.mkdir()
    assert projects.allowed_folder(h / "Documents" / "New")
    assert not projects.allowed_folder(other)
    reg.add(other)
    assert projects.allowed_folder(other / "sub")
    reg.remove(str(other))
    projects.grant(other)
    assert projects.allowed_folder(other / "x")


def test_workspace_refs_in_a_second_folder(reg, tmp_path):
    root = tmp_path / "jobs"
    root.mkdir()
    d = tmp_path / "second"
    (d / "sub").mkdir(parents=True)
    (d / "sub" / "a.yaml").write_text("job: a\nsteps: []\n", encoding="utf-8")
    (d / projects.PROJECT_FILE).write_text("name: Second\n", encoding="utf-8")
    e = reg.add(d)
    ws = Workspace(root, reg)
    ref = f"@{e.id}/sub/a.yaml"
    assert ws.resolve(ref) == d.resolve() / "sub" / "a.yaml"
    assert ws.ref(d / "sub" / "a.yaml") == ref
    assert ws.root_for(ref) == d.resolve() and ws.home_for(ref) == d.resolve()
    assert ws.base_dir(ref) == d.resolve() / "sub"
    assert [j.ref for j in ws.jobs(e.id)] == [ref]
    assert [j.ref for j in ws.all_jobs()] == [ref]
    assert ws.jobs() == []
    for bad in (
        "@nope/a.yaml",
        f"@{e.id}/../jobs/x.yaml",
        f"@{e.id}/",
        f"@{e.id}",
        f"@{e.id}/sub\\a.yaml",
        f"@{e.id}//etc/passwd.yaml",
        f"@{e.id}/C:/x.yaml",
        f"@{e.id}/{projects.PROJECT_FILE}",
    ):
        with pytest.raises(PathError):
            ws.resolve(bad)
    with pytest.raises(ValueError):
        ws.ref(tmp_path / "loose.yaml")
    assert ws.job_ref_for("New Job", e.id) == f"@{e.id}/New-Job.yaml"
    assert ws.create("New Job", {"job": "New Job"}, project=e.id) == f"@{e.id}/New-Job.yaml"
    assert ws.duplicate(ref, "copy") == f"@{e.id}/sub/copy.yaml"
    up = ws.save_upload("people.csv", b"id\n1\n", ref=ref)
    assert up == f"@{e.id}/data/people.csv" and (d / "data" / "people.csv").exists()


def test_symlinked_project_paths_are_refused(reg, tmp_path):
    root = tmp_path / "jobs"
    root.mkdir()
    d = tmp_path / "second"
    d.mkdir()
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "x.yaml").write_text("job: x\n", encoding="utf-8")
    (d / "link").symlink_to(tmp_path / "outside")
    e = reg.add(d)
    ws = Workspace(root, reg)
    with pytest.raises(PathError):
        ws.resolve(f"@{e.id}/link/x.yaml")


def test_listing_a_project_inside_the_jobs_folder_keeps_plain_refs(reg, tmp_path):
    root = tmp_path / "jobs"
    (root / "imported" / "mini").mkdir(parents=True)
    (root / "imported" / "mini" / "a.yaml").write_text("job: a\n", encoding="utf-8")
    (root / "imported" / "mini" / projects.PROJECT_FILE).write_text("name: Mini\n", "utf-8")
    e = reg.add(root / "imported" / "mini")
    ws = Workspace(root, reg)
    assert [j.ref for j in ws.jobs(e.id)] == ["imported/mini/a.yaml"]
    assert [j.ref for j in ws.all_jobs()] == ["imported/mini/a.yaml"]
    assert ws.home_for("imported/mini/a.yaml") == (root / "imported" / "mini").resolve()
    assert ws.ref(root / "imported" / "mini" / "a.yaml") == "imported/mini/a.yaml"
    assert Path(ws.resolve(f"@{e.id}/a.yaml")) == (root / "imported" / "mini" / "a.yaml").resolve()
