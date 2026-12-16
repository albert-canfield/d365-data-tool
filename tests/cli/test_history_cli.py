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


def test_bundle_with_data_files_and_docs(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "people.yaml").write_text(V1, encoding="utf-8")
    (src / "README.md").write_text("# Contoso prices\n", encoding="utf-8")
    (src / "prices.csv").write_text("sku,price\nA1,9.99\n", encoding="utf-8")
    (src / "huge.csv").write_text("x" * 3 * 1024, encoding="utf-8")
    out = tmp_path / "b.zip"
    base = ["bundle", "export", "--version", "1.0.0", "--folder", str(src), "--out", str(out)]
    # --file takes any type in the folder.
    res = runner.invoke(app, [*base, "--file", "README.md", "--file", "prices.csv"])
    assert res.exit_code == 0, res.output
    assert "1 data file, 1 doc" in res.output
    res = runner.invoke(app, [*base, "--file", "../elsewhere.csv"])
    assert res.exit_code == 1 and "elsewhere.csv: outside the jobs folder" in res.output
    res = runner.invoke(app, [*base, "--file", "huge.csv", "--max-file-size", "2KB"])
    assert res.exit_code == 1 and "huge.csv: larger than the 2.0 KB" in res.output
    assert "--max-file-size" in res.output

    res = runner.invoke(
        app, [*base, "--data", "*.csv", "--data", "README.md", "--max-file-size", "2k"]
    )
    assert res.exit_code == 0, res.output
    assert "1 job, 1 data file, 1 doc" in res.output
    assert "Skipped huge.csv: larger than the 2.0 KB size limit" in res.output
    roles = {
        f["path"]: f["role"]
        for f in json.loads(zipfile.ZipFile(out).read("d365-bundle.json"))["files"]
    }
    assert roles == {"people.yaml": "job", "prices.csv": "data", "README.md": "doc"}
    assert runner.invoke(app, [*base, "--max-file-size", "lots"]).exit_code == 1

    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "prices.csv").write_text("sku,price\nA1,1.00\n", encoding="utf-8")
    res = runner.invoke(app, ["bundle", "import", str(out), "--folder", str(dst), "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "Data files and docs:" in res.output and "1 new: README.md" in res.output
    assert "1 kept: they differ (pass --overwrite-data" in res.output
    assert not (dst / "README.md").exists()
    res = runner.invoke(app, ["bundle", "import", str(out), "--folder", str(dst)])
    assert res.exit_code == 0 and (dst / "README.md").is_file()
    assert (dst / "prices.csv").read_text(encoding="utf-8").endswith("1.00\n")
    res = runner.invoke(
        app, ["bundle", "import", str(out), "--folder", str(dst), "--overwrite-data"]
    )
    assert res.exit_code == 0 and "1 replaced: prices.csv" in res.output
    assert (dst / "prices.csv").read_text(encoding="utf-8").endswith("9.99\n")


def test_init_force_keeps_the_overwritten_environment(tmp_path):
    root = tmp_path / "project"
    assert runner.invoke(app, ["init", str(root)]).exit_code == 0
    env = root / "environments" / "dev.yaml"
    env.write_text("profile: mine\n", encoding="utf-8")
    assert runner.invoke(app, ["init", str(root), "--force"]).exit_code == 0
    vs = FileHistory(env).versions()
    assert [v.source for v in vs] == ["original", "cli"]
    assert FileHistory(env).text(vs[0]) == "profile: mine\n"
