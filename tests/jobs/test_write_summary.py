# ruff: noqa: E501 - job YAML fixtures read best on one line
"""The write confirmation: what a real run will write, and where."""

from __future__ import annotations

from pathlib import Path

from d365tool.config import Profile, ProfileKind
from d365tool.jobs import load_job
from d365tool.jobs.flow_models import Flow
from d365tool.jobs.io import yaml_load
from d365tool.jobs.runner import DestinationReport, JobReport
from d365tool.jobs.writesummary import (
    counts_text,
    environment,
    flow_summary,
    job_summary,
    plan_summary,
)

UAT = Profile(url="https://contoso-uat.crm.dynamics.com", allow_writes=True)
TEST = Profile(url="https://contoso-test.crm.dynamics.com", allow_writes=True)
READ_ONLY = Profile(url="https://contoso-prod.crm.dynamics.com")
BC = Profile(
    kind=ProfileKind.BC,
    url="https://api.businesscentral.dynamics.com",
    tenant="t",
    environment="sandbox",
    allow_writes=True,
)
PROFILES = {"uat": UAT, "test": TEST, "prod": READ_ONLY, "bc": BC}

JOB = """
job: contoso-load
profile: uat
cross_environment: true
sources:
  input: {type: csv, path: in.csv}
destinations:
- {entity: account, from: input, action: update, match: {primary_key: accountid}, columns: {name: n}}
- {entity: contact, from: input, action: create, profile: test, columns: {lastname: n}}
- {type: csv, from: input, path: out.csv}
- {entity: lead, from: input, action: create, enabled: false, columns: {lastname: n}}
- {type: bc, entity: customers, from: input, action: create, profile: bc}
"""


def resolve(name):
    return (name, PROFILES[name]) if name in PROFILES else None


def report(*dests: DestinationReport) -> JobReport:
    return JobReport(
        job="contoso-load",
        profile="uat",
        dry_run=True,
        run_id=1,
        log_dir=".",
        database="x",
        started_at=0,
        destinations=list(dests),
    )


def test_counts_and_environment_text():
    assert counts_text({"update": 1234, "create": 1, "delete": 0}) == "1,234 updates, 1 create"
    assert environment("uat", UAT) == "environment contoso-uat.crm.dynamics.com, profile uat"
    assert environment("bc", BC) == (
        "environment sandbox (api.businesscentral.dynamics.com), profile bc"
    )
    assert environment("gone", None) == "profile gone (not configured)"


def test_plan_summary_groups_lines_by_environment():
    job = load_job(JOB)
    rep = report(
        DestinationReport(
            index=0, label="a", type="dataverse", target="account", counts={"update": 1234}
        ),  # fmt: skip
        DestinationReport(
            index=1, label="c", type="dataverse", target="contact", counts={"create": 5}
        ),  # fmt: skip
        DestinationReport(index=2, label="f", type="csv", target="out.csv", counts={"write": 9}),
        DestinationReport(index=4, label="b", type="bc", target="customers", counts={"create": 2}),
    )
    rep.destinations.insert(
        1,
        DestinationReport(
            index=0, label="a2", type="dataverse", target="account", counts={"create": 0}
        ),
    )
    s = plan_summary(job, rep, "uat", UAT, resolve)
    assert not s.problems
    assert s.text() == (
        "This run will write to Dataverse and Business Central:\n"
        " • account: 1,234 updates — environment contoso-uat.crm.dynamics.com, profile uat\n"
        " • contact: 5 creates — environment contoso-test.crm.dynamics.com, profile test\n"
        " • customers: 2 creates — environment sandbox (api.businesscentral.dynamics.com), "
        "profile bc\n"
        "Environments:\n"
        " • Writes to uat (contoso-uat.crm.dynamics.com): destinations[0]\n"
        " • Writes to test (contoso-test.crm.dynamics.com): destinations[1] [another environment]\n"
        " • Writes to bc (api.businesscentral.dynamics.com/sandbox): destinations[4]\n"
        "Another environment, allowed: destination destinations[1] writes to environment test "
        "(contoso-test.crm.dynamics.com), the job runs on uat (contoso-uat.crm.dynamics.com)"
    )
    # The confirmation's first sentence.
    assert s.lead() == (
        "This writes to environments uat, test and bc: uat: account (1,234 updates); "
        "test: contact (5 creates); bc: customers (2 creates)."
    )


