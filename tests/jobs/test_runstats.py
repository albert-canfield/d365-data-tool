"""Running stats: aggregation of run events, the progress throttle, and the progress a big
file job emits."""

from __future__ import annotations

from pathlib import Path

import pytest

from d365tool.jobs import load_job, runstats
from d365tool.jobs import runner as runner_mod
from d365tool.jobs.control import read_events
from d365tool.jobs.execution import RunEvent
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.jobs.runstats import ProgressThrottle, RunStats, node_parts, present

T0 = 1_000_000.0


def ev(kind: str, t: float, node: str | None = None, **kw) -> RunEvent:
    return RunEvent(run_id=1, kind=kind, ts=T0 + t, node=node, **kw)


def started(stats: RunStats, nodes: list[str], **data) -> None:
    stats.feed(ev("run_started", 0, data={"nodes": nodes, **data}))


def test_throttle_lets_through_first_phase_changes_forced_and_spaced():
    now = [0.0]
    th = ProgressThrottle(every=0.25, clock=lambda: now[0])
    assert th.due("source:a", "read")
    now[0] = 0.1
    assert not th.due("source:a", "read")
    assert th.due("dest:b", "plan"), "nodes are throttled separately"
    assert th.due("source:a", "read", force=True)
    now[0] = 0.2
    assert not th.due("dest:b", "plan")
    assert th.due("dest:b", "write"), "a new phase always shows"
    now[0] = 0.36
    assert th.due("source:a", "read")
    passed = 0
    for i in range(1000):  # 10 s of a batch every 10 ms
        now[0] = 1 + i * 0.01
        passed += th.due("step:x", "run")
    assert 38 <= passed <= 41


def test_waiting_nodes_in_pipeline_order_and_the_running_stage():
    s = RunStats()
    started(s, ["source:people", "step:clean", "dest:load"], labels={"dest:load": "Load contacts"})
    snap = s.snapshot(now=T0 + 0.5)
    assert [n["id"] for n in snap["nodes"]] == ["source:people", "step:clean", "dest:load"]
    assert {n["status"] for n in snap["nodes"]} == {"waiting"}
    assert snap["live"] and snap["state"] == "running" and snap["stage"] is None
    s.feed(ev("node_started", 1, "source:people"))
    s.feed(ev("node_progress", 2, "source:people", rows=500, data={"phase": "read"}))
    snap = s.snapshot(now=T0 + 2)
    assert snap["stage"] == "Reading source people" and snap["rows_read"] == 500
    assert snap["nodes"][0]["status"] == "running" and snap["nodes"][0]["total"] is None
    assert snap["eta"] is None and present(snap)["eta_text"] == "—"
    s.feed(ev("node_finished", 3, "source:people", rows=800))
    s.feed(ev("node_started", 3, "step:clean"))
    s.feed(ev("node_progress", 4, "step:clean", rows=300, total=800, data={"phase": "run"}))
    snap = s.snapshot(now=T0 + 4)
    assert snap["stage"] == "Running step clean"
    assert snap["step"] == "clean" and snap["step_rows"] == 300 and snap["rows_read"] == 800
    assert snap["nodes"][0]["status"] == "done" and snap["nodes"][2]["name"] == "Load contacts"


def test_a_step_without_counts_yet_shows_no_numbers():
    s = RunStats()
    started(s, ["step:sql"])
    s.feed(ev("node_started", 0, "step:sql"))
    snap = s.snapshot(now=T0 + 5)
    node = snap["nodes"][0]
    assert node["status"] == "running" and node["rows"] is None and node["rate"] is None
    assert snap["step"] == "sql" and snap["step_rows"] is None
    assert present(snap)["nodes"][0]["rows_text"] == "—"
    s.feed(ev("node_finished", 6, "step:sql", rows=1200))
    assert s.snapshot(now=T0 + 6)["nodes"][0]["rows"] == 1200


def test_rate_over_the_last_ten_seconds_and_eta():
    s = RunStats()
    started(s, ["source:big"])
    s.feed(ev("node_started", 0, "source:big"))
    for t in range(1, 21):  # 1,000 rows a second for 20 s, then 5,000 a second
        rows = t * 1000 if t <= 10 else 10_000 + (t - 10) * 5000
        s.feed(ev("node_progress", t, "source:big", rows=rows, total=200_000))
    snap = s.snapshot(now=T0 + 20)
    assert snap["rate"] == pytest.approx(5000)
    node = snap["nodes"][0]
    assert node["rate"] == pytest.approx(5000) and node["pct"] == pytest.approx(30)
    assert snap["eta"] == pytest.approx((200_000 - 60_000) / 5000)
    view = present(snap)
    assert view["eta_text"] == "28 s" and view["rate_text"] == "5,000/s"
    assert view["nodes"][0]["total_text"] == "200,000" and view["rows_read_text"] == "60,000"
    # Stalled: the rate decays to nothing over the window, the ETA disappears.
    later = s.snapshot(now=T0 + 31)
    assert later["rate"] == 0 and later["eta"] is None


