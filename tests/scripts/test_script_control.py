"""Pause / stop / resume of script steps beyond Python rows mode: C# and VB.NET steps
continue where they stopped (host protocol 2), table-mode scripts and scripts busy on one
row are ended promptly and start over, with a note saying so."""

from __future__ import annotations

import sqlite3
import time

import pytest
from scriptfixtures import needs_dotnet

from d365tool.jobs.models import Step
from d365tool.jobs.script import BATCH, ScriptControl, ScriptPaused, ScriptStopped
from d365tool.jobs.steps import execute_step
from d365tool.scripts import csharp

N = 1800

CS = """
public override void PreExecute()
{
    base.PreExecute();
    System.IO.File.AppendAllText("pre.txt", "pre\\n");
}

public override void CreateNewOutputRows()
{
    Output1Buffer.AddRow();
    Output1Buffer.Id = -1;
    Output1Buffer.N = 0;
}

public override void Input0_ProcessInputRow(Input0Buffer Row)
{
    Row.N = (int)D365Compat.Host.CurrentRow;
    Output1Buffer.AddRow();
    Output1Buffer.Id = Row.Id * 1000;
    Output1Buffer.N = Row.N;
}
"""

VB = """
Public Overrides Sub PreExecute()
    MyBase.PreExecute()
    System.IO.File.AppendAllText("pre.txt", "pre" & vbLf)
End Sub

Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)
    Row.N = CInt(D365Compat.Host.CurrentRow)
End Sub
"""


def db(n: int = N) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.execute('CREATE TABLE people ("Id")')
    con.executemany("INSERT INTO people VALUES (?)", [(i,) for i in range(1, n + 1)])
    return con


def cs_step(**kw) -> Step:
    body = {
        "language": "csharp",
        "inputs": ["people"],
        "columns": ["Id", "N"],
        "column_types": {"Id": "int", "N": "int"},
        "extra_outputs": {"Output 1": ["Id", "N"]},
        "code": CS,
        **kw,
    }
    return Step.model_validate({"name": "out", "script": body})


def after(calls: int):
    seen = {"n": 0}

    def flag() -> bool:
        seen["n"] += 1
        return seen["n"] >= calls

    return flag


def later(seconds: float):
    at = time.monotonic() + seconds
    return lambda: time.monotonic() >= at


def side_table(con: sqlite3.Connection) -> str:
    return next(
        r[0]
        for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        if r[0] not in ("people", "out")
    )


@needs_dotnet
def test_host_says_protocol_2():
    assert csharp.host_protocol(csharp.host_command()) >= 2


@needs_dotnet
def test_csharp_pause_then_resume_continues(work):
    con = db()
    saved: list[dict] = []
    control = ScriptControl(pause=after(2), checkpoint=saved.append)
    with pytest.raises(ScriptPaused) as info:
        execute_step(con, cs_step(), {}, base_dir=work, script_control=control)
    pos = info.value.position
    assert pos is not None and saved == [pos]
    done = pos["input"]
    assert done in (BATCH, 2 * BATCH)
    side = side_table(con)
    assert pos["tables"] == {"out": done, side: done + 1}, "async rows of done rows flushed"
    assert con.execute('SELECT max("N") FROM "out"').fetchone()[0] == done

    counts = execute_step(
        con, cs_step(), {}, base_dir=work, script_control=ScriptControl(resume=pos)
    )
    assert counts == {"out": N, side: N + 1}
    got = con.execute('SELECT "Id", "N" FROM "out" ORDER BY rowid').fetchall()
    assert got == [(i, i) for i in range(1, N + 1)], "each row once; row numbers carry on"
    extra = con.execute(f'SELECT "Id", "N" FROM "{side}" ORDER BY rowid').fetchall()
    assert extra == [(-1, 0)] + [(i * 1000, i) for i in range(1, N + 1)], (
        "CreateNewOutputRows is not run again"
    )
    assert (work / "pre.txt").read_text(encoding="utf-8").split() == ["pre", "pre"], (
        "PreExecute runs again"
    )


