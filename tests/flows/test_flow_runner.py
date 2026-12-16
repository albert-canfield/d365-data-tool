# ruff: noqa: E501 - flow YAML fixtures read best on one line
from __future__ import annotations

import sys
import zipfile

import httpx
from flowfixtures import FakeJobs, FakeServices, run, statuses

from d365tool.jobs.flow_runner import JobResult


def test_default_order_and_precedence_outcomes(tmp_path):
    rep = run(
        """
flow: x
vars: {log: {type: list, default: []}}
tasks:
  - {name: a, type: set, var: log, value: [a]}
  - {name: boom, type: fail, message: bad}
  - {name: on_fail, type: set, var: log, value: [failure], after: [{task: boom, on: failure}]}
  - {name: on_ok, type: set, var: log, value: [success], after: [{task: boom, on: success}]}
  - {name: always, type: set, var: log, value: [done], after: [{task: boom, on: completion}]}
  - {name: chained, type: set, var: log, value: [chained]}
""",
        tmp_path,
    )
    st = statuses(rep)
    assert st["a"] == "succeeded" and st["boom"] == "failed"
    assert st["on_fail"] == "succeeded" and st["always"] == "succeeded"
    assert st["on_ok"] == "skipped"
    # `chained` runs after `always` (the previous task), which succeeded.
    assert st["chained"] == "succeeded"
    # boom's failure is handled by a sibling, so the flow succeeds.
    assert rep.status == "succeeded"


def test_unhandled_failure_fails_the_flow_and_skips_dependants(tmp_path):
    rep = run(
        """
flow: x
tasks:
  - {name: boom, type: fail, message: "bad {flow_name}"}
  - {name: next, type: wait, seconds: 0}
""",
        tmp_path,
    )
    assert rep.status == "failed"
    assert statuses(rep) == {"boom": "failed", "next": "skipped"}
    assert rep.tasks["boom"].message == "bad x"


def test_expression_constraints_and_any(tmp_path):
    rep = run(
        """
flow: x
vars: {n: 5}
tasks:
  - {name: a, type: wait, seconds: 0}
  - {name: b, type: fail, after: []}
  - {name: big, type: set, var: n, value: 1, after: [{task: a, when: "@n > 3"}]}
  - {name: small, type: set, var: n, value: 2, after: [{task: a, when: "@n > 30"}]}
  - name: either
    type: set
    var: n
    value: 3
    after_mode: any
    after: [{task: a, on: failure}, {task: b, on: failure}]
""",
        tmp_path,
    )
    st = statuses(rep)
    assert st["big"] == "succeeded" and st["small"] == "skipped" and st["either"] == "succeeded"


def test_continue_on_error(tmp_path):
    rep = run(
        """
flow: x
tasks:
  - {name: boom, type: fail, continue_on_error: true}
  - {name: next, type: wait, seconds: 0, after: [{task: boom, on: completion}]}
""",
        tmp_path,
    )
    assert rep.status == "succeeded"
    assert statuses(rep)["next"] == "succeeded"


def test_foreach_items_range_and_files(tmp_path):
    (tmp_path / "in").mkdir()
    for n in ("b.csv", "a.csv", "skip.txt"):
        (tmp_path / "in" / n).write_text("x")
    rep = run(
        """
flow: x
vars: {seen: {type: list, default: []}, total: 0, files: 0}
tasks:
  - name: words
    type: foreach
    over: {items: [red, green]}
    as: w
    tasks: [{name: add, type: set, var: total, expression: "@total + 1"}]
  - name: nums
    type: foreach
    over: {range: [1, 5, 2]}
    as: i
    tasks: [{name: add, type: set, var: total, expression: "@total + @i"}]
  - name: each_file
    type: foreach
    over: {files: "in/*.csv"}
    as: file
    tasks: [{name: count, type: set, var: files, expression: "@files + 1"}]
""",
        tmp_path,
    )
    assert rep.status == "succeeded"
    assert rep.vars["total"] == 2 + 1 + 3 + 5
    assert rep.vars["files"] == 2
    assert rep.vars["file"].endswith("b.csv")
    assert rep.tasks["each_file"].message == "2 iteration(s)"


