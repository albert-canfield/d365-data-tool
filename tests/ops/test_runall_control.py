"""`d365 run-all` under run control: flows as entries, --env, pause/stop and resume."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.jobs.control import StoreRunControl, read_events
from d365tool.jobs.execution import RunEvent, RunStopped
from d365tool.jobs.orchestrate import EntryControl, JobOutcome, load_entries, order
from d365tool.store import open_store

runner = CliRunner()


def add_profile() -> None:
    r = runner.invoke(
        app,
        ["profile", "add", "dev", "--url", "https://contoso.crm.dynamics.com", "--allow-writes"],
    )
    assert r.exit_code == 0, r.output


def write_job(d: Path, name: str, after: tuple[str, ...] = ()) -> Path:
    a = f"after: [{', '.join(after)}]\n" if after else ""
    p = d / f"{name}.yaml"
    p.write_text(f"job: {name}\n{a}", encoding="utf-8")
    return p


FLOW = """\
flow: contoso-prepare
params:
  region: {type: str, required: true}
vars:
  picked: {type: str, default: ''}
tasks:
- name: pick
  type: set
  var: picked
  value: '{region}'
"""


def write_flow(d: Path) -> Path:
    p = d / "prepare.yaml"
    p.write_text(FLOW, encoding="utf-8")
    (d / "environments").mkdir(exist_ok=True)
    (d / "environments" / "uat.yaml").write_text("params:\n  region: EMEA\n", encoding="utf-8")
    return p


def test_flow_entries_are_ordered_by_name(tmp_path):
    write_flow(tmp_path)
    write_job(tmp_path, "load-contacts", after=("contoso-prepare",))
    es = load_entries([tmp_path / "load-contacts.yaml", tmp_path / "prepare.yaml"])
    assert [(e.name, e.kind) for e in order(es)] == [
        ("contoso-prepare", "flow"),
        ("load-contacts", "job"),
    ]
    assert es[1].node == "flow:contoso-prepare" and es[1].enabled


def fakes(monkeypatch, calls, flow_kw, fail=()):
    def job_factory(**kw):
        async def one(e):
            calls.append(("job", e.name))
            return JobOutcome("failed" if e.name in fail else "ok", run_id=11, profile="dev")

        return one

    def flow_factory(**kw):
        flow_kw.update(kw)

        async def one(e):
            calls.append(("flow", e.name))
            return JobOutcome("ok", run_id=12, profile="dev")

        return one

    monkeypatch.setattr("d365tool.cli.runall.make_job_runner", job_factory)
    monkeypatch.setattr("d365tool.cli.runall.make_flow_runner", flow_factory)


def test_run_all_runs_flows_and_passes_env(tmp_path, monkeypatch):
    add_profile()
    write_flow(tmp_path)
    write_job(tmp_path, "load-contacts", after=("contoso-prepare",))
    calls: list[tuple[str, str]] = []
    flow_kw: dict = {}
    fakes(monkeypatch, calls, flow_kw)
    r = runner.invoke(app, ["run-all", str(tmp_path), "-p", "dev", "--yes", "--env", "uat"])
    assert r.exit_code == 0, r.output
    assert calls == [("flow", "contoso-prepare"), ("job", "load-contacts")]
    assert flow_kw["env"] == "uat"
    assert isinstance(flow_kw["control"], StoreRunControl)
    with open_store("dev") as s:
        row = s.list_runs_of_kind("orchestration")[0]
        assert row["status"] == "ok" and row["target"] == "1 job, 1 flow"
        assert json.loads(row["detail"])["env"] == "uat"
        ctl = s.control_get(row["id"])
        assert ctl["state"] == "succeeded" and ctl["kind"] == "orchestration"
        kinds = [(e.kind, e.node) for _, e in read_events(s, row["id"])]
    assert ("node_started", "flow:contoso-prepare") in kinds
    assert ("node_finished", "job:load-contacts") in kinds


def test_resume_keeps_env(tmp_path, monkeypatch):
    add_profile()
    write_flow(tmp_path)
    write_job(tmp_path, "load-contacts", after=("contoso-prepare",))
    calls: list[tuple[str, str]] = []
    flow_kw: dict = {}
    fakes(monkeypatch, calls, flow_kw, fail={"load-contacts"})
    r = runner.invoke(app, ["run-all", str(tmp_path), "-p", "dev", "--yes", "--env", "uat"])
    assert r.exit_code == 1
    with open_store("dev") as s:
        oid = s.list_runs_of_kind("orchestration")[0]["id"]
    calls.clear()
    flow_kw.clear()
    fakes(monkeypatch, calls, flow_kw)
    r = runner.invoke(app, ["run-all", "--resume", str(oid), "-p", "dev", "--yes"])
    assert r.exit_code == 0, r.output
    assert calls == [("job", "load-contacts")]
    assert flow_kw["env"] == "uat"


def test_flow_runs_for_real_with_environment(tmp_path, monkeypatch):
    add_profile()
    write_flow(tmp_path)
    logs = tmp_path / "logs"
    r = runner.invoke(
        app,
        ["run-all", str(tmp_path / "prepare.yaml"), "-p", "dev", "--yes", "--env", "uat"]
        + ["--logs", str(logs)],
    )
    assert r.exit_code == 0, r.output
    with open_store("dev") as s:
        flows = s.list_runs_of_kind("flow")
        assert len(flows) == 1 and flows[0]["status"] == "ok"
        oid = s.list_runs_of_kind("orchestration")[0]["id"]
        cp = StoreRunControl.attach(s, oid).get_checkpoint("flow:contoso-prepare")
    assert cp == {"run_id": flows[0]["id"], "dry_run": False}
    rep = json.loads(next(logs.rglob("report.json")).read_text(encoding="utf-8"))
    assert rep["vars"]["picked"] == "EMEA" and rep["env"] == "uat"


def test_missing_environment_fails_the_flow(tmp_path, monkeypatch):
    add_profile()
    write_flow(tmp_path)
    r = runner.invoke(
        app, ["run-all", str(tmp_path / "prepare.yaml"), "-p", "dev", "--yes", "--env", "prod"]
    )
    assert r.exit_code == 1
    with open_store("dev") as s:
        row = s.list_runs_of_kind("orchestration")[0]
    res = json.loads(row["detail"])["results"]["contoso-prepare"]
    assert res["status"] == "failed" and "no environments/prod.yaml" in res["message"]


class FakeReport(SimpleNamespace):
    def totals(self):
        return {}


def patch_engine(monkeypatch, behaviour):
    """Replace the job engine: `behaviour(job, options, control, resume_from, store)`
    -> (status, run id)."""
    monkeypatch.setattr("d365tool.jobs.control.POLL_S", 0)

    @asynccontextmanager
    async def client(prof):
        yield object()

    async def fake_run_job(job, *, store, options, control, resume_from, **kw):
        status, run_id = await behaviour(job, options, control, resume_from, store)
        return FakeReport(status=status, ok=status in ("ok", "planned"), run_id=run_id, errors=[])

    monkeypatch.setattr("d365tool.cli.runall.make_client", client)
    monkeypatch.setattr("d365tool.cli.runall.preflight", lambda *a, **k: [])
    monkeypatch.setattr("d365tool.cli.runall.run_job", fake_run_job)


def new_job_run(store, name, control, tmp_path, dry):
    rid = store.start_run("job", name)
    log_dir = tmp_path / "logs" / name / str(rid)
    log_dir.mkdir(parents=True)
    (log_dir / "job.sqlite").write_bytes(b"")
    store.set_run_detail(rid, json.dumps({"log_dir": str(log_dir), "dry_run": dry}))
    control.emit(RunEvent(run_id=rid, kind="run_started"))
    return rid


def test_jobs_get_child_controls_and_resume_their_run(tmp_path, monkeypatch):
    add_profile()
    write_job(tmp_path, "load-accounts")
    seen: list[tuple] = []
    state = {"fail": True}

    async def behaviour(job, options, control, resume_from, store):
        assert isinstance(control, EntryControl)
        seen.append((options.dry_run, control.node, control.persist, resume_from))
        if resume_from is not None:
            return "ok", resume_from
        rid = new_job_run(store, job.job, control, tmp_path, options.dry_run)
        await control.gate("source:accounts")
        control.checkpoint("source:accounts", {"done": True})
        if options.dry_run:
            return "planned", rid
        store.finish_run(rid, "failed", detail=store.get_run(rid)["detail"])
        return ("failed" if state["fail"] else "ok"), rid

    patch_engine(monkeypatch, behaviour)
    r = runner.invoke(app, ["run-all", str(tmp_path / "load-accounts.yaml"), "-p", "dev", "-y"])
    assert r.exit_code == 1, r.output
    assert [s[:3] for s in seen] == [
        (True, "job:load-accounts/plan", False),
        (False, "job:load-accounts", True),
    ]
    with open_store("dev") as s:
        oid = s.list_runs_of_kind("orchestration")[0]["id"]
        ctl = StoreRunControl.attach(s, oid)
        job_run = ctl.get_checkpoint("job:load-accounts")["run_id"]
        assert ctl.get_checkpoint("job:load-accounts/source:accounts") == {"done": True}
        assert ctl.get_checkpoint("job:load-accounts/plan/source:accounts") is None
        nodes = {e.node for _, e in read_events(s, oid)}
    assert "job:load-accounts" in nodes
    seen.clear()
    r = runner.invoke(app, ["run-all", "--resume", str(oid), "-p", "dev", "-y"])
    assert r.exit_code == 0, r.output
    assert seen == [(False, "job:load-accounts", True, job_run)]
    assert f"continuing job run {job_run}" in r.output


def test_stop_reaches_into_the_job_and_skips_the_rest(tmp_path, monkeypatch):
    add_profile()
    write_job(tmp_path, "a")
    write_job(tmp_path, "b", after=("a",))
    ran: list[str] = []

    async def behaviour(job, options, control, resume_from, store):
        ran.append(job.job)
        rid = new_job_run(store, job.job, control, tmp_path, options.dry_run)
        if not options.dry_run:
            StoreRunControl.attach(store, int(control.run_id)).command("stop")
        try:
            await control.gate("source:x")
        except RunStopped:
            return "stopped", rid
        return ("planned" if options.dry_run else "ok"), rid

    patch_engine(monkeypatch, behaviour)
    r = runner.invoke(app, ["run-all", str(tmp_path), "-p", "dev", "-y"])
    assert r.exit_code == 1, r.output
    assert ran == ["a", "a"]
    with open_store("dev") as s:
        row = s.list_runs_of_kind("orchestration")[0]
        assert row["status"] == "stopped"
        assert s.control_get(row["id"])["state"] == "stopped"
        res = json.loads(row["detail"])["results"]
    assert res["a"]["status"] == "stopped" and res["b"]["message"] == "stopped"


def test_resume_refuses_an_active_orchestration(tmp_path, monkeypatch):
    add_profile()
    write_job(tmp_path, "a")
    with open_store("dev") as s:
        ctl = StoreRunControl.start(s, "orchestration", "1 jobs", heartbeat=False)
        s.set_run_detail(int(ctl.run_id), json.dumps({"jobs": [str(tmp_path / "a.yaml")]}))
        r = runner.invoke(app, ["run-all", "--resume", str(ctl.run_id), "-p", "dev", "-y"])
        ctl.finish(ctl.state)
    assert r.exit_code != 0
    assert "still running" in r.output


def test_flow_follows_orchestration_pause_resume_and_stop():
    import asyncio

    from d365tool.cli.runall import follow_control
    from d365tool.jobs.execution import LocalRunControl

    class Child:
        def __init__(self):
            self.cmds: list[str] = []

        def command(self, cmd):
            self.cmds.append(cmd)

    async def go():
        parent = LocalRunControl(1)
        child = Child()
        done = asyncio.Event()
        task = asyncio.create_task(follow_control(parent, {"flow": child}, "flow:x", done))
        await asyncio.sleep(0.05)
        parent.command("pause")
        await asyncio.sleep(0.4)
        assert parent.state == "paused" and child.cmds == ["pause"]
        parent.command("resume")
        await asyncio.sleep(0.4)
        assert child.cmds == ["pause", "resume"]
        parent.command("stop")
        await asyncio.wait_for(task, 2)
        assert child.cmds == ["pause", "resume", "stop"]

    asyncio.run(go())


def _signal_entry(monkeypatch, calls, *, times: int, hang: bool):
    def job_factory(**kw):
        async def one(e):
            calls.append(e.name)
            if e.name == "load-accounts":
                for _ in range(times):
                    os.kill(os.getpid(), signal.SIGTERM)
                    await asyncio.sleep(0.05)
                if hang:
                    await asyncio.sleep(30)
            return JobOutcome("ok", run_id=11, profile="dev")

        return one

    monkeypatch.setattr("d365tool.cli.runall.make_job_runner", job_factory)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_stops_run_all_before_the_next_entry_and_it_resumes(tmp_path, monkeypatch):
    add_profile()
    write_job(tmp_path, "load-accounts")
    write_job(tmp_path, "load-contacts", after=("load-accounts",))
    calls: list[str] = []
    _signal_entry(monkeypatch, calls, times=1, hang=False)
    r = runner.invoke(app, ["run-all", str(tmp_path), "-p", "dev", "--yes"])
    assert r.exit_code == 1, r.output
    assert calls == ["load-accounts"] and "Stop requested (SIGTERM)" in r.output
    with open_store("dev") as s:
        row = s.list_runs_of_kind("orchestration")[0]
        assert row["status"] == "stopped"
        oid = row["id"]
    calls.clear()
    _signal_entry(monkeypatch, calls, times=0, hang=False)
    r = runner.invoke(app, ["run-all", "--resume", str(oid), "-p", "dev", "--yes"])
    assert r.exit_code == 0, r.output
    assert calls == ["load-contacts"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_a_second_sigterm_cancels_run_all_which_ends_interrupted(tmp_path, monkeypatch):
    add_profile()
    write_job(tmp_path, "load-accounts")
    write_job(tmp_path, "load-contacts", after=("load-accounts",))
    calls: list[str] = []
    _signal_entry(monkeypatch, calls, times=2, hang=True)
    r = runner.invoke(app, ["run-all", str(tmp_path), "-p", "dev", "--yes"])
    assert r.exit_code == 1, r.output
    assert calls == ["load-accounts"] and "Interrupted." in r.output
    with open_store("dev") as s:
        row = s.list_runs_of_kind("orchestration")[0]
        assert row["status"] == "interrupted"
        assert s.control_get(row["id"])["state"] == "interrupted"
    assert f"--resume {row['id']}" in r.output
