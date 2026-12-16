"""Finding .NET and the script host; the guided message when .NET is missing (no .NET needed)."""

from __future__ import annotations

import sqlite3

import pytest

from d365tool.jobs.models import Step
from d365tool.jobs.steps import StepError, execute_step
from d365tool.scripts import csharp


@pytest.fixture
def no_dotnet(monkeypatch):
    monkeypatch.setattr(csharp, "_candidates", lambda: [])
    csharp._cache.clear()
    yield
    csharp._cache.clear()


def test_missing_runtime_message(no_dotnet):
    with pytest.raises(csharp.DotnetMissing) as e:
        csharp.require_dotnet()
    msg = str(e.value)
    assert "runtime 8 or later" in msg and "https://dotnet.microsoft.com/download/dotnet" in msg
    assert "'.NET Runtime'" in msg


def test_old_runtime_is_named(monkeypatch, tmp_path):
    fake = tmp_path / "dotnet"
    fake.write_text("")
    monkeypatch.setattr(csharp, "_candidates", lambda: [fake])
    monkeypatch.setattr(
        csharp, "_versions", lambda p, what: [(6, 0, 36)] if what == "--list-runtimes" else []
    )
    csharp._cache.clear()
    try:
        with pytest.raises(csharp.DotnetMissing, match=r"found 6\.0\.36"):
            csharp.require_dotnet()
    finally:
        csharp._cache.clear()


def test_csharp_step_without_dotnet_fails_with_guidance(no_dotnet, tmp_path):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (a)")
    step = Step.model_validate(
        {"name": "s", "script": {"language": "csharp", "code": "int x = 1;", "inputs": ["t"]}}
    )
    with pytest.raises(StepError, match="need the .NET runtime"):
        execute_step(con, step, {}, base_dir=tmp_path)


def test_offline_check_does_not_need_dotnet(no_dotnet, tmp_path):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (a, b)")
    step = Step.model_validate(
        {
            "name": "s",
            "script": {
                "language": "vb",
                "code": "' VB",
                "inputs": [],
                "output": "async",
                "columns": ["x"],
                "extra_outputs": {"Bad Rows": ["y"]},
            },
        }
    )
    assert execute_step(con, step, {}, base_dir=tmp_path, run_scripts=False) == {
        "s": 0,
        "s__bad_rows": 0,
    }


def test_existing_python_yaml_still_valid():
    step = Step.model_validate(
        {"name": "s", "script": {"inputs": ["t"], "code": "def process(row, ctx):\n    return row"}}
    )
    assert step.script.language == "python"
    with pytest.raises(ValueError, match="at least one input"):
        Step.model_validate({"name": "s", "script": {"code": "x"}})
