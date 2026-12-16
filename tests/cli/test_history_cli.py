from __future__ import annotations

import json
import zipfile

import pytest
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.jobs.history import FileHistory
from d365tool.jobs.io import write_text_atomic

runner = CliRunner()
V1 = "job: contoso-people\nsources: {}\n"
V2 = "job: contoso-people\ndescription: second\nsources: {}\n"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "200")


@pytest.fixture
def job(tmp_path):
    p = tmp_path / "people.yaml"
    p.write_text(V1, encoding="utf-8")
    write_text_atomic(p, V2)
    return p


def test_history_diff_restore_tag(job):
    res = runner.invoke(app, ["job", "history", str(job)])
    assert res.exit_code == 0, res.output
    assert "v2 (current)" in res.output and "v1" in res.output and "Before tracking" in res.output

    res = runner.invoke(app, ["job", "diff", str(job)])
    assert res.exit_code == 0 and "+description: second" in res.output

    res = runner.invoke(app, ["job", "tag", str(job), "v1", "baseline", "--note", "first cut"])
    assert res.exit_code == 0 and "baseline" in res.output
    assert FileHistory(job).get("baseline").note == "first cut"

    res = runner.invoke(app, ["job", "restore", str(job), "baseline"])
    assert res.exit_code == 0, res.output
    assert job.read_text() == V1 and "v3" in res.output
    assert FileHistory(job).versions()[-1].source == "restore"

    res = runner.invoke(app, ["flow", "diff", str(job), "v1", "v2"])
    assert res.exit_code == 0 and "+description: second" in res.output
    res = runner.invoke(app, ["job", "restore", str(job), "v9"])
    assert res.exit_code == 1 and "no version" in res.output


def test_history_of_a_file_without_versions_and_keep(tmp_path):
    p = tmp_path / "fresh.yaml"
    p.write_text(V1, encoding="utf-8")
    res = runner.invoke(app, ["job", "history", str(p)])
    assert res.exit_code == 0 and "no saved versions" in res.output
    res = runner.invoke(app, ["job", "history-keep", "25"])
    assert res.exit_code == 0 and "25" in res.output
    assert "25" in runner.invoke(app, ["flow", "history-keep"]).output
    assert runner.invoke(app, ["job", "history", str(tmp_path / "missing.yaml")]).exit_code == 1


def test_bundle_export_show_import(tmp_path):
    src = tmp_path / "src"
    (src / "environments").mkdir(parents=True)
    (src / "people.yaml").write_text(V1, encoding="utf-8")
    (src / "environments" / "dev.yaml").write_text("profile: dev\n", encoding="utf-8")
    out = tmp_path / "b.zip"
    res = runner.invoke(
        app, ["bundle", "export", "--version", "2.0.1", "--folder", str(src), "--out", str(out)]
    )
    assert res.exit_code == 0, res.output
    assert "2 files" in res.output
    manifest = json.loads(zipfile.ZipFile(out).read("d365-bundle.json"))
    assert manifest["version"] == "2.0.1" and len(manifest["files"]) == 2
    assert "2.0.1" in runner.invoke(app, ["bundle", "show", str(out)]).output

    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "people.yaml").write_text(V2, encoding="utf-8")
    res = runner.invoke(app, ["bundle", "import", str(out), "--folder", str(dst), "--dry-run"])
    assert res.exit_code == 0 and "Would import" in res.output
    assert (dst / "people.yaml").read_text() == V2
    res = runner.invoke(app, ["bundle", "import", str(out), "--folder", str(dst)])
    assert res.exit_code == 0 and "1 replaced" in res.output and "1 new" in res.output
    assert (dst / "people.yaml").read_text() == V1
    assert FileHistory(dst / "people.yaml").versions()[0].source == "original"

    bad = runner.invoke(app, ["bundle", "export", "--version", "x", "--folder", str(src)])
    assert bad.exit_code == 1 and "MAJOR.MINOR.PATCH" in bad.output


def test_init_force_keeps_the_overwritten_environment(tmp_path):
    root = tmp_path / "project"
    assert runner.invoke(app, ["init", str(root)]).exit_code == 0
    env = root / "environments" / "dev.yaml"
    env.write_text("profile: mine\n", encoding="utf-8")
    assert runner.invoke(app, ["init", str(root), "--force"]).exit_code == 0
    vs = FileHistory(env).versions()
    assert [v.source for v in vs] == ["original", "cli"]
    assert FileHistory(env).text(vs[0]) == "profile: mine\n"