def test_foreach_rows_from_query_and_source(tmp_path):
    (tmp_path / "people.csv").write_text("name,age\nAda,36\nAlan,41\n")
    svc = FakeServices(tmp_path)
    svc.kinds["db"] = "postgres"
    svc.sql_result = (["id", "name"], [[1, "contoso"], [2, "fabrikam"]], 2)
    rep = run(
        """
flow: x
vars: {last: "", ages: 0}
tasks:
  - name: rows
    type: foreach
    over: {query: "SELECT id, name FROM accounts WHERE x = %s", params: ["{flow_name}"], connection: db}
    as: row
    columns: {name: last}
    tasks: [{name: t, type: wait, seconds: 0}]
  - name: people
    type: foreach
    over: {source: {type: csv, path: people.csv}}
    as: p
    tasks: [{name: add, type: set, var: ages, expression: "@ages + 1"}]
""",
        tmp_path,
        services=svc,
    )
    assert rep.status == "succeeded", rep.errors
    assert svc.sql == [("postgres", "db", "SELECT id, name FROM accounts WHERE x = %s", ["x"])]
    assert rep.vars["last"] == "fabrikam"
    assert rep.vars["row"] == {"id": 2, "name": "fabrikam"}
    assert rep.vars["ages"] == 2


def test_for_loop_and_if(tmp_path):
    rep = run(
        """
flow: x
vars: {i: 0, sum: 0, branch: ""}
tasks:
  - name: loop
    type: for
    init: {i: 1}
    condition: "@i <= 4"
    increment: {i: "@i + 1"}
    tasks: [{name: add, type: set, var: sum, expression: "@sum + @i"}]
  - name: check
    type: if
    condition: "@sum = 10"
    then: [{name: yes, type: set, var: branch, value: then}]
    else: [{name: no, type: set, var: branch, value: else}]
""",
        tmp_path,
    )
    assert rep.vars["sum"] == 10 and rep.vars["i"] == 5
    assert rep.vars["branch"] == "then"
    assert "check/no" not in rep.tasks


def test_for_loop_guard(tmp_path):
    rep = run(
        """
flow: x
vars: {i: 0}
tasks:
  - {name: loop, type: for, condition: "1 = 1", max_iterations: 3, tasks: [{name: w, type: wait, seconds: 0}]}
""",
        tmp_path,
    )
    assert rep.status == "failed"
    assert "max_iterations" in rep.tasks["loop"].message


def test_parallel_runs_concurrently_with_a_limit(tmp_path):
    rep = run(
        """
flow: x
tasks:
  - name: p
    type: parallel
    max_concurrency: 2
    tasks:
      - {name: a, type: wait, seconds: 0.3}
      - {name: b, type: wait, seconds: 0.3}
      - {name: c, type: fail, continue_on_error: true}
""",
        tmp_path,
    )
    assert rep.status == "succeeded"
    a, b = rep.tasks["p/a"], rep.tasks["p/b"]
    assert abs(a.started_at - b.started_at) < 0.2


def test_retry_and_timeout(tmp_path):
    rep = run(
        f"""
flow: x
tasks:
  - name: flaky
    type: process
    command: {sys.executable}
    args: ["-c", "import sys, pathlib; p = pathlib.Path('n'); n = int(p.read_text()) if p.exists() else 0; p.write_text(str(n + 1)); sys.exit(0 if n >= 1 else 3)"]
    retry: {{attempts: 3, delay: 0.01, backoff: 2}}
  - {{name: slow, type: wait, seconds: 5, timeout: 0.2, after: []}}
""",
        tmp_path,
    )
    assert rep.tasks["flaky"].status == "succeeded" and rep.tasks["flaky"].attempts == 2
    assert rep.tasks["slow"].status == "failed"
    assert "timed out" in rep.tasks["slow"].message


def test_handlers_task_and_flow_level(tmp_path):
    rep = run(
        """
flow: x
vars: {why: "", done: 0, ok: 0}
tasks:
  - name: risky
    type: fail
    message: disk full
    continue_on_error: true
    on_error: [{name: note, type: set, var: why, value: "{error_task}: {error_message}"}]
    on_finish: [{name: fin, type: set, var: done, expression: "@done + 1"}]
  - {name: final, type: fail, message: last, after: [{task: risky, on: completion}]}
on_error: [{name: flow_err, type: set, var: ok, value: -1}]
on_success: [{name: flow_ok, type: set, var: ok, value: 1}]
on_finish: [{name: flow_fin, type: set, var: done, expression: "@done + 10"}]
""",
        tmp_path,
    )
    assert rep.vars["why"] == "risky: disk full"
    assert rep.status == "failed"
    assert rep.vars["ok"] == -1 and rep.vars["done"] == 11
    assert "on_success/flow_ok" not in rep.tasks


def test_failing_handler_fails_the_task(tmp_path):
    rep = run(
        """
flow: x
tasks:
  - name: a
    type: wait
    seconds: 0
    on_success: [{name: h, type: fail, message: nope}]
""",
        tmp_path,
    )
    assert (
        rep.tasks["a"].status == "failed" and "on_success handler failed" in rep.tasks["a"].message
    )


def test_succeed_ends_the_flow(tmp_path):
    rep = run(
        """
flow: x
tasks:
  - name: s
    type: sequence
    tasks:
      - {name: stop_here, type: succeed, message: "nothing to do"}
      - {name: never, type: fail}
  - {name: never2, type: fail}
""",
        tmp_path,
    )
    assert rep.status == "succeeded"
    assert "s/never" not in rep.tasks and "never2" not in rep.tasks
    assert rep.tasks["s"].status == "succeeded"


