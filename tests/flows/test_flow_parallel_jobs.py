"""Jobs in a parallel container run with real job runners: each run stages its tables in
its own database (same table names don't collide), and the same job twice at once is
refused rather than writing twice."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile
from d365tool.jobs import load_job
from d365tool.jobs.execution import LocalRunControl
from d365tool.jobs.flow_runner import (
    FlowOptions,
    JobRequest,
    JobResult,
    TaskFailed,
    load_flow,
    run_flow,
)
from d365tool.jobs.runner import JobRefused, RunOptions, run_job
from d365tool.store import Store

JOB = """
job: {name}
sources:
  people: {{type: csv, path: {name}.csv}}
steps:
- name: shaped
  sql: SELECT name, '{name}' AS job FROM people
destinations:
- {{type: csv, from: shaped, path: out/{name}.csv}}
"""

FLOW = """
flow: nightly
tasks:
  - name: p
    type: parallel
    tasks:
      - {name: a1, type: job, job: a.yaml}
      - {name: b1, type: job, job: b.yaml}
      - {name: a2, type: job, job: a.yaml, continue_on_error: true}
"""


class Tokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


def test_parallel_jobs_have_their_own_staging_and_the_same_job_runs_once(tmp_path: Path):
    rows = {"a": 20_000, "b": 3}
    for name, n in rows.items():
        (tmp_path / f"{name}.yaml").write_text(JOB.format(name=name), encoding="utf-8")
        lines = ["name"] + [f"{name}-{i}" for i in range(n)]
        (tmp_path / f"{name}.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    profile = Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI, allow_writes=True)
    store_path = tmp_path / "store.sqlite"
    databases: list[str] = []

    async def launch(req: JobRequest) -> JobResult:
        job = load_job(req.path)
        store = Store(store_path)
        client = DataverseClient(profile, token_provider=Tokens(), http2=False)
        opts = RunOptions(base_dir=req.path.parent, log_root=req.log_root, vars=req.vars)
        try:
            rep = await run_job(
                job, profile_name="dev", profile=profile, store=store, client=client, options=opts
            )
        except JobRefused as e:
            raise TaskFailed(f"job {job.job} refused: {e}") from None
        finally:
            await client.aclose()
            store.close()
        databases.append(rep.database)
        return JobResult(status=rep.status, run_id=rep.run_id, errors=rep.errors)

    rep = asyncio.run(
        run_flow(
            load_flow(FLOW),
            control=LocalRunControl("t"),
            options=FlowOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
            launcher=launch,
        )
    )
    tasks = rep.tasks
    assert tasks["p/a1"].status == "succeeded", tasks["p/a1"].message
    assert tasks["p/b1"].status == "succeeded", tasks["p/b1"].message
    assert tasks["p/a2"].status == "failed"
    assert "job a refused: job 'a' is already running" in tasks["p/a2"].message
    assert len(set(databases)) == 2
    for name, n in rows.items():
        out = (tmp_path / "out" / f"{name}.csv").read_text(encoding="utf-8-sig").splitlines()
        assert len(out) == n + 1 and all(line.endswith(f",{name}") for line in out[1:])
    for db in databases:
        con = sqlite3.connect(db)
        try:
            (n,) = con.execute('SELECT count(*) FROM "people"').fetchone()
            (job,) = con.execute('SELECT DISTINCT job FROM "shaped"').fetchone()
        finally:
            con.close()
        assert n == rows[job]
