# ruff: noqa: E501 - job YAML fixtures read best on one line
"""The environment guard: findings for sources, destinations and flow tasks that name another
environment than the job's, and real runs refused (job, flow task, run-all) unless the job
says `cross_environment: true`; dry runs still run and show it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.config import Profile, save_profiles
from d365tool.jobs import envguard, load_job
from d365tool.jobs.flow_runner import load_flow
from d365tool.jobs.flow_validate import validate_flow
from d365tool.jobs.review import Review, run_of
from d365tool.jobs.runner import JobRefused, RunOptions, preflight
from d365tool.jobs.validate import check_structure

UAT = Profile(url="https://contoso-uat.crm.dynamics.com", allow_writes=True)
PROD = Profile(url="https://contoso.crm.dynamics.com", allow_writes=True)

FILES_JOB = """\
job: contoso-export
profile: prod
sources:
  input: {type: csv, path: in.csv}
destinations:
- {type: csv, from: input, path: out.csv}
"""

PINNED = """\
job: contoso-accounts
profile: prod
sources:
  subs: {type: dataverse, profile: uat, sql: SELECT name FROM account}
  own: {type: dataverse, profile: prod, sql: SELECT name FROM account}
destinations:
- {name: load, entity: account, from: subs, action: create, profile: uat, columns: {name: name}}
- {name: same, entity: account, from: own, action: create, profile: prod, columns: {name: name}}
"""


@pytest.fixture(autouse=True)
def profiles(home):
    save_profiles({"uat": UAT, "prod": PROD})


def write(folder: Path, name: str, text: str) -> Path:
    p = folder / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_job_findings_for_differing_and_redundant_overrides(tmp_path):
    job = load_job(PINNED)
    found = {(f.level, f.where, f.message) for f in check_structure(job, base_dir=tmp_path)[0]}
    assert (
        "error",
        "source subs",
        "source subs reads from environment uat (contoso-uat.crm.dynamics.com), the job runs on "
        "prod (contoso.crm.dynamics.com); a real run is refused unless the job says "
        "cross_environment: true",
    ) in found
    assert any(
        lv == "error" and w == "load" and m.startswith("destination load writes to environment uat")
        for lv, w, m in found
    )
    assert (
        "info",
        "source own",
        "source own names the job's own environment; the line can be removed",
    ) in found
    assert (
        "info",
        "same",
        "destination same names the job's own environment; the line can be removed",
    ) in found

    allowed = load_job(
        PINNED.replace("profile: prod\n", "profile: prod\ncross_environment: true\n", 1)
    )
    notes = envguard.job_notes(allowed)
    assert [lv for lv, w, _ in notes if w in ("source subs", "load")] == ["warning", "warning"]
    assert all("allowed: cross_environment: true" in m for lv, _, m in notes if lv == "warning")

    loose = load_job(PINNED.replace("profile: prod\n", "", 1))
    assert ("warning", "source subs") in {(lv, w) for lv, w, _ in envguard.job_notes(loose)}
    assert "whichever environment the job runs on" in envguard.job_notes(loose)[0][2]

    plain = load_job(FILES_JOB + "cross_environment: true\n")
    assert [lv for lv, _, _ in envguard.job_notes(plain)] == ["info"]


def test_two_profiles_for_one_url_are_the_same_environment():
    save_profiles({"uat": UAT, "prod": PROD, "prod-admin": PROD})
    job = load_job(PINNED.replace("profile: uat", "profile: prod-admin"))
    assert envguard.run_mismatches(job, "prod") == []
    notes = envguard.job_notes(job)
    assert any("names profile prod-admin, the same environment" in m for _, _, m in notes)


def test_flow_validation_flags_task_and_flow_profiles(tmp_path):
    write(tmp_path, "export.yaml", FILES_JOB)
    write(
        tmp_path,
        "copy.yaml",
        FILES_JOB.replace("job: contoso-export", "job: copy\ncross_environment: true"),
    )
    flow = load_flow(
        write(
            tmp_path,
            "nightly.flow.yaml",
            "flow: nightly\nprofile: uat\ntasks:\n"
            "  - {name: other, type: job, job: export.yaml, profile: uat}\n"
            "  - {name: same, type: job, job: export.yaml, profile: prod}\n"
            "  - {name: default, type: job, job: export.yaml}\n"
            "  - {name: copy, type: job, job: copy.yaml, profile: uat}\n",
        )
    )
    found = {
        f.where: (f.level, f.message)
        for f in validate_flow(flow, base_dir=tmp_path, load_job=load_job)
    }
    assert (
        found["other"][0] == "warning"
        and "a real run is refused" in found["other"][1]
        and "runs job contoso-export on uat" in found["other"][1]
    )
    assert found["same"] == ("info", "names the job's own environment; the line can be removed")
    assert (
        found["default"][0] == "warning"
        and "doesn't apply: job contoso-export runs on its own" in found["default"][1]
    )
    assert found["copy"][0] == "warning" and "allowed: cross_environment: true" in found["copy"][1]


def test_a_real_run_is_refused_and_a_dry_run_is_not(tmp_path):
    job = load_job(PINNED)
    with pytest.raises(JobRefused) as e:
        preflight(job, "prod", PROD, RunOptions())
    msg = str(e.value)
    assert "source subs reads from environment uat (contoso-uat.crm.dynamics.com)" in msg
    assert "destination load writes to environment uat" in msg
    assert "cross_environment: true" in msg and "source own" not in msg
    assert preflight(job, "prod", PROD, RunOptions(dry_run=True)) == []
    # the job run on another environment than its own (a flow task, --profile, the app)
    with pytest.raises(JobRefused, match="the job's environment is prod .*this run is on uat"):
        preflight(load_job(FILES_JOB), "uat", UAT, RunOptions())
    allowed = load_job(
        PINNED.replace("profile: prod\n", "profile: prod\ncross_environment: true\n", 1)
    )
    warnings = preflight(allowed, "prod", PROD, RunOptions())
    assert len(warnings) == 2 and all("(allowed: cross_environment: true)" in w for w in warnings)


def test_the_folder_expectation_holds_whatever_the_job_says(tmp_path):
    folder = tmp_path / "PROD"
    write(folder, "d365-project.yaml", "environment: prod\n")
    write(
        folder,
        "jobs/export.yaml",
        FILES_JOB.replace("profile: prod", "profile: uat\ncross_environment: true"),
    )
    job = load_job(folder / "jobs" / "export.yaml")
    with pytest.raises(
        JobRefused, match=r"this folder \(PROD\) is the prod copy.*the job runs on uat"
    ):
        preflight(job, "uat", UAT, RunOptions(base_dir=folder / "jobs"))
    assert "add `cross_environment: true`" not in str(
        pytest.raises(
            JobRefused, preflight, job, "uat", UAT, RunOptions(base_dir=folder / "jobs")
        ).value
    )
    preflight(load_job(FILES_JOB), "prod", PROD, RunOptions(base_dir=folder / "jobs"))
    found = check_structure(job, base_dir=folder / "jobs")[0]
    assert any(f.level == "error" and f.where == "environment" for f in found)


def run_cli(*args: str):
    return CliRunner().invoke(app, list(args))


def test_cli_real_run_refused_dry_run_runs_with_the_banner(tmp_path):
    write(tmp_path, "in.csv", "name\nContoso\n")
    job = write(tmp_path, "export.yaml", FILES_JOB)
    logs = str(tmp_path / "logs")
    res = run_cli("run", str(job), "--profile", "uat", "--yes", "--logs", logs)
    assert res.exit_code == 1, res.output
    assert "environment mismatch" in res.output and "this run is on uat" in res.output
    assert not (tmp_path / "out.csv").exists()

    res = run_cli("run", str(job), "--profile", "uat", "--dry-run", "--logs", logs)
    assert res.exit_code == 0, res.output
    assert "ENVIRONMENT MISMATCH" in res.output
    report = next((tmp_path / "logs").rglob("report.json"))
    rep = json.loads(report.read_text(encoding="utf-8"))
    assert rep["environment_errors"] and "this run is on uat" in rep["environment_errors"][0]
    assert "Environment mismatch" in (report.parent / "dryrun.md").read_text(encoding="utf-8")

    ok = run_cli("run", str(job), "--yes", "--logs", logs)
    assert ok.exit_code == 0, ok.output
    assert (tmp_path / "out.csv").exists()


def test_cli_cross_environment_opt_in_runs(tmp_path):
    write(tmp_path, "in.csv", "name\nContoso\n")
    job = write(tmp_path, "export.yaml", FILES_JOB + "cross_environment: true\n")
    res = run_cli("run", str(job), "--profile", "uat", "--yes", "--logs", str(tmp_path / "logs"))
    assert res.exit_code == 0, res.output
    assert (tmp_path / "out.csv").exists()


def test_the_review_summary_sheet_starts_with_the_mismatch(tmp_path):
    from openpyxl import load_workbook

    rep = {
        "run_id": 7,
        "job": "contoso-accounts",
        "profile": "prod",
        "dry_run": True,
        "environment_errors": ["source subs reads from environment uat, the job runs on prod"],
    }
    path = tmp_path / "review.xlsx"
    Review(run_of(rep), []).write(path)
    ws = load_workbook(path)["Summary"]
    assert ws["A1"].value == "ENVIRONMENT MISMATCH"
    assert "source subs reads from environment uat" in ws["B1"].value
    assert "a real run is refused" in ws["B1"].value


def test_a_flow_task_on_another_environment_refuses_the_flow(tmp_path):
    write(tmp_path, "in.csv", "name\nContoso\n")
    write(
        tmp_path,
        "first.yaml",
        FILES_JOB.replace("out.csv", "first.csv").replace("contoso-export", "first"),
    )
    write(tmp_path, "export.yaml", FILES_JOB)
    flow = write(
        tmp_path,
        "nightly.flow.yaml",
        "flow: nightly\ntasks:\n"
        "  - {name: first, type: job, job: first.yaml}\n"
        "  - {name: load, type: job, job: export.yaml, profile: uat}\n",
    )
    logs = str(tmp_path / "logs")
    res = run_cli("flow", "run", str(flow), "--yes", "--logs", logs)
    assert res.exit_code == 1, res.output
    assert "task load" in res.output and "environment mismatch" in res.output
    assert not (tmp_path / "first.csv").exists() and not (tmp_path / "out.csv").exists()

    dry = run_cli("flow", "run", str(flow), "--dry-run", "--logs", logs)
    assert dry.exit_code == 0, dry.output

    write(tmp_path, "export.yaml", FILES_JOB + "cross_environment: true\n")
    res = run_cli("flow", "run", str(flow), "--yes", "--logs", logs)
    assert res.exit_code == 0, res.output
    assert (tmp_path / "first.csv").exists() and (tmp_path / "out.csv").exists()


def test_run_all_refuses_before_any_job_runs(tmp_path):
    write(tmp_path, "in.csv", "name\nContoso\n")
    write(tmp_path, "a.yaml", FILES_JOB.replace("out.csv", "a.csv").replace("contoso-export", "a"))
    write(
        tmp_path,
        "b.yaml",
        FILES_JOB.replace("contoso-export", "b").replace(
            "- {type: csv, from: input, path: out.csv}",
            "- {entity: account, from: input, action: create, profile: uat, columns: {name: name}}",
        ),
    )
    res = run_cli("run-all", str(tmp_path), "--yes", "--logs", str(tmp_path / "logs"))
    assert res.exit_code == 1, res.output
    assert (
        "environment mismatch" in res.output
        and "b: destination destinations[0] writes to" in res.output
    )
    assert not (tmp_path / "a.csv").exists()


def test_write_confirmation_lists_read_and_write_environments():
    from d365tool.jobs.writesummary import job_summary

    allowed = load_job(
        PINNED.replace("profile: prod\n", "profile: prod\ncross_environment: true\n", 1)
    )
    s = job_summary(allowed, "prod", PROD)
    text = s.text()
    assert "Reads from uat (contoso-uat.crm.dynamics.com): subs [another environment]" in text
    assert "Reads from prod (contoso.crm.dynamics.com): own" in text
    assert "Writes to uat (contoso-uat.crm.dynamics.com): load [another environment]" in text
    assert not s.problems
    refused = job_summary(load_job(PINNED), "prod", PROD)
    assert "[another environment: refused]" in refused.text()
    assert refused.blocking and refused.problems[0].startswith("Environment mismatch: source subs")