def test_params_env_and_vars(tmp_path):
    from d365tool.jobs.flow_models import Environment

    rep = run(
        """
flow: x
params:
  inbox: {type: str, default: in/}
  limit: {type: int, required: true}
vars: {out: ""}
tasks:
  - {name: s, type: set, var: out, value: "{inbox}:{limit}:{env}"}
""",
        tmp_path,
        env="uat",
        environment=Environment(params={"inbox": "uat/in/", "limit": "7"}),
    )
    assert rep.vars["out"] == "uat/in/:7:uat"


def test_job_task(tmp_path):
    (tmp_path / "contacts.yaml").write_text("job: contacts\n")
    jobs = FakeJobs({"contacts.yaml": JobResult(status="ok", rows_written=12, rows_read=20)})
    rep = run(
        """
flow: x
profile: dev
vars: {written: 0, st: ""}
tasks:
  - name: each
    type: foreach
    over: {items: [a.csv, b.csv]}
    as: f
    tasks:
      - {name: load, type: job, job: contacts.yaml, vars: {path: "in/{f}", n: 3}, set: {written: rows_written, st: status}}
""",
        tmp_path,
        jobs=jobs,
    )
    assert rep.status == "succeeded"
    assert [c.vars for c in jobs.calls] == [
        {"path": "in/a.csv", "n": 3},
        {"path": "in/b.csv", "n": 3},
    ]
    assert jobs.calls[0].profile == "dev" and jobs.calls[0].dry_run is False
    assert rep.vars["written"] == 12 and rep.vars["st"] == "ok"
    assert rep.tasks["each[1]/load"].job_runs == [102]
    jobs2 = FakeJobs({"contacts.yaml": JobResult(status="completed_with_errors", errors=["row 3"])})
    rep2 = run(
        "flow: y\ntasks: [{name: load, type: job, job: contacts.yaml}]",
        tmp_path,
        jobs=jobs2,
        dry_run=True,
    )
    assert jobs2.calls[0].dry_run is True
    assert rep2.status == "failed" and "row 3" in rep2.tasks["load"].message


def test_file_tasks_local(tmp_path):
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "a.csv").write_text("1")
    (tmp_path / "in" / "b.csv").write_text("2")
    rep = run(
        """
flow: x
vars: {moved: {type: list, default: []}}
tasks:
  - {name: mk, type: file, action: mkdir, path: archive/deep}
  - {name: cp, type: file, action: copy, path: "in/*.csv", to: archive/deep/}
  - {name: zip, type: file, action: zip, path: "in/*.csv", to: out/all.zip}
  - {name: unzip, type: file, action: unzip, path: out/all.zip, to: restored/}
  - {name: mv, type: file, action: move, path: in/a.csv, to: done/a.csv, result_var: moved}
  - {name: rm, type: file, action: delete, path: "in/*.csv"}
""",
        tmp_path,
    )
    assert rep.status == "succeeded", rep.tasks
    assert sorted(p.name for p in (tmp_path / "archive" / "deep").iterdir()) == ["a.csv", "b.csv"]
    assert sorted(zipfile.ZipFile(tmp_path / "out" / "all.zip").namelist()) == ["a.csv", "b.csv"]
    assert (tmp_path / "restored" / "b.csv").read_text() == "2"
    assert (tmp_path / "done" / "a.csv").exists() and not list((tmp_path / "in").iterdir())
    assert len(rep.vars["moved"]) == 1


def test_file_tasks_dry_run_change_nothing(tmp_path):
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "a.csv").write_text("1")
    rep = run(
        """
flow: x
tasks:
  - {name: mv, type: file, action: move, path: "in/*.csv", to: done/}
  - {name: mk, type: file, action: mkdir, path: newdir}
""",
        tmp_path,
        dry_run=True,
    )
    assert rep.status == "succeeded"
    assert (tmp_path / "in" / "a.csv").exists() and not (tmp_path / "newdir").exists()
    assert rep.tasks["mv"].message.startswith("would move")