def test_plan_summary_with_nothing_to_write_and_read_only_profiles():
    job = load_job(JOB)
    assert plan_summary(job, report(), "uat", UAT, resolve).writes == []
    assert "writes nothing" in plan_summary(job, report(), "uat", UAT, resolve).headline()
    assert plan_summary(job, report(), "uat", UAT, resolve).lead() == (
        "This writes nothing to an environment; only local files are written."
    )
    job.destinations[1].profile = "prod"
    rep = report(
        DestinationReport(
            index=1, label="c", type="dataverse", target="contact", counts={"create": 5}
        ),  # fmt: skip
    )
    s = plan_summary(job, rep, "uat", UAT, resolve)
    assert s.read_only == ["prod"]
    assert s.problems == [
        "Profile 'prod' is read-only; switch writes on first: d365 profile set prod --allow-writes"
    ]
    assert s.lead().startswith("Nothing can be written yet: Profile 'prod' is read-only")
    job.destinations[1].profile = "missing"
    assert plan_summary(job, rep, "uat", UAT, resolve).problems == [
        "Profile 'missing' is not configured."
    ]


def test_job_summary_lists_each_destination_and_its_action():
    s = job_summary(load_job(JOB), "uat", UAT, resolve)
    assert [x.text() for x in s.lines] == [
        "account: update — environment contoso-uat.crm.dynamics.com, profile uat",
        "contact: create — environment contoso-test.crm.dynamics.com, profile test",
        "customers: create — environment sandbox (api.businesscentral.dynamics.com), profile bc",
    ]


FLOW = """
flow: nightly
profile: uat
tasks:
  - {name: load, type: job, job: load.yaml}
  - {name: export, type: job, job: local.yaml}
  - {name: plan, type: job, job: load.yaml, dry_run: true}
  - {name: off, type: job, job: load.yaml, enabled: false}
  - name: group
    type: sequence
    tasks:
      - {name: prod, type: job, job: one.yaml, profile: prod}
"""


def write_flow(tmp_path: Path) -> Flow:
    (tmp_path / "load.yaml").write_text(JOB, encoding="utf-8")
    (tmp_path / "local.yaml").write_text(JOB + "local_only: true\n", encoding="utf-8")
    (tmp_path / "one.yaml").write_text(
        "job: one\nsources:\n  input: {type: csv, path: in.csv}\n"
        "destinations:\n- {entity: account, from: input, action: delete, "
        "match: {primary_key: accountid}, columns: {accountid: id}}\n",
        encoding="utf-8",
    )
    return Flow.model_validate(yaml_load(FLOW))


def test_flow_summary_lists_each_job_task(tmp_path):
    flow = write_flow(tmp_path)
    s = flow_summary(flow, tmp_path, flow.profile, resolve=resolve)
    assert [x.text() for x in s.lines] == [
        "account: update (task load) — environment contoso-uat.crm.dynamics.com, profile uat",
        "contact: create (task load) — environment contoso-test.crm.dynamics.com, profile test",
        "customers: create (task load) — environment sandbox (api.businesscentral.dynamics.com),"
        " profile bc",
        "account: delete (task group/prod) — environment contoso-prod.crm.dynamics.com, "
        "profile prod",
        "task export: local files only",
        "task plan: dry run only, nothing written",
    ]
    assert s.read_only == ["prod"] and len(s.problems) == 1
    assert "d365 profile set prod --allow-writes" in s.problems[0]
    # --profile wins over the task's and the job's.
    s = flow_summary(flow, tmp_path, flow.profile, override="uat", resolve=resolve)
    assert not s.problems
    s = flow_summary(flow, tmp_path, flow.profile, local_only=True, resolve=resolve)
    assert not s.writes


def _job(text: str, tmp_path: Path):
    p = tmp_path / "job.yaml"
    p.write_text(text, encoding="utf-8")
    return load_job(p)


def test_nothing_to_confirm_when_writes_only_reach_read_only_environments(tmp_path):
    files = "job: contoso-list\nprofile: prod\nsources:\n  input: {type: csv, path: in.csv}\ndestinations:\n- {type: csv, from: input, path: out.csv}\n"
    s = job_summary(_job(files, tmp_path), "prod", READ_ONLY, resolve)
    assert s.nothing_to_confirm and not s.read_only and not s.writes
    dv = files.replace(
        "- {type: csv",
        "- {entity: contact, from: input, action: create, columns: {lastname: n}}\n- {type: csv",
    )
    s = job_summary(_job(dv, tmp_path), "prod", READ_ONLY, resolve)
    assert s.read_only == ["prod"] and not s.writable and s.nothing_to_confirm
    s = job_summary(
        _job(dv.replace("profile: prod", "profile: uat"), tmp_path), "uat", UAT, resolve
    )
    assert s.writable == ["uat"] and not s.nothing_to_confirm
    http = files.replace(
        "- {type: csv, from: input, path: out.csv}",
        "- {type: http, from: input, url: 'https://contoso.example/hook', method: POST}",
    )
    s = job_summary(_job(http, tmp_path), "prod", READ_ONLY, resolve)
    assert s.external and not s.nothing_to_confirm