def test_rate_is_unknown_in_the_first_second():
    s = RunStats()
    started(s, ["source:a"])
    s.feed(ev("node_started", 0, "source:a"))
    s.feed(ev("node_progress", 0.5, "source:a", rows=100))
    assert s.snapshot(now=T0 + 0.6)["rate"] is None
    assert present(s.snapshot(now=T0 + 0.6))["rate_text"] == "—"


def test_estimated_totals_are_marked_and_replaced_by_the_real_count():
    s = RunStats()
    started(s, ["source:csv"])
    s.feed(ev("node_started", 0, "source:csv"))
    s.feed(ev("node_progress", 2, "source:csv", rows=1000, total=9000, data={"estimate": True}))
    s.feed(ev("node_progress", 4, "source:csv", rows=3000, total=9100, data={"estimate": True}))
    view = present(s.snapshot(now=T0 + 4))
    assert view["nodes"][0]["estimate"] and view["nodes"][0]["total_text"] == "≈ 9,100"
    assert view["eta_estimate"] and view["eta_text"].startswith("≈ ")
    s.feed(ev("node_finished", 5, "source:csv", rows=9050))
    node = s.snapshot(now=T0 + 5)["nodes"][0]
    assert node["total"] == 9050 and not node["estimate"] and node["pct"] == 100


def test_destination_phases_and_counters():
    s = RunStats()
    started(s, ["source:a", "dest:load", "dest:file"])
    s.feed(ev("node_started", 1, "dest:load"))
    s.feed(ev("node_progress", 2, "dest:load", rows=4000, total=10_000, data={"phase": "plan"}))
    snap = s.snapshot(now=T0 + 2)
    assert snap["stage"] == "Planning destination load" and snap["planned"] == 4000
    s.feed(ev("node_progress", 3, "dest:load", rows=10_000, total=10_000, data={"phase": "plan"}))
    s.feed(ev("node_progress", 4, "dest:load", rows=2000, total=10_000, data={"phase": "write"}))
    snap = s.snapshot(now=T0 + 4)
    assert snap["stage"] == "Writing to destination load"
    assert snap["planned"] == 10_000 and snap["written"] == 2000
    assert snap["nodes"][1]["phase"] == "write" and snap["nodes"][1]["rows"] == 2000
    s.feed(ev("node_progress", 6, "dest:load", rows=6000, total=10_000, data={"phase": "write"}))
    snap = s.snapshot(now=T0 + 6)
    assert snap["nodes"][1]["rate"] == pytest.approx(2000), "the write phase only"
    assert snap["eta"] == pytest.approx(2)
    done = {"planned": 10_000, "written": 9990, "failed": 10, "skipped": 4, "planned_only": False}
    s.feed(ev("node_finished", 6, "dest:load", rows=9990, data=done))
    s.feed(ev("node_started", 6, "dest:file", data={"file": True}))
    s.feed(ev("node_progress", 7, "dest:file", rows=50, total=9990, data={"phase": "write"}))
    snap = s.snapshot(now=T0 + 7)
    assert snap["stage"] == "Writing file file"
    assert (snap["written"], snap["failed"], snap["skipped"]) == (9990, 10, 4)
    assert snap["files_written"] == 50, "file outputs are counted apart"


def test_local_only_run_counts_planned_once_and_files_apart():
    s = RunStats()
    started(s, ["dest:load", "dest:changes"], local_only=True)
    s.feed(ev("node_started", 1, "dest:load"))
    s.feed(ev("node_finished", 2, "dest:load", rows=0, data={"planned": 300, "planned_only": True}))
    s.feed(ev("node_started", 2, "dest:changes", data={"file": True}))
    s.feed(ev("node_finished", 3, "dest:changes", rows=300, data={"planned": 300, "written": 300}))
    s.feed(ev("run_finished", 3, data={"status": "ok"}))
    view = present(s.snapshot(now=T0 + 9))
    assert view["local_only"] and view["planned"] == 300 and view["written"] == 0
    assert view["files_written_text"] == "300"


