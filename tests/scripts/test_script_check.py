"""Checking script code without running it: syntax, process() and the hooks, columns."""

from __future__ import annotations

import pytest
from scriptfixtures import needs_dotnet

from d365tool.scripts import csharp
from d365tool.scripts.check import check_code, check_python


def msgs(res):
    return [(d.severity, d.line, d.message) for d in res.diagnostics]


def test_syntax_error_has_line_and_column():
    res = check_python("def process(row, ctx):\n    return row +\n")
    assert res.syntax and not res.ok
    d = res.diagnostics[0]
    assert (d.severity, d.line, d.id) == ("error", 2, "SyntaxError") and d.column > 1


def test_a_good_rows_script_has_no_findings():
    code = (
        "def setup(ctx):\n    ctx.vars['n'] = 0\n\n"
        "def process(row, ctx):\n    return row\n\n"
        "def finish(ctx):\n    return None\n"
    )
    assert check_python(code).diagnostics == []


def test_process_is_required():
    res = check_python("def handle(row, ctx):\n    return row\n", mode="table")
    assert msgs(res) == [
        ("error", 1, "the script must define a top-level function process(rows, ctx)")
    ]


@pytest.mark.parametrize(
    ("sig", "ok"),
    [
        ("row, ctx", True),
        ("row, ctx=None", True),
        ("row, ctx, extra=1", True),
        ("*args", True),
        ("row", False),
        ("row, ctx, extra", False),
        ("row, ctx, *, flag", False),
    ],
)
def test_process_signature(sig: str, ok: bool):
    res = check_python(f"def process({sig}):\n    return None\n")
    assert res.ok is ok
    if not ok:
        assert "process should take 2 arguments: process(row, ctx) in rows mode" in msgs(res)[0][2]


def test_signature_message_follows_the_mode():
    res = check_python("def process(rows):\n    return rows\n", mode="table")
    assert "process(rows, ctx) in table mode" in res.diagnostics[0].message


def test_mode_mismatch_is_a_warning():
    res = check_python("def process(rows, ctx):\n    return rows\n", mode="rows")
    assert res.ok and [d.severity for d in res.diagnostics] == ["warning"]
    assert "looks like table mode" in res.diagnostics[0].message
    res = check_python("def process(row, ctx):\n    return row\n", mode="table")
    assert res.ok and "looks like rows mode" in res.diagnostics[0].message


def test_hooks_take_ctx_only():
    code = (
        "def setup(ctx, more):\n    pass\n"
        "def create_rows():\n    pass\n"
        "async def finish(ctx):\n    pass\n"
        "def process(row, ctx):\n    return row\n"
    )
    res = check_python(code)
    assert msgs(res) == [
        ("error", 1, "setup should take 1 argument: setup(ctx)"),
        ("error", 3, "create_rows should take 1 argument: create_rows(ctx)"),
        ("error", 5, "finish can't be async (async def)"),
    ]


def test_columns_from_returned_dict_literals():
    code = (
        "def process(row, ctx):\n"
        "    if row['x']:\n"
        "        return {'id': 1, 'Name': 'a', 'extra': 2}\n"
        "    return [{'id': 2, 'name': 'b'}]\n"
    )
    res = check_python(code, columns=["id", "name", "email"])
    assert msgs(res) == [
        ("warning", 3, "extra is not in the step's columns, so the value is dropped"),
        ("warning", 1, "column email is declared but no returned row sets it (always empty)"),
    ]


def test_columns_not_checked_when_rows_are_not_literals():
    code = "def process(row, ctx):\n    row['email'] = 'x'\n    return row\n"
    assert check_python(code, columns=["id", "email"]).diagnostics == []
    code = "def process(row, ctx):\n    return {'id': 1}\n\ndef finish(ctx):\n    return ctx.rows\n"
    assert check_python(code, columns=["id", "email"]).diagnostics == []


def test_columns_from_emit_and_generators():
    code = (
        "def process(rows, ctx):\n"
        "    ctx.emit({'id': 1, 'bad': 0})\n"
        "    ctx.emit({'other': 1}, 'errors')\n"
        "    yield {'id': 2}\n"
    )
    res = check_python(code, mode="table", columns=["id"])
    assert msgs(res) == [
        ("warning", 2, "bad is not in the step's columns, so the value is dropped")
    ]


def test_empty_script():
    assert msgs(check_code("  \n")) == [("error", 1, "the script is empty")]


def test_csharp_without_dotnet_says_it_cannot_be_compiled(monkeypatch):
    def missing(*a, **k):
        raise csharp.DotnetMissing(".NET 8 or later is not installed")

    monkeypatch.setattr(csharp, "compile_request", missing)
    res = check_code("public void X() {}", "csharp")
    assert not res.compiled and res.ok
    assert res.note == "Can't be compiled here: .NET 8 or later is not installed"
    res = check_code("x", "vb", compiler=missing)
    assert not res.compiled and "Can't be compiled here" in res.note


def test_csharp_uses_the_given_compiler():
    seen = []

    def compiler(code: str) -> csharp.CompileResult:
        seen.append(code)
        d = csharp.Diagnostic(None, 3, 5, 3, 9, "CS1061", "error", "no such member")
        return csharp.CompileResult(False, [d])

    res = check_code("code", "csharp", compiler=compiler)
    assert seen == ["code"] and res.compiled and not res.ok
    assert msgs(res) == [("error", 3, "no such member")]


@needs_dotnet
def test_csharp_compiles_with_dotnet():
    bad = check_code("public override void PreExecute() { nope(); }", "csharp")
    assert bad.compiled and not bad.ok
