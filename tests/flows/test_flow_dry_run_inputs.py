"""A flow dry run passes the dry-run copies (`dry_run_copy`) earlier job tasks made to the
job tasks after it: a source of such a file reads the copy, so the whole flow is a dry run
with fresh data and no real file is written."""

from __future__ import annotations

import asyncio
import csv
import json
from datetime import date
from pathlib import Path

import pytest
import respx

from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile, save_profiles
from d365tool.jobs.execution import LocalRunControl
from d365tool.jobs.flow_models import JobTask
from d365tool.jobs.flow_runner import (
    FlowOptions,
    FlowRunner,
    FlowServices,
    JobRequest,
    JobResult,
    default_launcher,
    load_flow,
    run_flow,
)

TODAY = date.today().isoformat()

EXPORT = """
job: contoso-export
sources:
  contacts: {type: csv, path: in/contacts.csv}
destinations:
  - type: csv
    from: contacts
    when: "active = 'yes'"
    path: ../shared/list.csv
    dry_run_copy: true
"""

# In another folder than the export job: the same file by another relative path.
PLAN = """
job: contoso-plan
sources:
  cohort:
    type: csv
    path: ../shared/list.csv
    checks:
      - {type: freshness, column: made, max_age: 2d}
destinations:
  - type: csv
    from: cohort
    path: out/plan.csv
    dry_run_copy: true
"""

FLOW = """
flow: contoso-nightly
profile: dev
tasks:
  - {name: export, type: job, job: export/export.yaml}
  - {name: plan, type: job, job: plan/plan.yaml, after: [export]}
"""


class Tokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


async def _nosleep(s: float) -> None:
    pass


def launcher():
    return default_launcher(
        client_factory=lambda prof: DataverseClient(
            prof, token_provider=Tokens(), sleep=_nosleep, http2=False
        )
    )


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    save_profiles(
        {"dev": Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI, allow_writes=True)}
    )
    for d in ("export/in", "plan", "shared"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "export" / "export.yaml").write_text(EXPORT, encoding="utf-8")
    (tmp_path / "plan" / "plan.yaml").write_text(PLAN, encoding="utf-8")
    (tmp_path / "flow.yaml").write_text(FLOW, encoding="utf-8")
    (tmp_path / "export" / "in" / "contacts.csv").write_text(
        f"name,active,made\nAda,yes,{TODAY}\nBo,no,{TODAY}\nCy,yes,{TODAY}\n", encoding="utf-8"
    )
    # Yesterday's real list, long out of date.
    (tmp_path / "shared" / "list.csv").write_text(
        "name,active,made\nOld,yes,2020-01-01\n", encoding="utf-8"
    )
    with respx.mock(assert_all_called=False, assert_all_mocked=True):
        yield tmp_path


def names(path: Path) -> list[str]:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return [r["name"] for r in csv.DictReader(fh)]


def flow(base: Path, text: str = FLOW, control: LocalRunControl | None = None, **opts):
    return run_flow(
        load_flow(text),
        control=control or LocalRunControl("t"),
        options=FlowOptions(base_dir=base, log_root=base / "logs", **opts),
        services=FlowServices(base),
        launcher=launcher(),
    )


def job_report(rep, task: str) -> dict:
    """The report of the task's last job run in this flow run."""
    run_id = rep.tasks[task].job_runs[-1]
    job = {"export": "contoso-export", "plan": "contoso-plan"}[task]
    p = Path(rep.log_dir).parents[2] / job / str(run_id) / "report.json"
    return json.loads(p.read_text(encoding="utf-8"))


def test_a_flow_dry_run_reads_the_copy_an_earlier_task_made(work):
    rep = asyncio.run(flow(work, dry_run=True))
    assert rep.status == "succeeded", rep.errors
    shared = work / "shared"
    assert names(shared / "list (dry run).csv") == ["Ada", "Cy"]
    assert names(shared / "list.csv") == ["Old"], "no real file is written"
    assert names(work / "plan" / "out" / "plan (dry run).csv") == ["Ada", "Cy"]
    assert not (work / "plan" / "out" / "plan.csv").exists()

    plan = job_report(rep, "plan")
    assert plan["dry_run"]
    note = (
        "source cohort: read the dry-run copy '../shared/list (dry run).csv' made by task "
        "export earlier in this flow dry run"
    )
    [entry] = plan["dry_run_inputs"]
    assert entry["note"] == note
    assert entry["task"] == "export"
    assert Path(entry["copy"]).resolve() == (shared / "list (dry run).csv").resolve()
    assert plan["sources"]["cohort"]["dry_run_input"]["task"] == "export"
    # The freshness check ran on the copy (today's rows), not on the old real file.
    fresh = [c for c in plan["checks"] if c["check"].startswith("freshness")]
    assert fresh and all(c["passed"] for c in fresh), plan["checks"]
    dryrun_md = (Path(plan["log_dir"]) / "dryrun.md").read_text(encoding="utf-8")
    assert "## Dry-run inputs" in dryrun_md and "made by task export" in dryrun_md
    log = (Path(plan["log_dir"]) / "run.log").read_text(encoding="utf-8")
    assert "read the dry-run copy" in log
    assert rep.dry_run_inputs and rep.dry_run_inputs[0].startswith("task plan: source cohort")

    export = job_report(rep, "export")
    [d] = export["destinations"]
    assert Path(d["dry_run_copy"]).name == "list (dry run).csv"
    assert Path(d["real_path"]).name == "list.csv"
    assert not export["dry_run_inputs"]


