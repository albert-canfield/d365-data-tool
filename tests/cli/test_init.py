from __future__ import annotations

import asyncio
import json

from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.examples import example_names
from d365tool.jobs.flow_runner import load_flow
from d365tool.jobs.flow_validate import validate_flow
from d365tool.jobs.io import load_job
from d365tool.jobs.validate import validate_job

runner = CliRunner()


def test_init_creates_the_layout(tmp_path):
    root = tmp_path / "project"
    res = runner.invoke(app, ["init", str(root)])
    assert res.exit_code == 0, res.output
    assert (root / "jobs").is_dir()
    assert "profile: dev" in (root / "environments" / "dev.yaml").read_text()
    for name in example_names():
        assert (root / "examples" / f"{name}.yaml").is_file()
    assert (root / "examples" / "data" / "contacts.csv").is_file()
    for kind in ("job", "flow"):
        assert json.loads((root / "schemas" / f"{kind}.schema.json").read_text())["title"]
    ignore = (root / ".gitignore").read_text()
    assert "logs/" in ignore and "staging/" in ignore and "secrets/" in ignore
    readme = (root / "README.md").read_text()
    for needle in ("yaml-language-server", "--dry-run", "validate", "environments/", "jobs/"):
        assert needle in readme


def test_init_keeps_existing_files_unless_forced(tmp_path):
    runner.invoke(app, ["init", str(tmp_path)])
    (tmp_path / "README.md").write_text("mine")
    res = runner.invoke(app, ["init", str(tmp_path)])
    assert "kept" in res.output and (tmp_path / "README.md").read_text() == "mine"
    runner.invoke(app, ["init", str(tmp_path), "--force"])
    assert (tmp_path / "README.md").read_text() != "mine"


def test_copied_examples_validate(tmp_path):
    runner.invoke(app, ["init", str(tmp_path)])
    folder = tmp_path / "examples"
    for name in example_names():
        path = folder / f"{name}.yaml"
        text = path.read_text()
        assert text.startswith("# yaml-language-server: $schema=../schemas/")
        if "\nflow:" in text:
            flow = load_flow(path)
            errors = [
                f
                for f in validate_flow(
                    flow,
                    base_dir=folder,
                    connections={"contoso-mail": "smtp"},
                    load_job=load_job,
                )
                if f.level == "error"
            ]
        else:
            errors = [
                f
                for f in asyncio.run(validate_job(load_job(path), base_dir=folder))
                if f.level == "error"
            ]
        assert errors == [], (name, errors)
