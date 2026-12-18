# ruff: noqa: E501 - job YAML fixtures read best on one line
"""Check environments of a project folder: one environment per folder, overrides, flows,
local paths, and drift between the UAT and PROD copies (`d365 project check`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.config import Profile, save_profiles
from d365tool.jobs.envcheck import check_folder, strip_profile

JOB = """\
job: contoso-accounts
profile: {env}
sources:
  input: {{type: csv, path: data/accounts.csv}}
steps:
- name: clean
  script: {{file: scripts/clean.py, inputs: [input]}}
destinations:
- {{name: load, entity: account, from: clean, action: create, columns: {{name: name}}}}
- {{type: csv, from: clean, path: out/accounts.csv}}
"""

FLOW = """\
flow: nightly
tasks:
  - {name: accounts, type: job, job: accounts.yaml}
  - {name: report, type: job, job: accounts.yaml, after: [accounts]}
"""


@pytest.fixture(autouse=True)
def profiles(home):
    save_profiles(
        {
            "uat": Profile(url="https://contoso-uat.crm.dynamics.com"),
            "prod": Profile(url="https://contoso.crm.dynamics.com"),
        }
    )


def write(folder: Path, name: str, text: str) -> Path:
    p = folder / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def make_copy(root: Path, env: str) -> Path:
    folder = root / env.upper()
    write(folder, "accounts.yaml", JOB.format(env=env))
    write(folder, "nightly.flow.yaml", FLOW)
    write(folder, "data/accounts.csv", "name\nContoso\n")
    write(folder, "scripts/clean.py", "def process(row, ctx):\n    return row\n")
    return folder


@pytest.fixture
def pair(tmp_path) -> tuple[Path, Path]:
    return make_copy(tmp_path, "uat"), make_copy(tmp_path, "prod")


def levels(rep) -> list[tuple[str, str, str]]:
    return [(f.level, f.file, f.where) for f in rep.findings]


def test_a_clean_pair_has_no_findings(pair):
    uat, prod = pair
    rep = check_folder(prod, compare=uat)
    assert rep.findings == [], [str(f) for f in rep.findings]
    assert rep.expected == "prod" and rep.expected_from == "most jobs"
    assert rep.profiles == {"prod": ["accounts.yaml"]} and rep.jobs == 1 and rep.flows == 1
    assert rep.status() == "ok"


def test_a_pinned_source_is_flagged_and_a_redundant_pin_is_a_hint(pair):
    _, prod = pair
    write(
        prod,
        "copy.yaml",
        "job: copy\nprofile: prod\nsources:\n"
        "  subs: {type: dataverse, profile: uat, sql: SELECT name FROM account}\n"
        "  own: {type: dataverse, profile: prod, sql: SELECT name FROM account}\n"
        "destinations:\n- {type: csv, from: subs, path: out/subs.csv}\n",
    )
    rep = check_folder(prod)
    got = {(f.level, f.where): f for f in rep.findings if f.file == "copy.yaml"}
    assert got[("error", "source subs")].node == "source:subs"
    assert "reads from environment uat" in got[("error", "source subs")].message
    assert got[("info", "source own")].message.endswith("the line can be removed")
    write(
        prod,
        "copy.yaml",
        (prod / "copy.yaml")
        .read_text()
        .replace("profile: prod\n", "profile: prod\ncross_environment: true\n", 1),
    )
    assert ("warning", "copy.yaml", "source subs") in levels(check_folder(prod))


def test_a_job_on_the_wrong_profile_is_an_error(pair):
    _, prod = pair
    write(
        prod, "contacts.yaml", JOB.format(env="uat").replace("contoso-accounts", "contoso-contacts")
    )
    write(prod, "more.yaml", JOB.format(env="prod").replace("contoso-accounts", "more"))
    rep = check_folder(prod)
    assert ("error", "contacts.yaml", "job") in levels(rep)
    msg = next(f.message for f in rep.findings if f.file == "contacts.yaml")
    assert msg.startswith(
        "runs on uat (contoso-uat.crm.dynamics.com); this folder's environment is prod"
    )
    # the project settings say which environment is right, even against most jobs
    write(prod, "d365-project.yaml", "environment: uat\n")
    rep = check_folder(prod)
    assert rep.expected == "uat" and "d365-project.yaml" in rep.expected_from
    assert {f.file for f in rep.errors} == {"accounts.yaml", "more.yaml"}
    assert check_folder(prod, expect="prod").expected_from == "--expect"


def test_missing_inputs_and_scripts_are_errors_outputs_are_fine(pair):
    _, prod = pair
    (prod / "data" / "accounts.csv").unlink()
    (prod / "scripts" / "clean.py").unlink()
    rep = check_folder(prod)
    msgs = {(f.where, f.message) for f in rep.errors}
    assert ("source input", "input file data/accounts.csv not found") in msgs
    assert ("step clean", "script file scripts/clean.py not found") in msgs
    assert not any("out/accounts.csv" in f.message for f in rep.findings)


def test_paths_leaving_the_folder_are_warnings(pair, tmp_path):
    _, prod = pair
    write(tmp_path, "shared/accounts.csv", "name\nContoso\n")
    text = (
        (prod / "accounts.yaml").read_text().replace("data/accounts.csv", "../shared/accounts.csv")
    )
    text = text.replace("out/accounts.csv", "/tmp/contoso/accounts.csv")
    write(prod, "accounts.yaml", text)
    rep = check_folder(prod)
    warn = [f.message for f in rep.warnings]
    assert any(m.startswith("../shared/accounts.csv leaves the folder") for m in warn)
    assert any(m.startswith("/tmp/contoso/accounts.csv is an absolute path") for m in warn)
    assert not rep.errors


def test_flows_need_their_job_files_after_names_and_no_task_profile(pair):
    _, prod = pair
    write(
        prod,
        "nightly.flow.yaml",
        "flow: nightly\ntasks:\n"
        "  - {name: accounts, type: job, job: accounts.yaml, profile: uat}\n"
        "  - {name: gone, type: job, job: missing.yaml}\n"
        "  - {name: report, type: job, job: accounts.yaml, after: [nothing]}\n",
    )
    rep = check_folder(prod)
    got = {f.where: f for f in rep.findings if f.file == "nightly.flow.yaml"}
    assert (
        got["accounts"].level == "error"
        and "runs job contoso-accounts on uat" in got["accounts"].message
    )
    assert got["gone"].message == "job file missing.yaml not found"
    assert got["report"].message == "after: no task 'nothing' in the same list"
    assert all(f.kind == "flow" and f.node == f.where for f in got.values())


def test_compare_reports_drift_beyond_the_profile_line(pair):
    uat, prod = pair
    assert strip_profile(JOB.format(env="uat")) == strip_profile(JOB.format(env="prod"))
    write(
        prod,
        "accounts.yaml",
        (prod / "accounts.yaml").read_text().replace("action: create", "action: upsert"),
    )
    write(uat, "extra.yaml", JOB.format(env="uat").replace("contoso-accounts", "extra"))
    rep = check_folder(prod, compare=uat)
    drift = {f.file: f.message for f in rep.findings if f.where == "compare"}
    assert drift["accounts.yaml"].startswith(
        "differs from UAT/accounts.yaml beyond the job's profile line"
    )
    assert (
        "PROD: - {name: load, entity: account, from: clean, action: upsert"
        in drift["accounts.yaml"]
    )
    assert (
        "UAT: - {name: load, entity: account, from: clean, action: create" in drift["accounts.yaml"]
    )
    assert drift["extra.yaml"] == "only in UAT"
    assert not rep.errors


def test_cli_project_check_exit_codes(pair):
    uat, prod = pair
    runner = CliRunner()
    ok = runner.invoke(app, ["project", "check", str(prod), "--compare", str(uat)])
    assert ok.exit_code == 0, ok.output
    assert "environment prod (most jobs)" in ok.output and "0 error(s)" in ok.output
    bad = runner.invoke(app, ["project", "check", str(prod), "--expect", "uat"])
    assert bad.exit_code == 1, bad.output
    assert "runs on prod" in bad.output
    out = runner.invoke(app, ["project", "check", str(prod), "--expect", "uat", "--json"])
    assert out.exit_code == 1
    data = json.loads(out.output)
    assert data["status"] == "error" and data["expected"] == "uat"
    drift = runner.invoke(app, ["project", "check", str(uat), "--compare", str(prod)])
    assert drift.exit_code == 0
    (prod / "accounts.yaml").write_text(JOB.format(env="prod").replace("create", "update"))
    drift = runner.invoke(app, ["project", "check", str(uat), "--compare", str(prod)])
    assert drift.exit_code == 0 and "differs from PROD/accounts.yaml" in drift.output


def test_an_input_another_job_makes_is_a_hint_until_it_runs(pair):
    _uat, prod = pair
    write(
        prod,
        "report.yaml",
        JOB.format(env="prod")
        .replace("contoso-accounts", "report")
        .replace("data/accounts.csv", "out/accounts.csv"),
    )
    rep = check_folder(prod)
    found = [f for f in rep.findings if f.file == "report.yaml" and f.where == "source input"]
    assert [f.level for f in found] == ["info"]
    assert "accounts.yaml makes it, so run that first" in found[0].message
    assert not rep.errors


def test_compare_lets_each_copy_name_its_flow(pair):
    uat, prod = pair
    write(prod, "nightly.flow.yaml", FLOW.replace("flow: nightly", "flow: nightly-prod"))
    rep = check_folder(prod, compare=uat)
    assert not [f for f in rep.findings if f.where == "compare"]
    write(prod, "nightly.flow.yaml", FLOW.replace("after: [accounts]", "after: []"))
    rep = check_folder(prod, compare=uat)
    assert [f.file for f in rep.findings if f.where == "compare"] == ["nightly.flow.yaml"]