@needs_dotnet
def test_vb_stop_saves_position_and_a_later_attempt_continues(work):
    con = db()
    step = cs_step(language="vb", code=VB, extra_outputs={})
    started = time.monotonic()
    with pytest.raises(ScriptStopped) as info:
        execute_step(con, step, {}, base_dir=work, script_control=ScriptControl(stop=after(1)))
    assert not isinstance(info.value, ScriptPaused)
    assert info.value.position == {"input": BATCH, "tables": {"out": BATCH}}
    assert time.monotonic() - started < 30
    counts = execute_step(
        con, step, {}, base_dir=work, script_control=ScriptControl(resume=info.value.position)
    )
    assert counts == {"out": N}
    got = con.execute('SELECT "Id", "N" FROM "out" ORDER BY rowid').fetchall()
    assert got == [(i, i) for i in range(1, N + 1)]


@needs_dotnet
def test_an_old_host_starts_over_and_says_why(work, monkeypatch):
    monkeypatch.setattr(csharp, "host_protocol", lambda cmd: 1)
    con = db()
    with pytest.raises(ScriptPaused) as info:
        execute_step(
            con, cs_step(), {}, base_dir=work, script_control=ScriptControl(pause=after(1))
        )
    assert info.value.position is None
    assert "too old" in info.value.note and "starts over" in info.value.note


@needs_dotnet
def test_stop_ends_a_csharp_script_stuck_on_a_row(work):
    con = db()
    code = (
        "public override void Input0_ProcessInputRow(Input0Buffer Row)\n"
        "{\n    if (Row.Id == 3) System.Threading.Thread.Sleep(120000);\n    Row.N = 1;\n}\n"
    )
    step = cs_step(code=code, extra_outputs={}, timeout=300)
    started = time.monotonic()
    with pytest.raises(ScriptStopped):
        execute_step(con, step, {}, base_dir=work, script_control=ScriptControl(stop=later(1)))
    assert time.monotonic() - started < 20


def py_step(code: str, **kw) -> Step:
    body = {"inputs": ["people"], "columns": ["Id", "N"], "code": code, "timeout": 300, **kw}
    return Step.model_validate({"name": "out", "script": body})


SLOW_TABLE = """
import time

def process(rows, ctx):
    time.sleep(120)
    return [{"Id": r["Id"], "N": 1} for r in rows]
"""


@pytest.mark.parametrize("what", ["stop", "pause"])
def test_table_mode_is_ended_promptly_and_starts_over(work, what):
    con = db(20)
    flag = later(1)
    control = ScriptControl(stop=flag) if what == "stop" else ScriptControl(pause=flag)
    started = time.monotonic()
    with pytest.raises(ScriptStopped) as info:
        execute_step(
            con, py_step(SLOW_TABLE, mode="table"), {}, base_dir=work, script_control=control
        )
    assert time.monotonic() - started < 15
    assert isinstance(info.value, ScriptPaused) == (what == "pause")
    assert info.value.position is None
    assert "table-mode" in info.value.note and "first row" in info.value.note


def test_stop_ends_a_python_script_stuck_on_a_row(work):
    # Wide rows fill the pipe, so the stop is seen while waiting to send more rows.
    con = sqlite3.connect(":memory:")
    con.execute('CREATE TABLE people ("Id", "Pad")')
    con.executemany("INSERT INTO people VALUES (?, ?)", [(i, "x" * 300) for i in range(3000)])
    code = (
        "import time\n\ndef process(row, ctx):\n"
        "    if ctx.row_number == 3:\n        time.sleep(120)\n"
        "    return {'Id': row['Id'], 'N': ctx.row_number}\n"
    )
    started = time.monotonic()
    with pytest.raises(ScriptStopped) as info:
        execute_step(
            con, py_step(code), {}, base_dir=work, script_control=ScriptControl(stop=later(1))
        )
    assert time.monotonic() - started < 20
    assert info.value.position is None and "last saved position" in info.value.note
