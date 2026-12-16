"""Python script helpers used by converted C# code: setup/finish, ctx.write_file / open_file
with path mapping, ctx.add_row / emit to other outputs, ctx.error, vars written back."""

from __future__ import annotations

import sqlite3

import pytest

from d365tool.jobs.models import Step
from d365tool.jobs.steps import StepError, execute_step

CODE = r"""
counts = {}


def setup(ctx):
    ctx.log("starting")


def process(row, ctx):
    counts[row["g"]] = counts.get(row["g"], 0) + 1
    if row["v"] < 0:
        bad = ctx.add_row("Errors")
        bad["msg"] = f"negative {row['v']}"
        return None
    return row


def finish(ctx):
    lines = "".join(f"{k},{n}\n" for k, n in sorted(counts.items()))
    ctx.write_file("C:\\Data\\out\\groups.csv", lines)
    with ctx.open_file("C:\\Data\\out\\log.txt", "a") as f:
        f.write("done\n")
    ctx.vars["groups"] = len(counts)
    return [{"g": "total", "v": sum(counts.values())}]
"""


def test_setup_finish_files_outputs_and_vars(tmp_path):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (g, v)")
    con.executemany("INSERT INTO t VALUES (?, ?)", [("a", 1), ("b", -1), ("a", 2)])
    step = Step.model_validate(
        {
            "name": "s",
            "script": {
                "inputs": ["t"],
                "code": CODE,
                "path_map": {"C:\\Data\\": "./data"},
                "extra_outputs": {"Errors": ["msg"]},
            },
        }
    )
    params = {"groups": 0}
    logs: list[str] = []
    counts = execute_step(con, step, params, base_dir=tmp_path, log=logs.append)
    assert counts == {"s": 3, "s__errors": 1}
    assert con.execute("SELECT * FROM s").fetchall() == [("a", 1), ("a", 2), ("total", 3)]
    assert con.execute("SELECT * FROM s__errors").fetchall() == [("negative -1",)]
    assert (tmp_path / "data" / "out" / "groups.csv").read_text() == "a,2\nb,1\n"
    assert (tmp_path / "data" / "out" / "log.txt").read_text() == "done\n"
    assert params["groups"] == 2
    assert any("starting" in m for m in logs)


def test_ctx_error_fails_the_step_at_the_end(tmp_path):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (v)")
    con.executemany("INSERT INTO t VALUES (?)", [(1,), (2,)])
    step = Step.model_validate(
        {
            "name": "s",
            "script": {
                "inputs": ["t"],
                "code": "def process(row, ctx):\n    if row['v'] == 2:\n        ctx.error('two')\n"
                "    return row\n",
            },
        }
    )
    with pytest.raises(StepError, match="reported 1 error"):
        execute_step(con, step, {}, base_dir=tmp_path)
