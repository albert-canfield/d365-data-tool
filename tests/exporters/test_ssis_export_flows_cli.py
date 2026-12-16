"""`d365 ssis export` with flow files among the inputs."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from d365tool.cli import app

runner = CliRunner()

JOB = """
job: contoso-contacts
sources:
  contacts:
    type: dataverse
    fetchxml: <fetch><entity name="contact"><attribute name="fullname" /></entity></fetch>
    columns: [fullname]
"""

FLOW = """
flow: contoso-nightly
tasks:
- name: load
  type: job
  job: contacts.yaml
"""


def _folder(tmp_path: Path) -> Path:
    d = tmp_path / "work"
    (d / "environments").mkdir(parents=True)
    (d / "contacts.yaml").write_text(JOB, encoding="utf-8")
    (d / "nightly.yaml").write_text(FLOW, encoding="utf-8")
    (d / "environments" / "uat.yaml").write_text("profile: uat\n", encoding="utf-8")
    return d


def test_export_routes_flow_files_to_flow_packages(tmp_path):
    d = _folder(tmp_path)
    out = tmp_path / "ssis"
    res = runner.invoke(app, ["ssis", "export", str(d), "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert "1 job(s)" in res.output
    assert "1 flow(s) -> 1 control-flow package(s): contoso-nightly" in res.output
    assert any(p.name.startswith("contoso-nightly") for p in (out / "work").glob("*.dtsx"))


def test_export_single_flow_file_with_its_job(tmp_path):
    d = _folder(tmp_path)
    out = tmp_path / "ssis"
    res = runner.invoke(
        app, ["ssis", "export", str(d / "contacts.yaml"), str(d / "nightly.yaml"), "-o", str(out)]
    )
    assert res.exit_code == 0, res.output
    assert "control-flow package(s): contoso-nightly" in res.output


def test_export_rejects_duplicate_flow_names(tmp_path):
    d = _folder(tmp_path)
    (d / "again.yaml").write_text(FLOW, encoding="utf-8")
    res = runner.invoke(app, ["ssis", "export", str(d), "--out", str(tmp_path / "x")])
    assert res.exit_code != 0
    assert "duplicate flow names: contoso-nightly" in res.output


def test_jobs_only_export_has_no_flow_line(tmp_path):
    d = tmp_path / "jobs"
    d.mkdir()
    (d / "contacts.yaml").write_text(JOB, encoding="utf-8")
    res = runner.invoke(app, ["ssis", "export", str(d), "--out", str(tmp_path / "x")])
    assert res.exit_code == 0, res.output
    assert "flow(s)" not in res.output
