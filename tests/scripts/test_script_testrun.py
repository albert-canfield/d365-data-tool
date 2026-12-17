"""Test runs of a Python script: samples from a run database or a CSV, output and logs,
errors mapped to the script's lines, the timeout, and ctx file writes kept out of the
project."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest

from d365tool.jobs.transforms import ScriptStep
from d365tool.scripts import testrun


def run_db(logs: Path, job: str, run: int, tables: dict[str, tuple[list[str], list]]) -> Path:
    d = logs / job / str(run)
    d.mkdir(parents=True)
    db = d / "job.sqlite"
    con = sqlite3.connect(db)
    for name, (cols, rows) in tables.items():
        con.execute(f'CREATE TABLE "{name}" ({", ".join(chr(34) + c + chr(34) for c in cols)})')
        con.executemany(f'INSERT INTO "{name}" VALUES ({", ".join("?" for _ in cols)})', rows)
    con.commit()
    con.close()
    return db


PEOPLE = (["name", "age"], [(f"p{i}", i) for i in range(300)])


def spec(**kw) -> ScriptStep:
    return ScriptStep(**{"inputs": ["people"], "code": "x", **kw})


def test_latest_run_database_is_picked(tmp_path: Path):
    logs = tmp_path / "logs"
    assert testrun.latest_run_db(logs, "contoso-load") is None
    old = run_db(logs, "contoso-load", 3, {"people": PEOPLE})
    new = run_db(logs, "contoso-load", 12, {"people": PEOPLE})
    os.utime(old, (time.time() - 100, time.time() - 100))
    (logs / "contoso-load" / "13").mkdir()  # a run folder without a database
    assert testrun.latest_run_db(logs, "contoso-load") == new


def test_sample_from_the_run_database(tmp_path: Path):
    db = run_db(
        tmp_path / "logs",
        "contoso-load",
        7,
        {"people": PEOPLE, "accounts": (["id"], [(1,), (2,)])},
    )
    before = db.read_bytes()
    s = testrun.sample_from_run(db, ["people", "accounts", "missing"], 200)
    assert s.columns == ["name", "age"] and len(s.rows) == 200 and s.total == 300
    assert s.rows[0] == ["p0", 0]
    assert "run 7" in s.source and "200 of 300" in s.source
    assert s.tables["accounts"] == (["id"], [[1], [2]])
    assert s.notes == ["ctx.tables has no missing: not in run 7"]
    assert db.read_bytes() == before
    with pytest.raises(testrun.SampleError, match="has no table 'nope'"):
        testrun.sample_from_run(db, ["nope"], 10)


def test_sample_from_csv():
    s = testrun.sample_from_csv("\ufeffname;age\nann;1\n\nbob;2\ncid\n", 2, "rows.csv")
    assert s.columns == ["name", "age"]
    assert s.rows == [["ann", "1"], ["bob", "2"]] and s.total == 3
    assert s.source == "the first 2 of 3 rows of rows.csv"
    with pytest.raises(testrun.SampleError, match="empty"):
        testrun.sample_from_csv("  ")
    with pytest.raises(testrun.SampleError, match="same column"):
        testrun.sample_from_csv("a,A\n1,2\n")


def test_clamp_sample():
    assert testrun.clamp_sample("50") == 50
    assert testrun.clamp_sample("0") == 1
    assert testrun.clamp_sample(10**9) == testrun.MAX_SAMPLE
    assert testrun.clamp_sample("abc") == testrun.DEFAULT_SAMPLE


def test_run_on_a_run_database_sample(tmp_path: Path):
    db = run_db(tmp_path / "logs", "contoso-load", 1, {"people": PEOPLE, "ages": (["a"], [(1,)])})
    sample = testrun.sample_from_run(db, ["people", "ages"], 5)
    code = (
        "def setup(ctx):\n    ctx.log('lookup rows', len(ctx.tables['ages']))\n\n"
        "def process(row, ctx):\n"
        "    print('seen', row['name'])\n"
        "    if row['age'] % 2:\n        return None\n"
        "    return {'name': row['name'].upper(), 'double': row['age'] * 2, 'v': ctx.vars['v']}\n"
    )
    out = testrun.run_test(
        spec(inputs=["people", "ages"], columns=["name", "double", "v"]),
        code,
        sample,
        base_dir=tmp_path,
        vars={"v": "x"},
    )
    assert out.ok, out.error
    assert (out.rows_in, out.rows_out) == (5, 3)
    assert out.rows == [["P0", 0, "x"], ["P2", 4, "x"], ["P4", 8, "x"]]
    assert "lookup rows 1" in out.logs and "seen p0" in out.logs  # ctx.log and print()
    assert out.summary().startswith("5 row(s) in, 3 row(s) out")


def test_table_mode_and_output_limit(tmp_path: Path):
    sample = testrun.Sample(["n"], [[i] for i in range(10)], "rows")
    code = "def process(rows, ctx):\n    return [{'n': r['n']} for r in rows for _ in range(30)]\n"
    out = testrun.run_test(spec(mode="table"), code, sample, base_dir=tmp_path, show=50)
    assert out.ok and out.rows_out == 300 and len(out.rows) == 50


def test_errors_map_to_the_script_lines(tmp_path: Path):
    sample = testrun.sample_from_csv("name\nann\nboom\n")
    code = (
        "def check(v):\n"
        "    if v == 'boom':\n"
        "        raise ValueError('bad value ' + v)\n"
        "    return v\n\n"
        "def process(row, ctx):\n"
        "    return {'name': check(row['name'])}\n"
    )
    path = tmp_path / "scripts" / "rows.py"
    out = testrun.run_test(
        spec(), code, sample, base_dir=tmp_path, filename=str(path), shown="scripts/rows.py"
    )
    assert not out.ok and out.error == "ValueError: bad value boom" and out.error_row == 2
    assert [(f.line, f.where) for f in out.frames] == [(7, "process"), (3, "check")]
    assert out.error_line == 3 and out.frames[-1].text == "raise ValueError('bad value ' + v)"
    assert str(path) not in out.traceback and '"scripts/rows.py", line 3' in out.traceback
    assert "script_worker" not in out.traceback and "out(process" not in out.traceback


def test_syntax_error_maps_to_its_line(tmp_path: Path):
    out = testrun.run_test(
        spec(), "def process(row, ctx):\n    return row +\n", None, base_dir=tmp_path
    )
    assert not out.ok and "does not load" in out.error and out.error_line == 2


def test_timeout(tmp_path: Path):
    sample = testrun.sample_from_csv("name\nann\n")
    code = "import time\n\ndef process(row, ctx):\n    time.sleep(30)\n    return row\n"
    started = time.monotonic()
    out = testrun.run_test(spec(), code, sample, base_dir=tmp_path, timeout=1)
    assert not out.ok and out.timed_out and "timeout" in out.error
    assert time.monotonic() - started < 15


def test_ctx_file_writes_go_to_a_temporary_folder(tmp_path: Path):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "log.txt").write_text("existing\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere" / "abs.txt"
    sample = testrun.sample_from_csv("name\nann\nbob\n")
    code = (
        "def process(row, ctx):\n"
        "    ctx.write_file('out/' + row['name'] + '.txt', row['name'])\n"
        "    ctx.write_file('log.txt', row['name'] + '\\n', append=True)\n"
        f"    with ctx.open_file({str(elsewhere)!r}) as f:\n"
        "        f.write('x')\n"
        "    return {'name': ctx.read_file('out/' + row['name'] + '.txt'),\n"
        "            'log': ctx.read_file('log.txt')}\n"
    )
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    out = testrun.run_test(spec(columns=["name", "log"]), code, sample, base_dir=job_dir)
    assert out.ok, (out.error, out.traceback)
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before
    assert (job_dir / "log.txt").read_text() == "existing\n"
    assert out.rows == [["ann", "existing\nann\n"], ["bob", "existing\nann\nbob\n"]]
    names = dict(out.files)
    assert {"out/ann.txt", "out/bob.txt", "log.txt"} <= set(names)
    assert any(n.startswith("_abs/") and n.endswith("elsewhere/abs.txt") for n in names)
    assert sum("written to a temporary folder" in ln for ln in out.logs) == 4


def test_c_sharp_is_not_test_run(tmp_path: Path):
    with pytest.raises(testrun.SampleError, match="Python"):
        testrun.run_test(spec(language="csharp"), "x", None, base_dir=tmp_path)