def test_a_standalone_dry_run_reads_the_real_file(work):
    asyncio.run(flow(work, dry_run=True))
    assert (work / "shared" / "list (dry run).csv").exists()
    req = JobRequest(
        path=work / "plan" / "plan.yaml",
        task=JobTask(name="plan", type="job", job="plan/plan.yaml"),
        vars={},
        profile="dev",
        dry_run=True,
        control=LocalRunControl("s"),
        log_root=work / "logs",
    )
    res: JobResult = asyncio.run(launcher()(req))
    data = json.loads((Path(res.log_dir or "") / "report.json").read_text(encoding="utf-8"))
    assert data["dry_run"] and not data["dry_run_inputs"]
    assert names(work / "plan" / "out" / "plan (dry run).csv") == ["Old"]
    fresh = [c for c in data["checks"] if c["check"].startswith("freshness")]
    assert fresh and not fresh[0]["passed"], "the old real file is refused as stale"


def test_a_real_flow_run_reads_and_writes_the_real_files(work):
    asyncio.run(flow(work, dry_run=True))
    rep = asyncio.run(flow(work))
    assert rep.status == "succeeded", rep.errors
    assert names(work / "shared" / "list.csv") == ["Ada", "Cy"]
    assert names(work / "plan" / "out" / "plan.csv") == ["Ada", "Cy"]
    plan = job_report(rep, "plan")
    assert not plan["dry_run"] and not plan["dry_run_inputs"]
    assert not rep.dry_run_inputs


def test_a_leftover_copy_is_not_read_when_the_task_did_not_run(work):
    asyncio.run(flow(work, dry_run=True))
    # The copy left by the earlier dry run now differs from the real file.
    (work / "shared" / "list (dry run).csv").write_text(
        f"name,active,made\nLeftover,yes,{TODAY}\n", encoding="utf-8"
    )
    disabled = FLOW.replace(
        "{name: export, type: job, job: export/export.yaml}",
        "{name: export, type: job, job: export/export.yaml, enabled: false}",
    ).replace(", after: [export]", "")
    rep = asyncio.run(flow(work, disabled, dry_run=True))
    assert rep.tasks["export"].status == "disabled"
    plan = job_report(rep, "plan")
    assert not plan["dry_run_inputs"]
    assert names(work / "plan" / "out" / "plan (dry run).csv") == ["Old"]


def test_a_task_dry_run_in_a_real_flow_passes_nothing(work):
    text = FLOW.replace("job: export/export.yaml}", "job: export/export.yaml, dry_run: true}")
    rep = asyncio.run(flow(work, text))
    # The real run of plan reads the real (old) list, and its freshness check refuses it.
    assert rep.tasks["export"].status == "succeeded"
    assert rep.tasks["plan"].status == "failed"
    plan = job_report(rep, "plan")
    assert not plan["dry_run"] and not plan["dry_run_inputs"]
    fresh = [c for c in plan["checks"] if c["check"].startswith("freshness")]
    assert fresh and not fresh[0]["passed"]
    assert not (work / "plan" / "out" / "plan.csv").exists()


def test_an_empty_export_passes_an_empty_copy(work):
    (work / "export" / "in" / "contacts.csv").write_text(
        f"name,active,made\nBo,no,{TODAY}\n", encoding="utf-8"
    )
    rep = asyncio.run(flow(work, dry_run=True))
    plan = job_report(rep, "plan")
    assert plan["dry_run_inputs"], "the empty copy is read, not yesterday's list"
    assert plan["sources"]["cohort"]["rows"] == 0
    assert names(work / "shared" / "list (dry run).csv") == []


def _copy(ctl: LocalRunControl) -> LocalRunControl:
    new = LocalRunControl(ctl.run_id)
    new._checkpoints = dict(ctl._checkpoints)
    return new


def test_a_resumed_flow_dry_run_still_reads_the_copy(work):
    async def go():
        ctl = LocalRunControl("r1", breakpoints=["task:plan"])
        runner_task = asyncio.create_task(flow(work, control=ctl, dry_run=True))
        for _ in range(500):
            if ctl.state.value == "paused":
                break
            await asyncio.sleep(0.01)
        ctl.command("stop")
        first = await runner_task
        assert first.status == "stopped"
        assert first.tasks["export"].status == "succeeded"
        assert "plan" not in first.tasks or first.tasks["plan"].status != "succeeded"
        ctl2 = _copy(ctl)
        return await flow(work, control=ctl2, dry_run=True)

    rep = asyncio.run(go())
    assert rep.status == "succeeded" and rep.resumed, rep.errors
    assert rep.tasks["export"].status == "done earlier"
    plan = job_report(rep, "plan")
    [entry] = plan["dry_run_inputs"]
    assert entry["task"] == "export"
    assert names(work / "plan" / "out" / "plan (dry run).csv") == ["Ada", "Cy"]


def test_the_runner_reads_the_copy_only_in_a_flow_dry_run(work):
    """Unit: `FlowRunner` hands the mapping only to job tasks of a flow dry run."""
    seen: list[JobRequest] = []

    async def fake(req: JobRequest) -> JobResult:
        seen.append(req)
        return JobResult(status="planned" if req.dry_run else "ok")

    for dry in (True, False):
        seen.clear()
        runner = FlowRunner(
            load_flow(FLOW),
            control=LocalRunControl("u"),
            options=FlowOptions(base_dir=work, log_root=work / "logs", dry_run=dry),
            launcher=fake,
            services=FlowServices(work),
        )
        asyncio.run(runner.run())
        assert [r.dry_run_inputs is not None for r in seen] == [dry, dry]
