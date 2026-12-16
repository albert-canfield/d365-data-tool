from __future__ import annotations

import asyncio

import pytest
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.jobs.orchestrate import (
    JobOutcome,
    OrchestrationError,
    discover,
    load_entries,
    order,
    overall,
    run_orchestration,
)
from d365tool.store import open_store

runner = CliRunner()


def write(dirp, name, after=(), enabled=True):
    a = f"after: [{', '.join(after)}]\n" if after else ""
    (dirp / f"{name}.yaml").write_text(
        f"job: {name}\n{a}enabled: {str(enabled).lower()}\n", encoding="utf-8"
    )


def entries(tmp_path, spec):
    for n, after in spec.items():
        write(tmp_path, n, after)
    return load_entries(discover([tmp_path]))


def test_topological_order(tmp_path):
    es = entries(tmp_path, {"a": ["c"], "b": [], "c": ["b"]})
    assert [e.name for e in order(es)] == ["b", "c", "a"]


def test_cycle_and_unknown(tmp_path):
    with pytest.raises(OrchestrationError, match="cycle"):
        order(entries(tmp_path, {"a": ["b"], "b": ["a"]}))
    (tmp_path / "b.yaml").unlink()
    (tmp_path / "a.yaml").unlink()
    with pytest.raises(OrchestrationError, match="not among"):
        order(entries(tmp_path, {"x": ["nope"]}))


def run(es, fail=(), **kw):
    seen = []

    async def one(e):
        seen.append(e.name)
        return JobOutcome("failed" if e.name in fail else "ok", run_id=len(seen))

    return asyncio.run(run_orchestration(es, one, **kw)), seen


def test_failure_skips_dependants_and_halts(tmp_path):
    es = entries(tmp_path, {"a": [], "b": ["a"], "c": []})
    res, seen = run(es, fail={"a"})
    assert seen == ["a"]
    assert res["b"].status == "skipped" and res["c"].status == "skipped"
    assert overall(res) == ("failed", 1)


def test_continue_on_error_runs_independents(tmp_path):
    es = entries(tmp_path, {"a": [], "b": ["a"], "c": []})
    res, seen = run(es, fail={"a"}, continue_on_error=True)
    assert seen == ["a", "c"]
    assert res["b"].status == "skipped" and res["c"].status == "ok"


def test_disabled_does_not_block(tmp_path):
    write(tmp_path, "a", enabled=False)
    write(tmp_path, "b", after=["a"])
    res, seen = run(load_entries(discover([tmp_path])))
    assert seen == ["b"] and res["a"].status == "disabled"
    assert overall(res) == ("ok", 0)


def test_overall_with_row_errors():
    assert overall({"a": JobOutcome("completed_with_errors")}) == ("completed_with_errors", 2)


def add_profile():
    r = runner.invoke(
        app,
        ["profile", "add", "dev", "--url", "https://contoso.crm.dynamics.com", "--allow-writes"],
    )
    assert r.exit_code == 0, r.output


def fake_runner_factory(failing, calls):
    def factory(**kw):
        async def one(e):
            calls.append(e.name)
            return JobOutcome(
                "failed" if e.name in failing else "ok",
                run_id=7,
                profile="dev",
                message="boom" if e.name in failing else "",
            )

        return one

    return factory


def test_run_all_cli_and_resume(tmp_path, monkeypatch):
    add_profile()
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    write(jobs, "load-accounts")
    write(jobs, "load-contacts", after=["load-accounts"])
    write(jobs, "rollup", after=["load-contacts"])
    calls: list[str] = []
    failing = {"load-contacts"}
    monkeypatch.setattr("d365tool.cli.runall.make_job_runner", fake_runner_factory(failing, calls))
    r = runner.invoke(app, ["run-all", str(jobs), "--profile", "dev", "--yes"])
    assert r.exit_code == 1, r.output
    assert calls == ["load-accounts", "load-contacts"]
    assert "Resume with: d365 run-all --resume" in r.output
    with open_store("dev") as s:
        row = s.list_runs_of_kind("orchestration")[0]
    assert row["status"] == "failed"
    failing.clear()
    calls.clear()
    r = runner.invoke(app, ["run-all", "--resume", str(row["id"]), "--profile", "dev", "--yes"])
    assert r.exit_code == 0, r.output
    assert calls == ["load-contacts", "rollup"]
    with open_store("dev") as s:
        assert s.get_run(row["id"])["status"] == "ok"
        assert len(s.list_runs_of_kind("orchestration")) == 1


def test_run_all_lock_and_log(tmp_path, monkeypatch):
    add_profile()
    write(tmp_path, "solo")
    monkeypatch.setattr("d365tool.cli.runall.make_job_runner", fake_runner_factory(set(), []))
    lock = tmp_path / "x.lock"
    log = tmp_path / "out" / "run.log"
    from d365tool.schedule.lock import RunLock

    with RunLock(lock):
        r = runner.invoke(
            app, ["run-all", str(tmp_path / "solo.yaml"), "-p", "dev", "--yes", "--lock", str(lock)]
        )
        assert r.exit_code == 3
    r = runner.invoke(
        app,
        [
            "run-all",
            str(tmp_path / "solo.yaml"),
            "-p",
            "dev",
            "--yes",
            "--lock",
            str(lock),
            "--log-file",
            str(log),
        ],
    )
    assert r.exit_code == 0 and "solo" in log.read_text(encoding="utf-8") and not lock.exists()


def test_run_all_notifies_on_failure(tmp_path, monkeypatch):
    add_profile()
    write(tmp_path, "solo")
    (tmp_path / "n.yaml").write_text(
        "notify:\n  on: [failure]\n  webhook: https://hooks.contoso.test/x\n"
    )
    monkeypatch.setattr("d365tool.cli.runall.make_job_runner", fake_runner_factory({"solo"}, []))
    sent = []
    monkeypatch.setattr("d365tool.notify.core._post_webhook", lambda u, t: sent.append((u, t)))
    r = runner.invoke(
        app,
        [
            "run-all",
            str(tmp_path / "solo.yaml"),
            "-p",
            "dev",
            "--yes",
            "--notify",
            str(tmp_path / "n.yaml"),
        ],
    )
    assert r.exit_code == 1
    assert sent and "FAILED" in sent[0][1], r.output
