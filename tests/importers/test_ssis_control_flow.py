"""SSIS control flow -> flow files (`flow:`)."""

from __future__ import annotations

from pathlib import Path

import dtsx_builder as b
import pytest
from control_fixtures import write_project

from d365tool.importers.ssis import import_ssis
from d365tool.importers.ssis.control import split_args
from d365tool.jobs.flow_runner import load_flow
from d365tool.jobs.flow_validate import validate_flow
from d365tool.jobs.io import load_job


@pytest.fixture(scope="module")
def imported(tmp_path_factory):
    d = tmp_path_factory.mktemp("cf")
    write_project(d / "proj")
    return import_ssis(d / "proj", d / "out")


@pytest.fixture(scope="module")
def flow(imported):
    path = next(p for p in imported.control_flows if p.name == "main.flow.yaml")
    return load_flow(path)


def task(tasks, name):
    return next(t for t in tasks if t.name == name)


def test_one_flow_file_per_package(imported):
    names = sorted(p.relative_to(imported.out_dir).as_posix() for p in imported.control_flows)
    assert names == ["child/child.flow.yaml", "main/main.flow.yaml"]
    for c in imported.control:
        assert c.errors == []
    main = load_flow(imported.out_dir / "main" / "main.flow.yaml")
    findings = validate_flow(main, base_dir=imported.out_dir / "main", load_job=load_job)
    assert [f for f in findings if f.level == "error"] == []
    assert {f.level for f in findings} == {"warning"}


def test_flow_header_vars_params_and_origin(imported, flow):
    text = (imported.out_dir / "main" / "main.flow.yaml").read_text(encoding="utf-8")
    assert text.startswith("# Imported from SSIS")
    assert "Data connection 'contoso_staging'" in text
    assert flow.flow == "main"
    assert flow.origin is not None and flow.origin.package == "Main.dtsx"
    assert flow.params["pThreshold"].type == "int" and flow.params["pThreshold"].default == 10
    assert flow.vars["vCount"].type == "int" and flow.vars["vFile"].type == "str"


def test_sequence_and_execute_sql(flow):
    prepare = task(flow.tasks, "prepare")
    assert prepare.type == "sequence"
    trunc, count = prepare.tasks
    assert trunc.type == "sql" and trunc.connection == "contoso_staging"
    assert trunc.result == "none"
    assert count.query.endswith("priority > ?")
    assert count.params == ["{pThreshold}"]
    assert (count.result, count.result_var) == ("scalar", "vCount")
    assert count.after is None  # runs after truncate_staging succeeded


def test_for_loop_and_process(flow):
    loop = task(flow.tasks, "retry_loop")
    assert loop.type == "for"
    assert loop.init == {"vI": "0"}
    assert loop.condition == "@vI < 3"
    assert loop.increment == {"vI": "@vI + 1"}
    assert [(c.task, c.on, c.when) for c in loop.after] == [("prepare", "success", "@vCount > 0")]
    ping = loop.tasks[0]
    assert ping.type == "process" and ping.command == "ping"
    assert ping.args == ["-n", "1", "contoso.com"]
    assert ping.stdout_var == "vStatus"


def test_foreach_files_with_data_flow_and_file_task(imported, flow):
    each = task(flow.tasks, "each_file")
    assert each.type == "foreach"
    assert each.over.files == "../files/Inbox/*.csv"
    assert each.as_ == "vFile"
    load, archive = each.tasks
    assert load.type == "job" and load.job == "load-contacts.yaml"
    assert (imported.out_dir / "main" / "load-contacts.yaml").exists()
    assert archive.type == "file" and archive.action == "move"
    assert (archive.path, archive.to, archive.if_exists) == (
        "{vFile}",
        "../files/Archive/",
        "overwrite",
    )
    assert archive.after is None
    assert [t.name for t in each.on_finish] == ["count_file"]
    assert each.on_finish[0].type == "set" and each.on_finish[0].expression == "@vCount + 1"
    assert any(t.kind == "event_handler" for t in each.todo)


def test_mail_with_property_expression(flow):
    notify = task(flow.tasks, "notify")
    assert notify.type == "mail" and notify.connection == "contoso_smtp"
    assert notify.to == "ops@contoso.com"
    assert notify.subject == "Loaded {vCount} rows"
    assert notify.body == "Contacts loaded."
    assert [(c.task, c.on) for c in notify.after] == [("each_file", "completion")]


