"""`d365 project` and `d365 ssis import --files-folder`."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "importers"))

from ssis_fixtures import build_package  # noqa: E402

from d365tool import projects  # noqa: E402
from d365tool.cli import app  # noqa: E402
from d365tool.jobs import load_job  # noqa: E402

runner = CliRunner()


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "200")


def test_add_list_show_remove(tmp_path):
    d = tmp_path / "Contoso Sales"
    d.mkdir()
    (d / "a.yaml").write_text("job: a\nsteps: []\n", encoding="utf-8")
    (d / "n.flow.yaml").write_text("flow: n\ntasks: []\n", encoding="utf-8")
    res = runner.invoke(app, ["project", "list"])
    assert res.exit_code == 0 and "No projects yet" in res.output
    res = runner.invoke(app, ["project", "add", str(d), "--name", "Sales"])
    assert res.exit_code == 0, res.output
    e = projects.Registry().by_path(d)
    assert e.name == "Sales"
    res = runner.invoke(app, ["project", "list", "--json"])
    item = json.loads(res.output)[0]
    assert (item["id"], item["jobs"], item["flows"], item["files_folder"]) == (e.id, 1, 1, "files")
    res = runner.invoke(app, ["project", "show", e.id])
    assert res.exit_code == 0 and "Files folder:" in res.output and str(d) in res.output
    assert runner.invoke(app, ["project", "show", str(d)]).exit_code == 0
    res = runner.invoke(app, ["project", "show", "nope"])
    assert res.exit_code == 1 and "no project" in res.output
    res = runner.invoke(app, ["project", "add", str(tmp_path / "missing")])
    assert res.exit_code == 1 and "not a folder" in res.output
    res = runner.invoke(app, ["project", "remove", e.id])
    assert res.exit_code == 0 and projects.Registry().list() == [] and (d / "a.yaml").exists()


def test_ssis_import_files_folder_registers_and_reimports(tmp_path):
    src = tmp_path / "src" / "Mini.dtsx"
    src.parent.mkdir()
    src.write_text(build_package(), encoding="utf-8")
    out = tmp_path / "out"
    res = runner.invoke(app, ["ssis", "import", str(src), "-o", str(out), "--files-folder", "in"])
    assert res.exit_code == 0, res.output
    assert "Files folder:" in res.output
    assert load_job(out / "load-prices.yaml").sources["prices_csv"].path == "in/prices.csv"
    e = projects.Registry().by_path(out)
    assert e is not None
    (out / "in" / "prices.csv").write_text("Issue\n", encoding="utf-8")
    res = runner.invoke(app, ["project", "reimport", e.id])
    assert res.exit_code == 0, res.output
    assert "0 added" in res.output and (out / "in" / "prices.csv").read_text("utf-8") == "Issue\n"
    res = runner.invoke(
        app, ["import", "ssis", str(src), "-o", str(tmp_path / "b"), "--files-folder", "../x"]
    )
    assert res.exit_code == 1 and "inside the project" in res.output
