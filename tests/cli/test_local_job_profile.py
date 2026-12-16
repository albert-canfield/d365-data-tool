from __future__ import annotations

from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.config import Profile, save_profiles


def test_a_local_only_job_runs_without_choosing_an_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    save_profiles(
        {
            "contoso-prod": Profile(url="https://contoso.crm.dynamics.com"),
            "contoso-uat": Profile(url="https://contoso-uat.crm.dynamics.com"),
        }
    )
    (tmp_path / "in.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    job = tmp_path / "local.yaml"
    job.write_text(
        "job: local\nsources:\n  raw: {type: csv, path: in.csv}\n"
        "destinations:\n- {type: csv, from: raw, path: out.csv}\n",
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["run", str(job), "--yes", "--logs", str(tmp_path / "logs")])
    assert res.exit_code == 0, res.output
    assert (tmp_path / "out.csv").read_text(encoding="utf-8-sig").startswith("a,b")


def test_a_dataverse_job_still_needs_an_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    save_profiles(
        {
            "contoso-prod": Profile(url="https://contoso.crm.dynamics.com"),
            "contoso-uat": Profile(url="https://contoso-uat.crm.dynamics.com"),
        }
    )
    job = tmp_path / "dv.yaml"
    job.write_text(
        "job: dv\nsources:\n  c: {type: dataverse, sql: SELECT fullname FROM contact}\n"
        "destinations:\n- {type: csv, from: c, path: out.csv}\n",
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["run", str(job), "--dry-run"])
    assert res.exit_code != 0
    assert "Several profiles" in res.output
