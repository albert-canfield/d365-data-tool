"""`d365 runs pause|resume|stop|status`, `d365 run --resume`, and pausing a run-all."""

from __future__ import annotations

import asyncio

import pytest
import respx
from conftest import FakeTokens
from relfixtures import FakeServer, job_yaml, metadata
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.client import DataverseClient
from d365tool.jobs.control import StoreRunControl
from d365tool.jobs.execution import LocalRunControl, RunState
from d365tool.jobs.orchestrate import JobOutcome, discover, load_entries, run_orchestration
from d365tool.store import open_store

runner = CliRunner()


@pytest.fixture(autouse=True)
def patch_client(monkeypatch):
    monkeypatch.setattr(
        "d365tool.cli.jobs.make_client",
        lambda p: DataverseClient(p, token_provider=FakeTokens(), http2=False),
    )


def add_profile() -> None:
    r = runner.invoke(
        app, ["profile", "add", "dev", "--url", "https://org.crm.dynamics.com", "--allow-writes"]
    )
    assert r.exit_code == 0, r.output
    with open_store("dev") as s:
        for e in metadata().list_entities():
            s.put_meta_json(e.logical_name, e.entity_set_name, e.model_dump_json())


def test_pause_resume_stop_commands_and_status():
    add_profile()
    with open_store("dev") as store:
        ctl = StoreRunControl.start(store, "job", "contoso-contacts", heartbeat=False)
        run_id = ctl.run_id
        r = runner.invoke(app, ["runs", "pause", str(run_id), "--profile", "dev"])
        assert r.exit_code == 0, r.output
        assert "running -> pausing" in r.output
        r = runner.invoke(app, ["runs", "pause", str(run_id), "--profile", "dev"])
        assert r.exit_code == 1 and "does nothing" in r.output
        r = runner.invoke(app, ["runs", "resume", str(run_id), "--profile", "dev"])
        assert "pausing -> running" in r.output
        r = runner.invoke(app, ["runs", "stop", str(run_id), "--profile", "dev"])
        assert "running -> stopping" in r.output
        r = runner.invoke(app, ["runs", "status", str(run_id), "--profile", "dev"])
        assert r.exit_code == 0, r.output
        assert f"Run {run_id} (job contoso-contacts): stopping" in r.output
        assert "resumed" in r.output and "stopping" in r.output
        ctl.close()


def test_run_resume_from_the_cli(tmp_path, monkeypatch):
    monkeypatch.setattr("d365tool.jobs.control.POLL_S", 0.0)
    add_profile()
    job_file = tmp_path / "contacts.yaml"
    job_file.write_text(job_yaml(), encoding="utf-8")
    server = FakeServer(40, page=10)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        server.install(router)

        def stop_after_two(n: int) -> None:
            if n == 2:
                with open_store("dev") as s:
                    rid = s.list_runs_of_kind("job")[0]["id"]
                    StoreRunControl.attach(s, rid).command("stop")

        server.after_create = stop_after_two
        logs = tmp_path / "logs"
        r = runner.invoke(
            app, ["run", str(job_file), "--profile", "dev", "-y", "--logs", str(logs)]
        )
        assert r.exit_code == 3, r.output
        assert "--resume" in r.output
        with open_store("dev") as s:
            run = s.list_runs_of_kind("job")[0]
        assert run["status"] == "stopped"
        r = runner.invoke(app, ["runs", "--profile", "dev"])
        assert "stopped" in r.output
        server.after_create = None
        r = runner.invoke(
            app, ["run", str(job_file), "--profile", "dev", "-y", "--resume", str(run["id"])]
        )
        assert r.exit_code == 0, r.output
        assert "Reconciled ✓" in r.output
    assert len(server.contacts) == 40 and server.duplicate_replies == 0


async def test_run_all_pauses_and_stops_between_jobs(tmp_path):
    for name in ("a", "b", "c"):
        (tmp_path / f"{name}.yaml").write_text(f"job: {name}\n", encoding="utf-8")
    entries = load_entries(discover([tmp_path]))
    rc = LocalRunControl(1)
    seen: list[str] = []

    async def one(e):
        seen.append(e.name)
        if e.name == "a":
            rc.command("pause")
        return JobOutcome("ok")

    task = asyncio.create_task(run_orchestration(entries, one, control=rc))
    await asyncio.sleep(0.05)
    assert seen == ["a"] and rc.state == RunState.PAUSED
    rc.command("stop")
    results = await asyncio.wait_for(task, 2)
    assert results["a"].status == "ok"
    assert results["b"].status == "skipped" and results["b"].message == "stopped"
    assert results["c"].status == "skipped"
    assert [e.node for e in rc.events if e.kind == "node_finished"] == ["job:a"]
