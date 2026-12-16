from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import load_workbook
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.importers.ssis import import_ssis
from d365tool.jobs import load_job

runner = CliRunner()

REAL = Path(__file__).resolve().parents[2] / "docs" / "vs_project" / "Price Increase.slnx"


def test_cli_writes_jobs_report_and_workbook(package_path, tmp_path):
    out = tmp_path / "out"
    res = runner.invoke(app, ["import", "ssis", str(package_path), "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert "Load Prices" in res.output
    assert "3 data flow(s)" in res.output
    names = sorted(p.name for p in out.glob("*.yaml"))
    assert names == [
        "d365-project.yaml",
        "export-billing.yaml",
        "load-prices.yaml",
        "mini.flow.yaml",
        "residential.yaml",
    ]
    assert (out / "files").is_dir()
    for p in out.glob("*.yaml"):
        if not p.name.endswith((".flow.yaml", "d365-project.yaml")):
            load_job(p)
    assert (out / "report.md").exists()
    assert load_workbook(out / "inventory.xlsx").sheetnames[-1] == "Gaps"
    assert (out / "scripts" / "export-billing__generate-csv.cs").exists()


def test_cli_report_only(package_path, tmp_path):
    out = tmp_path / "rep"
    res = runner.invoke(
        app, ["import", "ssis", str(package_path), "--out", str(out), "--report-only"]
    )
    assert res.exit_code == 0, res.output
    assert not list(out.glob("*.yaml"))
    assert (out / "report.md").exists()


def test_cli_bad_path(tmp_path):
    res = runner.invoke(app, ["import", "ssis", str(tmp_path / "x.dtsx"), "--out", str(tmp_path)])
    assert res.exit_code == 1
    assert "not found" in res.output


@pytest.mark.skipif(not REAL.exists(), reason="real SSIS project not present")
def test_real_project_imports_cleanly(tmp_path):
    result = import_ssis(REAL, tmp_path / "real")
    assert len(result.flows) == 13
    assert sum(1 for f in result.flows if f.job.enabled) == 1
    for f in result.flows:
        assert f.problems == []
        assert load_job(f.file) == f.job
    assert result.report.exists() and result.workbook.exists()
