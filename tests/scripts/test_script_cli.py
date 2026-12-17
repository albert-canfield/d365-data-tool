"""`d365 script check JOB [STEP]` and `d365 script test JOB STEP`."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from d365tool.cli import app as cli_app

JOB = """job: contoso-load
sources:
  people: {type: csv, path: people.csv}
steps:
  - name: shape
    script:
      inputs: [people]
      columns: [name, age]
      file: scripts/shape.py
  - name: broken
    script:
      inputs: [people]
      code: |
        def process(row):
            return row
destinations:
  - {type: csv, from: shape, path: out.csv}
"""
SHAPE = (
    "def process(row, ctx):\n"
    "    ctx.write_file('trace.txt', row['name'])\n"
    "    if row['name'] == 'boom':\n"
    "        raise ValueError('bad row')\n"
    "    return {'name': row['name'].upper(), 'age': row['age'], 'extra': 1}\n"
)


@pytest.fixture
def job(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "shape.py").write_text(SHAPE, encoding="utf-8")
    p = tmp_path / "job.yaml"
    p.write_text(JOB, encoding="utf-8")
    return p


def invoke(*args: str):
    return CliRunner().invoke(cli_app, ["script", *args])


def test_check_all_steps(job: Path):
    r = invoke("check", str(job))
    assert r.exit_code == 1, r.output
    out = " ".join(r.output.split())
    assert "warning shape (scripts/shape.py) line 5:1: extra is not in the step's columns" in out
    assert "error broken line 1:1: process should take 2 arguments" in out


def test_check_one_step(job: Path):
    r = invoke("check", str(job), "shape")
    assert r.exit_code == 0, r.output
    assert "broken" not in r.output
    r = invoke("check", str(job), "nope")
    assert r.exit_code != 0 and "no script step named nope" in r.output


def run_db(root: Path, run: int, rows: list[tuple]) -> None:
    d = root / "logs" / "contoso-load" / str(run)
    d.mkdir(parents=True)
    con = sqlite3.connect(d / "job.sqlite")
    con.execute('CREATE TABLE people ("name", "age")')
    con.executemany("INSERT INTO people VALUES (?, ?)", rows)
    con.commit()
    con.close()


def test_test_on_the_latest_run(job: Path):
    run_db(job.parent, 3, [(f"p{i}", i) for i in range(50)])
    r = invoke("test", str(job), "shape", "--sample", "5", "--rows", "2")
    assert r.exit_code == 0, r.output
    assert "first 5 of 50 rows of 'people' from run 3" in r.output
    assert "P0" in r.output and "P1" in r.output and "P2" not in r.output
    assert "3 more row(s) not shown" in r.output
    assert "5 row(s) in, 5 row(s) out" in r.output
    assert "trace.txt" in r.output and not (job.parent / "trace.txt").exists()


def test_test_without_a_run(job: Path):
    r = invoke("test", str(job), "shape")
    assert r.exit_code != 0 and "do a dry run first" in r.output


def test_test_on_a_csv_with_an_error(job: Path, tmp_path: Path):
    csv = tmp_path / "rows.csv"
    csv.write_text("name,age\nann,1\nboom,2\n", encoding="utf-8")
    r = invoke("test", str(job), "shape", "--input", str(csv))
    assert r.exit_code == 1
    assert "failed (row 2): ValueError: bad row" in r.output
    assert "line 4 in process: raise ValueError('bad row')" in r.output
    assert "ANN" in r.output


def test_test_timeout(job: Path, tmp_path: Path):
    (job.parent / "scripts" / "shape.py").write_text(
        "import time\ndef process(row, ctx):\n    time.sleep(20)\n", encoding="utf-8"
    )
    csv = tmp_path / "rows.csv"
    csv.write_text("name,age\nann,1\n", encoding="utf-8")
    r = invoke("test", str(job), "shape", "--input", str(csv), "--timeout", "1")
    assert r.exit_code == 1 and "timeout" in r.output


def test_dotnet_check_still_works_without_a_job(monkeypatch):
    from d365tool.scripts import csharp

    monkeypatch.setattr(csharp, "find_dotnet", lambda refresh=False: None)
    r = invoke("check")
    assert r.exit_code == 1 and ".NET" in r.output
