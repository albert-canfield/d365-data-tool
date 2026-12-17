"""`d365 flow run FLOW --apply-dry-run ID`: each job task writes its reviewed plan."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import respx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "jobs"))
from applyfixtures import A1, A2, A3, JOB_YAML, Accounts, metadata  # noqa: E402

from d365tool.client import DataverseClient  # noqa: E402
from d365tool.config import AuthMode, Profile, save_profiles  # noqa: E402
from d365tool.jobs import reviewed  # noqa: E402
from d365tool.jobs import runner as jr  # noqa: E402
from d365tool.jobs.flow_runner import (  # noqa: E402
    FlowError,
    FlowOptions,
    FlowRun,
    default_launcher,
    execute_flow,
    load_flow,
)
from d365tool.store import open_store  # noqa: E402

FLOW = """
flow: nightly-credit
profile: dev
tasks:
  - {name: raise, type: job, job: credit.yaml}
"""


class Tokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    save_profiles(
        {"dev": Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI, allow_writes=True)}
    )
    (tmp_path / "credit.yaml").write_text(JOB_YAML, encoding="utf-8")
    (tmp_path / "nightly.yaml").write_text(FLOW, encoding="utf-8")
    meta = metadata()
    real = jr.run_job

    async def with_meta(job, *, control=None, resume_from=None, **kw):
        return await real(job, control=control, resume_from=resume_from, metadata=meta, **kw)

    monkeypatch.setattr(jr, "run_job", with_meta)
    fake = Accounts()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        fake.install(router)
        yield tmp_path, fake


async def flow_run(tmp_path, **opts):
    async def nosleep(s: float) -> None:
        pass

    launcher = default_launcher(
        client_factory=lambda prof: DataverseClient(
            prof, token_provider=Tokens(), sleep=nosleep, http2=False
        )
    )
    path = tmp_path / "nightly.yaml"
    return await execute_flow(
        load_flow(path),
        FlowRun(
            path=path,
            options=FlowOptions(base_dir=tmp_path, log_root=tmp_path / "logs", **opts),
            profile_name="dev",
            launcher=launcher,
        ),
    )


async def test_a_flow_applies_each_job_tasks_reviewed_plan_once(setup):
    tmp_path, fake = setup
    dry = await flow_run(tmp_path, dry_run=True)
    assert dry.status == "succeeded" and dry.dry_run, dry.errors
    with open_store("dev") as store:
        assert store.get_run(dry.run_id)["status"] == "planned"
    reads = fake.source_reads
    assert not fake.patches()

    rep = await flow_run(tmp_path, apply_dry_run=dry.run_id)
    assert rep.status == "succeeded", rep.errors
    assert rep.applied_from == dry.run_id
    assert fake.source_reads == reads, "no job task reads its sources again"
    assert {rid: r["creditlimit"] for rid, r in fake.rows.items()} == {
        A1: 1100.0,
        A2: 2100.0,
        A3: 3100.0,
    }
    assert all(p.headers["If-Match"].startswith('W/"') for p in fake.patches())
    job_dry = dry.tasks["raise"].job_runs[-1]
    assert f"applied dry run {job_dry}" in rep.tasks["raise"].message
    with open_store("dev") as store:
        assert reviewed.applied_runs(store, dry.run_id) == [rep.run_id]
        assert reviewed.applied_runs(store, job_dry) == rep.tasks["raise"].job_runs

    with pytest.raises(FlowError, match="already applied"):
        await flow_run(tmp_path, apply_dry_run=dry.run_id)
    assert fake.rows[A1]["creditlimit"] == 1100.0


def test_flow_apply_from_the_command_line(setup, monkeypatch):
    import re

    from typer.testing import CliRunner

    from d365tool.cli import app

    tmp_path, fake = setup
    monkeypatch.setattr(
        "d365tool.query_runner.make_client",
        lambda prof: DataverseClient(prof, token_provider=Tokens(), http2=False),
    )
    runner = CliRunner()
    flow = str(tmp_path / "nightly.yaml")
    logs = str(tmp_path / "logs")
    r = runner.invoke(app, ["flow", "run", flow, "--dry-run", "--logs", logs])
    assert r.exit_code == 0, r.output
    dry = re.search(r"--apply-dry-run (\d+)", r.output)[1]
    r = runner.invoke(app, ["flow", "run", flow, "--apply-dry-run", dry, "--logs", logs],
                      input="n\n")  # fmt: skip
    assert r.exit_code == 1 and f"Write what flow dry run {dry} reviewed" in r.output
    assert not fake.patches()
    r = runner.invoke(app, ["flow", "run", flow, "--apply-dry-run", dry, "--yes", "--logs", logs])
    assert r.exit_code == 0, r.output
    assert fake.rows[A1]["creditlimit"] == 1100.0
    r = runner.invoke(app, ["flow", "run", flow, "--apply-dry-run", dry, "--yes", "--logs", logs])
    assert r.exit_code == 1 and "already applied" in r.output


async def test_a_flow_dry_run_of_a_changed_flow_file_is_refused(setup):
    tmp_path, fake = setup
    dry = await flow_run(tmp_path, dry_run=True)
    assert dry.status == "succeeded", dry.errors
    (tmp_path / "nightly.yaml").write_text(FLOW + "description: changed\n", encoding="utf-8")
    with pytest.raises(FlowError, match="flow file changed"):
        await flow_run(tmp_path, apply_dry_run=dry.run_id)
    with pytest.raises(FlowError, match="hours old"):
        (tmp_path / "nightly.yaml").write_text(FLOW, encoding="utf-8")
        await flow_run(tmp_path, apply_dry_run=dry.run_id, apply_max_age=1e-9)
    assert not fake.patches()
