"""A job run on a profile with Run as records both identities."""

from __future__ import annotations

import json
from pathlib import Path

from d365tool.config import Profile, RunAs
from d365tool.jobs import load_job
from d365tool.jobs.report import render_markdown
from d365tool.jobs.runner import RunOptions, run_job

APP = "bbbbbbbb-0000-0000-0000-000000000002"
JOB = """
job: contoso-copy
sources:
  people: {type: csv, path: ./people.csv}
destinations:
- {type: csv, from: people, path: ./out/people.csv}
"""


async def test_run_log_report_and_history_record_who_the_run_acted_as(store, client, tmp_path):
    (tmp_path / "people.csv").write_text("name\nContoso\n", encoding="utf-8")
    profile = Profile(
        url="https://org.crm.dynamics.com",
        account="ana@contoso.example.com",
        impersonate=RunAs(id=APP, name="Integration - Data Tools"),
    )
    rep = await run_job(
        load_job(JOB),
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
    )
    assert rep.status == "ok", rep.errors
    assert rep.acting_as == {"id": APP, "name": "Integration - Data Tools"}
    log = (Path(rep.log_dir) / "run.log").read_text(encoding="utf-8")
    assert (
        f"signed in as ana@contoso.example.com; acting as Integration - Data Tools ({APP})" in log
    )
    detail = json.loads(store.get_run(rep.run_id)["detail"])
    assert detail["acting_as"] == {"id": APP, "name": "Integration - Data Tools"}
    assert f"Acting as Integration - Data Tools ({APP})" in render_markdown(rep)


async def test_no_run_as_leaves_no_trace(store, client, tmp_path):
    (tmp_path / "people.csv").write_text("name\nContoso\n", encoding="utf-8")
    rep = await run_job(
        load_job(JOB),
        profile_name="dev",
        profile=Profile(url="https://org.crm.dynamics.com"),
        store=store,
        client=client,
        options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
    )
    assert rep.acting_as is None
    assert "acting as" not in (Path(rep.log_dir) / "run.log").read_text(encoding="utf-8")
    assert "acting_as" not in store.get_run(rep.run_id)["detail"]
