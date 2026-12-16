"""Script steps: Python code run in a separate process over JSON lines."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from d365tool.jobs.models import Step
from d365tool.jobs.script import ScriptError, check_script, worker_command
from d365tool.jobs.sqlfuncs import connect
from d365tool.jobs.steps import StepError, execute_step
from d365tool.jobs.transforms import ScriptStep


def db():
    con = connect()
    con.execute('CREATE TABLE people ("id", "name", "city")')
    con.executemany(
        "INSERT INTO people VALUES (?, ?, ?)",
        [(1, "Ann", "Oslo"), (2, "Bob", None), (3, "Cy", "Rome")],
    )
    con.execute('CREATE TABLE cities ("city", "country")')
    con.executemany("INSERT INTO cities VALUES (?, ?)", [("Oslo", "NO"), ("Rome", "IT")])
    return con


def script_step(**kw) -> Step:
    return Step.model_validate({"name": "out", "script": {"inputs": ["people"], **kw}})


def run(con, s, tmp_path, params=None, log=None):
    return execute_step(con, s, params or {}, base_dir=tmp_path, log=log)


def rows(con, t="out"):
    return con.execute(f'SELECT * FROM "{t}" ORDER BY rowid').fetchall()


def test_rows_mode_with_vars_tables_and_log(tmp_path):
    con = db()
    logs: list[str] = []
    s = script_step(
        inputs=["people", "cities"],
        columns=["id", "name", "country", "tag"],
        code=(
            "COUNTRY = None\n"
            "def process(row, ctx):\n"
            "    global COUNTRY\n"
            "    if COUNTRY is None:\n"
            "        COUNTRY = {r['city']: r['country'] for r in ctx.tables['cities']}\n"
            "    if row['city'] is None:\n"
            "        ctx.log('no city for', row['id'])\n"
            "        return None\n"
            "    row['country'] = COUNTRY.get(row['city'])\n"
            "    row['tag'] = ctx.vars['prefix'] + row['name'].upper()\n"
            "    print('seen', row['id'])\n"
            "    return [row, {**row, 'id': row['id'] * 10}]\n"
        ),
    )
    counts = run(con, s, tmp_path, {"prefix": "c-"}, logs.append)
    assert counts == {"out": 4}
    assert rows(con) == [
        (1, "Ann", "NO", "c-ANN"),
        (10, "Ann", "NO", "c-ANN"),
        (3, "Cy", "IT", "c-CY"),
        (30, "Cy", "IT", "c-CY"),
    ]
    assert "step out: no city for 2" in logs and "step out: seen 1" in logs


def test_table_mode_and_values(tmp_path):
    con = db()
    s = script_step(
        mode="table",
        columns=["n", "names", "blob", "when"],
        code=(
            "import datetime\n"
            "def process(rows, ctx):\n"
            "    return [{'n': len(rows), 'names': [r['name'] for r in rows],\n"
            "             'blob': b'hi', 'when': datetime.date(2024, 1, 2)}]\n"
        ),
    )
    run(con, s, tmp_path)
    assert rows(con) == [(3, '["Ann", "Bob", "Cy"]', "aGk=", "2024-01-02")]


def test_default_columns_and_file(tmp_path):
    (tmp_path / "upper.py").write_text(
        "def process(row, ctx):\n    row['name'] = row['name'].upper()\n    return row\n",
        encoding="utf-8",
    )
    con = db()
    s = script_step(file="upper.py")
    run(con, s, tmp_path)
    assert rows(con) == [(1, "ANN", "Oslo"), (2, "BOB", None), (3, "CY", "Rome")]


def test_error_reports_row_and_traceback(tmp_path):
    con = db()
    s = script_step(
        code=(
            "def process(row, ctx):\n"
            "    if row['id'] == 2:\n"
            "        raise ValueError('bad row')\n"
            "    return row\n"
        )
    )
    with pytest.raises(StepError) as e:
        run(con, s, tmp_path)
    msg = str(e.value)
    assert msg.startswith("row 2: ValueError: bad row")
    assert "line 3, in process" in msg and "script_worker" not in msg


def test_skip_errors(tmp_path):
    con = db()
    logs: list[str] = []
    s = script_step(
        on_error="skip",
        code=(
            "def process(row, ctx):\n"
            "    return {'id': row['id'], 'name': row['name'], 'city': row['city'].upper()}\n"
        ),
    )
    run(con, s, tmp_path, log=logs.append)
    assert [r[0] for r in rows(con)] == [1, 3]
    assert any("row 2 skipped: AttributeError" in m for m in logs)


def test_bad_return_and_load_errors(tmp_path):
    con = db()
    with pytest.raises(StepError, match="returned a int"):
        run(con, script_step(code="def process(row, ctx):\n    return 5\n"), tmp_path)
    with pytest.raises(StepError, match="does not load: ZeroDivisionError"):
        run(con, script_step(code="1/0\ndef process(row, ctx):\n    return row\n"), tmp_path)
    with pytest.raises(StepError, match="must define a function process"):
        run(con, script_step(code="x = 1\n"), tmp_path)
    with pytest.raises(StepError, match="can't read missing.py"):
        run(con, script_step(file="missing.py"), tmp_path)


def test_timeout(tmp_path):
    con = db()
    s = script_step(
        timeout=0.5,
        code="import time\ndef process(row, ctx):\n    time.sleep(30)\n    return row\n",
    )
    with pytest.raises(StepError, match="timeout"):
        run(con, s, tmp_path)


def test_streams_many_rows(tmp_path):
    con = connect()
    con.execute('CREATE TABLE people ("id", "name", "city")')
    con.executemany("INSERT INTO people VALUES (?, 'x', 'y')", [(i,) for i in range(5000)])
    s = script_step(
        columns=["id"], code="def process(row, ctx):\n    return {'id': row['id'] * 2}\n"
    )
    assert run(con, s, tmp_path) == {"out": 5000}
    assert con.execute("SELECT sum(id) FROM out").fetchone()[0] == 2 * sum(range(5000))


def test_check_only_does_not_run(tmp_path):
    con = db()
    marker = tmp_path / "ran.txt"
    s = script_step(
        columns=["id"],
        code=f"open({str(marker)!r}, 'w').write('x')\ndef process(row, ctx):\n    return row\n",
    )
    execute_step(con, s, {}, base_dir=tmp_path, run_scripts=False)
    assert not marker.exists()
    assert [c[0] for c in con.execute("SELECT * FROM out").description] == ["id"]
    bad = ScriptStep(inputs=["people"], code="def process(row):\n    return row\n")
    assert check_script(bad, tmp_path) == ["process should take 2 arguments (row, ctx)"]
    assert check_script(ScriptStep(inputs=["p"], code="def process(:"), tmp_path)[0].startswith(
        "syntax error on line 1"
    )


def test_model_rules_and_command(monkeypatch):
    with pytest.raises(ValidationError, match="exactly one of code or file"):
        ScriptStep(inputs=["a"], code="x", file="y.py")
    with pytest.raises(ValidationError, match="at least one input"):
        ScriptStep(inputs=[], code="x")
    assert worker_command()[:2] == [sys.executable, "-I"]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert worker_command() == [sys.executable, "--d365-script-worker"]
    assert str(ScriptError("boom", 3, "tb")) == "row 3: boom\ntb"
    assert Path(__file__).exists()
