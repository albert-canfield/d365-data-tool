"""`d365 flow run --local-only`: every job task writes only local files."""

from __future__ import annotations

import asyncio
from pathlib import Path

from flowfixtures import FakeJobs, run

from d365tool.config import Profile, save_profiles
from d365tool.jobs.execution import LocalRunControl
from d365tool.jobs.flow_models import JobTask
from d365tool.jobs.flow_runner import JobRequest, default_launcher
from d365tool.ui.flowdag import build
from d365tool.ui.flowdesigner import local_job_tasks

FLOW = """
flow: nightly
tasks:
  - {name: first, type: job, job: a.yaml}
  - {name: second, type: job, job: b.yaml, dry_run: true}
"""


def test_local_only_reaches_every_job_task(tmp_path: Path):
    for name in ("a", "b"):
        (tmp_path / f"{name}.yaml").write_text(f"job: {name}\n", encoding="utf-8")
    jobs = FakeJobs()
    rep = run(FLOW, tmp_path, jobs=jobs, local_only=True)
    assert rep.ok and rep.local_only, rep.errors
    assert [r.local_only for r in jobs.calls] == [True, True]
    logs = list(Path(rep.log_dir or "").glob("*.log"))
    assert logs and "local only" in logs[0].read_text(encoding="utf-8")
    jobs = FakeJobs()
    run(FLOW, tmp_path, jobs=jobs)
    assert [r.local_only for r in jobs.calls] == [False, False]


class _Client:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None


def test_default_launcher_runs_the_job_local_only(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    save_profiles({"dev": Profile(url="https://org.crm.dynamics.com", allow_writes=False)})
    (tmp_path / "a.yaml").write_text(
        "job: a\nsources:\n  people: {type: csv, path: a.csv}\n"
        "destinations:\n- {type: csv, from: people, path: out/a.csv}\n",
        encoding="utf-8",
    )
    seen = {}

    async def fake_run_job(job, control=None, resume_from=None, **kw):
        seen["options"] = kw["options"]
        from d365tool.jobs.runner import JobReport

        return JobReport(
            job=job.job,
            profile="dev",
            dry_run=False,
            run_id=1,
            status="ok",
            log_dir=str(tmp_path),
            database="",
            started_at=0,
            local_only=kw["options"].local_only,
        )

    monkeypatch.setattr("d365tool.jobs.runner.run_job", fake_run_job)
    launch = default_launcher(client_factory=lambda prof: _Client())
    req = JobRequest(
        path=tmp_path / "a.yaml",
        task=JobTask(name="first", type="job", job="a.yaml"),
        vars={},
        profile="dev",
        dry_run=False,
        control=LocalRunControl("t"),
        log_root=tmp_path / "logs",
        local_only=True,
    )
    res = asyncio.run(launch(req))
    assert res.status == "ok", res.errors
    assert seen["options"].local_only is True and seen["options"].dry_run is False


def test_flow_diagram_badges_local_only_job_tasks(tmp_path: Path):
    from d365tool.jobs.flow_runner import load_flow

    (tmp_path / "a.yaml").write_text("job: a\nlocal_only: true\n", encoding="utf-8")
    (tmp_path / "b.yaml").write_text("job: b\n", encoding="utf-8")
    flow = load_flow(FLOW)
    local = local_job_tasks(flow, tmp_path)
    assert local == {"first"}
    data = {"tasks": [{"name": "first", "type": "job"}, {"name": "second", "type": "job"}]}
    from d365tool.ui.flowdag import render

    svg = str(render(build(data, local=local), "/x"))
    assert svg.count("local files") == 1 and "b-local" in svg