def test_execute_package_points_at_child_job(flow):
    child = task(flow.tasks, "run_child")
    assert child.type == "job" and child.job == "../child/child-flow.yaml"
    assert child.after is None


def test_failure_path_script_stub_and_or_constraints(flow):
    script = task(flow.tasks, "log_failure")
    # The Script Task's C# source becomes a runnable csharp script task (no TODO).
    assert script.type == "script" and script.language == "csharp"
    assert "public void Main()" in script.code
    assert [(c.task, c.on) for c in script.after] == [("prepare", "failure")]
    assert not script.todo
    cleanup = task(flow.tasks, "cleanup")
    assert cleanup.type == "set" and cleanup.var == "vStatus"
    assert cleanup.after_mode == "any"
    assert {c.task for c in cleanup.after} == {"run_child", "log_failure"}


def test_disabled_task_and_handlers(flow):
    old = task(flow.tasks, "delete_old_export")
    assert old.enabled is False and old.after == []
    assert (old.type, old.action, old.path) == ("file", "delete", "../files/old.csv")
    assert [t.name for t in flow.on_error] == ["mail_error"]
    assert flow.on_error[0].body == "{error_message}"
    assert any("OnWarning" in t.reason for t in flow.todo)


def test_report_lists_control_flows(imported):
    text = imported.report.read_text(encoding="utf-8")
    assert "## Control flows" in text
    assert "| retry_loop | For Loop Container | for |" in text
    assert "OnError handler -> on_error" in text
    assert "| Script Task | script (csharp) |" in text


def test_report_only_converts_without_writing(tmp_path):
    write_project(tmp_path / "proj")
    r = import_ssis(tmp_path / "proj", tmp_path / "out", report_only=True)
    assert r.control_flows == []
    assert {c.flow.flow for c in r.control} == {"main", "child"}


def test_unknown_child_package_and_unconverted_expression(tmp_path):
    pkg = b.Package("Solo")
    first = b.Exec(
        "Run Missing",
        "Microsoft.ExecutePackageTask",
        b.el("ExecutePackageTask", {}, "<PackageName>Missing.dtsx</PackageName>"),
    )
    second = b.Exec("Odd Task", "Microsoft.WebServiceTask")
    loop = b.Exec("Loop", "STOCK:FORLOOP", EvalExpression="@[System::StartTime] < GETDATE()")
    for ex in (first, second, loop):
        pkg.add_exec(ex)
    pkg.raw_prec.append(
        b.constraint(
            "Package", "C", first.ref_id, second.ref_id, expression="CODEPOINT(@[User::x]) == 1"
        )
    )
    (tmp_path / "Solo.dtsx").write_text(pkg.xml(), encoding="utf-8")
    r = import_ssis(tmp_path / "Solo.dtsx", tmp_path / "out")
    assert r.control[0].errors == []
    flow = load_flow(r.control_flows[0])
    missing, odd, lp = flow.tasks
    assert missing.type == "wait" and "Missing.dtsx" in missing.todo[0].reason
    assert odd.type == "wait" and odd.todo[0].kind == "task"
    assert odd.after is None  # the condition was dropped: plain "after run_missing"
    assert any(t.kind == "precedence" for t in odd.todo)
    assert lp.condition == "false" and lp.todo[0].kind == "forloop"
    assert lp.after == []


def test_reimport_keeps_overwritten_files_as_versions(tmp_path):
    from d365tool.jobs.history import FileHistory

    write_project(tmp_path / "proj")
    first = import_ssis(tmp_path / "proj", tmp_path / "out")
    flow_file = next(p for p in first.control_flows if p.name == "main.flow.yaml")
    job_file = first.flows[0].file
    edited = flow_file.read_text(encoding="utf-8") + "# local edit\n"
    flow_file.write_text(edited, encoding="utf-8")
    job_file.write_text(job_file.read_text(encoding="utf-8") + "# mine\n", encoding="utf-8")
    import_ssis(tmp_path / "proj", tmp_path / "out")
    for path in (flow_file, job_file):
        assert [v.source for v in FileHistory(path).versions()] == ["original", "import"]
    assert FileHistory(flow_file).text("v1") == edited


def test_split_args():
    assert split_args('-a "two words" b') == ["-a", "two words", "b"]
    assert split_args('""') == [""]


def test_flow_file_is_not_a_job(imported):
    path: Path = imported.control_flows[0]
    with pytest.raises(Exception):  # noqa: B017
        load_job(path)
