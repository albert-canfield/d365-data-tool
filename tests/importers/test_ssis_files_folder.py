"""Hard-coded package paths go to the project's files folder; re-import keeps user files."""

from __future__ import annotations

from pathlib import Path

import pytest
from ssis_fixtures import build_package

from d365tool import projects
from d365tool.importers.ssis import import_ssis
from d365tool.importers.ssis.refresh import reimport_project
from d365tool.jobs import history, load_job


def _job(result, name: str):
    flow = next(f for f in result.flows if f.executable.name == name)
    return load_job(flow.file)


def test_default_files_folder(package_path: Path, tmp_path: Path):
    out = tmp_path / "out"
    r = import_ssis(package_path, out)
    assert r.files_folder == "files" and (out / "files").is_dir()
    load = _job(r, "Load Prices")
    assert load.sources["prices_csv"].path == "files/prices.csv"
    export = _job(r, "Export Billing")
    assert export.steps[-1].script.path_map == {"C:\\Out\\": "files"}
    assert (export.post[0].from_, export.post[0].to) == ("files/cb.csv.partial", "files/cb.csv")
    s = projects.load_settings(out)
    assert s.files_folder == "files" and s.name == "Mini"
    assert s.source == str(package_path.resolve()) and s.imported_at
    assert projects.settings_file(out) in r.written
    assert all(p.resolve().is_relative_to(out.resolve()) for p in r.written)


def test_files_folder_dot_keeps_paths_next_to_the_jobs(package_path: Path, tmp_path: Path):
    out = tmp_path / "out"
    r = import_ssis(package_path, out, files_folder=".")
    assert _job(r, "Load Prices").sources["prices_csv"].path == "./prices.csv"
    assert _job(r, "Export Billing").steps[-1].script.path_map == {"C:\\Out\\": "."}
    assert not (out / "files").exists()
    assert projects.load_settings(out).files_folder == "."


def test_nested_files_folder_from_the_project_settings(package_path: Path, tmp_path: Path):
    out = tmp_path / "out"
    out.mkdir()
    projects.save_settings(out, projects.ProjectSettings(files_folder="data\\in", profile="dev"))
    r = import_ssis(package_path, out)
    assert _job(r, "Load Prices").sources["prices_csv"].path == "data/in/prices.csv"
    assert (out / "data" / "in").is_dir()
    s = projects.load_settings(out)
    assert (s.files_folder, s.profile) == ("data/in", "dev")


@pytest.mark.parametrize("bad", ["../shared", "C:\\Contoso", "/srv/files", "~/files", "a/../.."])
def test_files_folder_must_stay_inside(package_path: Path, tmp_path: Path, bad: str):
    with pytest.raises(ValueError, match="inside the project"):
        import_ssis(package_path, tmp_path / "out", files_folder=bad)
    assert not (tmp_path / "out").exists()


def test_reimport_keeps_user_files_and_versions(package_path: Path, tmp_path: Path):
    out = tmp_path / "out"
    import_ssis(package_path, out)
    (out / "files" / "prices.csv").write_text("Issue\n1\n", encoding="utf-8")
    (out / "mine.yaml").write_text("job: mine\nsteps: []\n", encoding="utf-8")
    job = out / "load-prices.yaml"
    job.write_text(job.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")
    script = next((out / "scripts").glob("*.cs"))
    script.write_text("// edited\n", encoding="utf-8")
    s = reimport_project(out)
    assert "load-prices.yaml" in s.changed and script.relative_to(out).as_posix() in s.changed
    assert "files/prices.csv" in s.kept and "mine.yaml" in s.kept
    assert "export-billing.yaml" in s.unchanged and not s.added
    assert (out / "files" / "prices.csv").read_text(encoding="utf-8") == "Issue\n1\n"
    assert (out / "mine.yaml").exists()
    for p, marker in ((job, "# edited"), (script, "// edited")):
        fh = history.FileHistory(p)
        versions = fh.versions()
        assert any(marker in fh.text(v) for v in versions)
        assert versions[-1].source == "import" and marker not in fh.text(versions[-1])


def test_reimport_needs_a_source(tmp_path: Path, package_path: Path):
    with pytest.raises(projects.ProjectError, match="not imported"):
        reimport_project(tmp_path)
    out = tmp_path / "out"
    import_ssis(package_path, out)
    moved = package_path.with_name("Moved.dtsx")
    package_path.rename(moved)
    with pytest.raises(projects.ProjectError, match="no longer at"):
        reimport_project(out)


def test_multi_package_files_folder_is_shared(tmp_path: Path):
    d = tmp_path / "proj"
    d.mkdir()
    (d / "A.dtsx").write_text(build_package(), encoding="utf-8")
    (d / "B.dtsx").write_text(build_package(), encoding="utf-8")
    r = import_ssis(d, tmp_path / "out")
    paths = {load_job(f.file).sources["prices_csv"].path for f in r.flows if "load" in f.file.name}
    assert paths == {"../files/prices.csv"}
    assert (tmp_path / "out" / "files").is_dir()