def test_mail_task(tmp_path):
    (tmp_path / "report.txt").write_text("hello")
    svc = FakeServices(tmp_path)
    rep = run(
        """
flow: x
params: {to: "ops@contoso.com; it@contoso.com"}
vars: {n: 4}
tasks:
  - {name: m, type: mail, connection: smtp1, to: "{to}", cc: [boss@contoso.com], subject: "Loaded {n}", body: "Flow {flow_name}", attach: [report.txt]}
""",
        tmp_path,
        services=svc,
    )
    assert rep.status == "succeeded", rep.tasks
    conn, msg = svc.mails[0]
    assert conn == "smtp1" and msg.to == ["ops@contoso.com", "it@contoso.com"]
    assert msg.cc == ["boss@contoso.com"] and msg.subject == "Loaded 4" and msg.body == "Flow x"
    assert msg.attachments[0][0] == "report.txt" and msg.attachments[0][1] == b"hello"
    svc2 = FakeServices(tmp_path)
    run("flow: x\ntasks: [{name: m, type: mail, connection: c, to: a@contoso.com, subject: s}]",
        tmp_path, services=svc2, dry_run=True)  # fmt: skip
    assert svc2.mails == []


def test_process_task(tmp_path):
    rep = run(
        f"""
flow: x
vars: {{out: "", code: 0}}
tasks:
  - name: p
    type: process
    command: {sys.executable}
    args: ["-c", "import os, sys; print('hi', os.environ['WHO']); sys.exit(2)"]
    env: {{WHO: "{{flow_name}}"}}
    success_codes: [0, 2]
    stdout_var: out
    exit_code_var: code
  - {{name: bad, type: process, command: {sys.executable}, args: ["-c", "import sys; sys.exit(5)"]}}
""",
        tmp_path,
    )
    assert rep.vars["out"] == "hi x" and rep.vars["code"] == 2
    assert rep.tasks["bad"].status == "failed" and "exit code 5" in rep.tasks["bad"].message


def test_sql_task_results(tmp_path):
    svc = FakeServices(tmp_path)
    svc.sql_result = (["n"], [[42]], 1)
    rep = run(
        """
flow: x
vars: {n: 0, rows: {type: list, default: []}}
tasks:
  - {name: q, type: sql, connection: db, query: "SELECT count(*) AS n FROM t WHERE d = ?", params: ["{flow_name}"], result: scalar, result_var: n}
  - {name: r, type: sql, connection: db, query: "SELECT 1", result: rows, result_var: rows}
""",
        tmp_path,
        services=svc,
    )
    assert rep.vars["n"] == 42 and rep.vars["rows"] == [{"n": 42}]
    assert svc.sql[0] == ("sqlserver", "db", "SELECT count(*) AS n FROM t WHERE d = ?", ["x"])
    svc.kinds["files"] = "sftp"
    rep2 = run(
        "flow: x\ntasks: [{name: q, type: sql, connection: files, query: x}]",
        tmp_path,
        services=svc,
    )
    assert "not a database" in rep2.tasks["q"].message


def test_http_task(tmp_path):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (request.method, str(request.url), request.headers.get("x-run"), request.content)
        )
        if request.url.path == "/missing":
            return httpx.Response(404, text="nope")
        return httpx.Response(200, json={"ok": True, "count": 3})

    svc = FakeServices(tmp_path)
    svc.http_transport = httpx.MockTransport(handler)
    rep = run(
        """
flow: x
vars: {res: {type: any}, code: 0}
tasks:
  - {name: h, type: http, method: POST, url: "https://api.contoso.com/load", headers: {x-run: "{flow_name}"}, json: {flow: "{flow_name}"}, result_var: res, status_var: code}
  - {name: missing, type: http, url: "https://api.contoso.com/missing", after: []}
""",
        tmp_path,
        services=svc,
    )
    assert rep.vars["res"] == {"ok": True, "count": 3} and rep.vars["code"] == 200
    assert seen[0][0] == "POST" and seen[0][2] == "x" and b'"flow"' in seen[0][3]
    assert rep.tasks["missing"].status == "failed" and "404" in rep.tasks["missing"].message


def test_wait_until_file(tmp_path):
    (tmp_path / "ready.flag").write_text("")
    rep = run(
        "flow: x\ntasks: [{name: w, type: wait, until_file: 'ready.*', poll: 0.05}]", tmp_path
    )
    assert rep.status == "succeeded" and "1 file" in rep.tasks["w"].message


def test_script_task(tmp_path):
    rep = run(
        """
flow: x
params: {base: 10}
vars: {total: 1, label: ""}
tasks:
  - name: s
    type: script
    code: |
      def process(rows, ctx):
          v = rows[0]
          return {"total": v["total"] + v["base"], "label": ctx.vars["flow_name"]}
""",
        tmp_path,
    )
    assert rep.status == "succeeded", rep.tasks
    assert rep.vars["total"] == 11 and rep.vars["label"] == "x"


def test_report_files_written(tmp_path):
    rep = run("flow: x\ntasks: [{name: a, type: wait, seconds: 0}]", tmp_path)
    import json
    from pathlib import Path

    data = json.loads((Path(rep.log_dir) / "report.json").read_text())
    assert data["status"] == "succeeded" and "a" in data["tasks"]
    assert (Path(rep.log_dir) / "flow.log").read_text().count("task a") >= 2
