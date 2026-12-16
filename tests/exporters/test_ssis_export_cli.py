"""`d365 ssis export` / `d365 ssis import`."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from export_jobs import ACCOUNTS, FOLLOWUP
from ssis_fixtures import build_package
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.exporters.ssis import ExportOptions, export_ssis, validate_dtproj
from d365tool.jobs import load_job

runner = CliRunner()
REAL = Path(__file__).resolve().parents[2] / "docs" / "vs_project" / "imported"


@pytest.fixture
def job_dir(tmp_path: Path) -> Path:
    d = tmp_path / "jobs"
    d.mkdir()
    (d / "accounts.yaml").write_text(ACCOUNTS, encoding="utf-8")
    (d / "followup.yaml").write_text(FOLLOWUP, encoding="utf-8")
    return d


def test_export_folder(job_dir, tmp_path):
    out = tmp_path / "ssis"
    res = runner.invoke(app, ["ssis", "export", str(job_dir), "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert "contoso-accounts" in res.output
    assert "Structural checks passed" in res.output
    assert (out / "jobs.slnx").exists()
    assert (out / "export-report.md").exists()
    report = (out / "export-report.md").read_text()
    assert "## Check in Visual Studio" in report
    assert "Script Component placeholder" in report
    assert validate_dtproj(out / "jobs" / "jobs.dtproj") == []


def test_export_single_file_with_profile(job_dir, tmp_path):
    home = Path(os.environ["D365TOOL_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / "profiles.yaml").write_text(
        "profiles:\n  test:\n    url: https://contoso-test.crm.dynamics.com\n"
        "    client_id: 00000000-1111-2222-3333-444444444444\n"
        "    secret_ref: keychain:d365tool/test\n",
        encoding="utf-8",
    )
    out = tmp_path / "ssis"
    res = runner.invoke(
        app,
        [
            "ssis",
            "export",
            str(job_dir / "accounts.yaml"),
            "--out",
            str(out),
            "--project-name",
            "Contoso Load",
            "--profile",
            "test",
            "--single-package",
        ],
    )
    assert res.exit_code == 0, res.output
    proj = out / "Contoso Load"
    assert sorted(p.name for p in proj.glob("*.dtsx")) == ["Contoso Load.dtsx"]
    cm = (proj / "Dataverse.conmgr").read_text()
    assert "https://contoso-test.crm.dynamics.com" in cm
    assert "keychain" not in cm


def test_export_rejects_missing_input(tmp_path):
    res = runner.invoke(
        app, ["ssis", "export", str(tmp_path / "nope.yaml"), "--out", str(tmp_path)]
    )
    assert res.exit_code != 0


def test_ssis_import_alias(tmp_path):
    p = tmp_path / "proj" / "Mini.dtsx"
    p.parent.mkdir(parents=True)
    p.write_text(build_package(), encoding="utf-8")
    out = tmp_path / "back"
    res = runner.invoke(app, ["ssis", "import", str(p), "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert "3 data flow(s)" in res.output
    assert (out / "load-prices.yaml").exists()


def test_cli_round_trip(job_dir, tmp_path):
    out = tmp_path / "ssis"
    assert runner.invoke(app, ["ssis", "export", str(job_dir), "--out", str(out)]).exit_code == 0
    back = tmp_path / "back"
    res = runner.invoke(app, ["import", "ssis", str(out / "jobs.slnx"), "--out", str(back)])
    assert res.exit_code == 0, res.output
    job = load_job(back / "contoso-followup" / "contoso-followup.yaml")
    assert job.after == ["contoso-accounts"]
    assert job.enabled is False


@pytest.mark.skipif(not REAL.exists(), reason="local imported jobs not present")
def test_real_imported_jobs_export_cleanly(tmp_path):
    jobs = [load_job(p) for p in sorted(REAL.glob("*.yaml"))]
    for single in (False, True):
        r = export_ssis(
            jobs, tmp_path / str(single), ExportOptions(project_name="Real", single_package=single)
        )
        assert r.problems == []