def test_dry_run_destination_shows_planned_rows():
    s = RunStats()
    started(s, ["dest:load"], dry_run=True)
    s.feed(ev("node_started", 1, "dest:load"))
    s.feed(ev("node_finished", 2, "dest:load", rows=0, data={"planned": 70, "planned_only": True}))
    s.feed(ev("run_finished", 3, data={"status": "planned"}))
    snap = s.snapshot(now=T0 + 100)
    assert snap["finished"] and not snap["live"] and snap["dry_run"]
    assert snap["nodes"][0]["rows"] == 70 and snap["planned"] == 70 and snap["written"] == 0
    assert snap["elapsed"] == pytest.approx(3) and snap["avg_rate"] == pytest.approx(70 / 3)


def test_final_summary_freezes_and_averages():
    s = RunStats()
    started(s, ["source:a", "dest:d"])
    s.feed(ev("node_started", 0, "source:a"))
    s.feed(ev("node_finished", 10, "source:a", rows=50_000))
    s.feed(ev("node_started", 10, "dest:d"))
    s.feed(ev("node_finished", 20, "dest:d", rows=50_000, data={"written": 50_000}))
    s.feed(ev("run_finished", 20, data={"status": "ok"}))
    a = s.snapshot(now=T0 + 25)
    b = s.snapshot(now=T0 + 500)
    assert a == b, "a finished run no longer changes with the clock"
    assert a["status"] == "ok" and a["rate"] is None and a["eta"] is None
    assert a["avg_rate"] == pytest.approx(2500)
    assert a["nodes"][0]["rate"] == pytest.approx(5000) and a["nodes"][0]["duration"] == 10
    view = present(a)
    assert view["elapsed_text"] == "20 s" and view["nodes"][1]["duration_text"] == "10 s"


def test_control_state_wins_while_live():
    s = RunStats()
    started(s, ["source:a"])
    s.feed(ev("node_started", 0, "source:a"))
    assert s.snapshot(now=T0 + 1, state="paused")["state"] == "paused"
    assert s.snapshot(now=T0 + 1, state="stopping")["state"] == "stopping"
    s.feed(ev("breakpoint_hit", 2, "source:a"))
    assert s.snapshot(now=T0 + 2)["state"] == "paused"
    s.feed(ev("resumed", 3))
    assert s.snapshot(now=T0 + 3)["state"] == "running"
    gone = s.snapshot(now=T0 + 9, state="interrupted")
    assert gone["finished"] and not gone["live"]


def test_flow_nodes_iterations_and_the_node_cap():
    assert node_parts("source:people") == ("source", "people", "")
    assert node_parts("task:load/import/dest:accounts") == ("dest", "accounts", "load/import")
    assert node_parts("task:each[3]/import") == ("task", "import", "each[3]")
    s = RunStats()
    started(s, ["task:prep", "task:each"])
    s.feed(ev("node_started", 0, "task:each"))
    s.feed(ev("node_progress", 1, "task:each", rows=2, total=100, data={"unit": "iterations"}))
    for i in range(80):
        n = f"task:each[{i}]/import/source:people"
        s.feed(ev("node_started", 1 + i, n))
        s.feed(ev("node_finished", 1.5 + i, n, rows=10))
    snap = s.snapshot(now=T0 + 90)
    loop = next(n for n in snap["nodes"] if n["id"] == "task:each")
    assert loop["unit"] == "iterations" and loop["rate"] is None and loop["pct"] == 2
    assert snap["rows_read"] == 800, "iterations are not rows"
    assert len(snap["nodes"]) == runstats.MAX_NODES and snap["hidden_nodes"] == 22
    assert snap["nodes"][-1]["id"] == "task:each[79]/import/source:people"
    assert snap["nodes"][0]["id"] == "task:prep"


# the engine side


