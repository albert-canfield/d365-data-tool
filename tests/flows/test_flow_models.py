from __future__ import annotations

import pytest
from flowfixtures import flow_of
from pydantic import ValidationError

from d365tool.jobs.flow_models import Environment, coerce, walk
from d365tool.jobs.flow_validate import dependencies, find_cycle, order, validate_flow

BASE = """
flow: contoso-nightly
params:
  inbox: {type: str, default: in/}
vars:
  loaded: 0
  names: [a, b]
tasks:
  - {name: first, type: set, var: loaded, value: 1}
  - name: each
    type: foreach
    over: {items: [x, y]}
    as: item
    tasks:
      - {name: echo, type: set, var: loaded, expression: "@loaded + 1"}
  - {name: last, type: set, var: loaded, value: 0, after: "each:completion"}
"""


def test_shorthands_and_walk():
    f = flow_of(BASE)
    assert f.vars["loaded"].type == "int" and f.vars["loaded"].default == 0
    assert f.vars["names"].type == "list"
    assert f.params["inbox"].default == "in/"
    last = f.tasks[2]
    assert last.after[0].task == "each" and last.after[0].on == "completion"
    assert [p for p, _ in walk(f.tasks)] == ["first", "each", "each/echo", "last"]


def test_reserved_and_bad_names():
    with pytest.raises(ValidationError, match="reserved"):
        flow_of("flow: x\ntasks: [{name: on_error, type: wait, seconds: 1}]")
    with pytest.raises(ValidationError, match="task name"):
        flow_of("flow: x\ntasks: [{name: 'a/b', type: wait, seconds: 1}]")
    with pytest.raises(ValidationError, match="built-in"):
        flow_of("flow: x\nvars: {run_id: 1}")
    with pytest.raises(ValidationError, match="both param and var"):
        flow_of("flow: x\nparams: {a: 1}\nvars: {a: 2}")


@pytest.mark.parametrize(
    "over, msg",
    [
        ("{}", "exactly one"),
        ("{items: [1], range: [1, 2]}", "exactly one"),
        ("{range: [1]}", "from, to"),
        ("{range: [1, 5, 0]}", "step"),
        ("{query: SELECT 1}", "database connection"),
    ],
)
def test_foreach_over_validation(over, msg):
    with pytest.raises(ValidationError, match=msg):
        flow_of(f"flow: x\ntasks: [{{name: l, type: foreach, over: {over}, tasks: []}}]")


def test_one_of_fields():
    with pytest.raises(ValidationError, match="expression or value"):
        flow_of("flow: x\ntasks: [{name: s, type: set, var: a}]")
    with pytest.raises(ValidationError, match="seconds or until_file"):
        flow_of("flow: x\ntasks: [{name: w, type: wait}]")
    with pytest.raises(ValidationError, match="code or file"):
        flow_of("flow: x\ntasks: [{name: s, type: script}]")


def test_coerce():
    assert coerce("3", "int") == 3
    assert coerce("yes", "bool") is True
    assert coerce("2026-01-02T03:04:05", "date") == "2026-01-02"
    assert coerce("a, b", "list") == ["a", "b"]
    with pytest.raises(ValueError):
        coerce("maybe", "bool")


def test_dependencies_order_and_cycles():
    f = flow_of(
        """
flow: x
tasks:
  - {name: a, type: wait, seconds: 0}
  - {name: b, type: wait, seconds: 0, after: [c]}
  - {name: c, type: wait, seconds: 0, after: []}
"""
    )
    deps = dependencies(f.tasks)
    assert deps["a"] == [] and deps["c"] == []
    assert deps["b"] == [("c", "success", None)]
    assert [t.name for t in order(f.tasks)] == ["a", "c", "b"]
    cyc = flow_of(
        """
flow: x
tasks:
  - {name: a, type: wait, seconds: 0, after: [b]}
  - {name: b, type: wait, seconds: 0}
"""
    )
    assert find_cycle(dependencies(cyc.tasks)) is not None


def errors(text, tmp_path, **kw):
    return [
        (f.where, f.message)
        for f in validate_flow(flow_of(text), base_dir=tmp_path, **kw)
        if f.level == "error"
    ]


def test_validate_clean(tmp_path):
    assert errors(BASE, tmp_path) == []


def test_validate_catches_problems(tmp_path):
    text = """
flow: x
params: {inbox: in/}
vars: {n: 0}
tasks:
  - {name: a, type: set, var: inbox, value: 1}
  - {name: b, type: set, var: missing, expression: "@n + 1"}
  - {name: c, type: set, var: n, expression: "@nope > 1"}
  - {name: d, type: fail, message: "{ghost}", after: [{task: zz}]}
  - {name: e, type: job, job: nothere.yaml}
  - name: p
    type: parallel
    tasks:
      - {name: p1, type: wait, seconds: 0}
      - {name: p2, type: wait, seconds: 0, after: [p1]}
  - {name: m, type: mail, connection: files, to: a@contoso.com, subject: s}
  - {name: q, type: sql, connection: nosuch, query: SELECT 1}
  - name: l
    type: foreach
    over: {items: [1]}
    as: row
    tasks:
      - {name: uses, type: set, var: n, expression: "@row"}
  - {name: after_loop, type: fail, message: "{row}"}
"""
    errs = errors(text, tmp_path, connections={"files": "sftp"})
    text_of = "\n".join(f"{w}: {m}" for w, m in errs)
    assert "a: 'inbox' is a param" in text_of
    assert "b: no var 'missing'" in text_of
    assert "c:" in text_of and "nope" in text_of
    assert "d: after: no task 'zz'" in text_of
    assert "d: {ghost}" in text_of
    assert "e: job file nothere.yaml not found" in text_of
    assert "p/p2: tasks in a parallel group can't use after:" in text_of
    assert "m: data connection 'files' is sftp" in text_of
    assert "q: no data connection 'nosuch'" in text_of
    assert "after_loop: {row}" in text_of
    assert "l/uses" not in text_of


def test_validate_cycle_and_job_loading(tmp_path):
    (tmp_path / "broken.yaml").write_text("job: b\nsources: 5\n")
    text = """
flow: x
tasks:
  - {name: a, type: job, job: broken.yaml, after: [b]}
  - {name: b, type: wait, seconds: 0, after: [a]}
"""
    errs = errors(
        text,
        tmp_path,
        load_job=lambda p: __import__("d365tool.jobs", fromlist=["load_job"]).load_job(p),
    )
    assert any("precedence cycle" in m for _, m in errs)
    assert any("job file broken.yaml" in m for _, m in errs)


def test_environment_values():
    env = Environment.model_validate(
        {"profile": "uat", "params": {"a": 1, "b": 2}, "flows": {"x": {"b": 3}}}
    )
    assert env.values_for("x") == {"a": 1, "b": 3}
    assert env.values_for("y") == {"a": 1, "b": 2}