def big_csv(path: Path, rows: int) -> None:
    lines = ["id,name,city"] + [f"{i},Person {i},Town {i % 97}" for i in range(rows)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


BIG_JOB = """\
job: big-file
sources:
  people:
    type: csv
    path: people.csv
steps:
- name: towns
  sql: SELECT id, upper(city) AS city FROM people
destinations:
- type: csv
  name: copy
  from: towns
  path: out/towns.csv
"""


async def run_big(tmp_path: Path, store, client, profile, rows: int):
    big_csv(tmp_path / "people.csv", rows)
    return await run_job(
        load_job(BIG_JOB),
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
    )


async def test_big_csv_job_reports_progress_with_estimated_totals(
    tmp_path, store, client, profile, monkeypatch
):
    monkeypatch.setattr(runner_mod, "STAGE_ROWS", 1000)
    monkeypatch.setattr(runstats, "PROGRESS_EVERY_S", 0.0)
    rep = await run_big(tmp_path, store, client, profile, 50_000)
    assert rep.status == "ok", rep.errors
    events = [e for _, e in read_events(store, rep.run_id, limit=10_000)]
    first = events[0]
    assert first.kind == "run_started"
    assert first.data["nodes"] == ["source:people", "step:towns", "dest:copy"]
    src = [e for e in events if e.kind == "node_progress" and e.node == "source:people"]
    assert len(src) == 50
    rows = [e.rows for e in src]
    assert rows == sorted(rows) and rows[0] == 1000 and rows[-1] == 50_000
    assert all(e.data.get("estimate") and e.data.get("phase") == "read" for e in src)
    assert all(e.total is not None and e.total >= e.rows for e in src)
    assert abs(src[-1].total - 50_000) < 50_000 * 0.2, "the size estimate is in the right area"
    out = [e for e in events if e.kind == "node_progress" and e.node == "dest:copy"]
    assert len(out) >= 5 and out[-1].rows == 50_000 and {e.total for e in out} == {50_000}
    assert [e.rows for e in out] == sorted(e.rows for e in out)
    fin = next(e for e in events if e.kind == "node_finished" and e.node == "dest:copy")
    assert fin.data["written"] == 50_000 and fin.data["planned_only"] is False
    started_file = next(e for e in events if e.kind == "node_started" and e.node == "dest:copy")
    assert started_file.data == {"file": True}

    stats = RunStats()
    stats.feed_all(events)
    snap = stats.snapshot()
    assert snap["finished"] and snap["status"] == "ok"
    assert snap["rows_read"] == 50_000 and snap["files_written"] == 50_000 and snap["written"] == 0
    assert [n["status"] for n in snap["nodes"]] == ["done", "done", "done"]
    assert snap["nodes"][0]["total"] == 50_000 and not snap["nodes"][0]["estimate"]


async def test_progress_is_throttled_for_big_runs(tmp_path, store, client, profile, monkeypatch):
    monkeypatch.setattr(runner_mod, "STAGE_ROWS", 500)
    rep = await run_big(tmp_path, store, client, profile, 50_000)
    assert rep.status == "ok", rep.errors
    events = [e for _, e in read_events(store, rep.run_id, limit=10_000)]
    src = [e for e in events if e.kind == "node_progress" and e.node == "source:people"]
    assert src, "the first batch always shows"
    span = max(src[-1].ts - src[0].ts, 0.0)
    assert len(src) <= span / runstats.PROGRESS_EVERY_S + 2, "100 batches, a few events a second"
    assert len(src) < 100


async def test_parquet_sources_know_their_total(tmp_path, store, client, profile, monkeypatch):
    pa = pytest.importorskip("pyarrow")
    import pyarrow.parquet as pq

    monkeypatch.setattr(runner_mod, "STAGE_ROWS", 1000)
    monkeypatch.setattr(runstats, "PROGRESS_EVERY_S", 0.0)
    n = 5000
    pq.write_table(pa.table({"id": list(range(n)), "city": ["Town"] * n}), tmp_path / "p.parquet")
    job = load_job(
        BIG_JOB.replace("type: csv\n    path: people.csv", "type: parquet\n    path: p.parquet")
    )
    rep = await run_job(
        job,
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
    )
    assert rep.status == "ok", rep.errors
    events = read_events(store, rep.run_id)
    src = [e for _, e in events if e.kind == "node_progress" and e.node == "source:people"]
    assert len(src) == 5 and {e.total for e in src} == {n}
    assert not any(e.data.get("estimate") for e in src)


def test_dataverse_page_totals_only_when_exact():
    key = "@Microsoft.Dynamics.CRM.totalrecordcount"
    assert runner_mod._annotated_count({key: 1200}, None) == 1200
    assert runner_mod._annotated_count({key: 1200}, 50) == 50
    assert runner_mod._annotated_count({key: -1}, None) is None
    capped = {key: 5000, "@Microsoft.Dynamics.CRM.totalrecordcountlimitexceeded": True}
    assert runner_mod._annotated_count(capped, None) is None
    assert runner_mod._annotated_count({"value": []}, None) is None


def test_checks_finish_as_done_or_failed():
    s = RunStats()
    started(s, ["source:a"])
    s.feed(ev("check_passed", 1, "check:a", data={"severity": "error"}))
    s.feed(ev("check_failed", 2, "check:b", rows=3, data={"severity": "warn"}))
    s.feed(ev("check_failed", 3, "check:c", rows=1, data={"severity": "error"}))
    s.feed(ev("check_passed", 4, "check:c", data={"severity": "error"}))
    s.feed(ev("run_finished", 5, data={"status": "failed"}))
    status = {n["id"]: n["status"] for n in s.snapshot(now=T0 + 9)["nodes"]}
    assert status["check:a"] == status["check:b"] == "done", "a warning still counts as done"
    assert status["check:c"] == "failed", "a failed check stays failed"
