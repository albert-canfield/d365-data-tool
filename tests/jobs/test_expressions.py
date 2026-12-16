"""The job expression language: valid forms, errors, and injection attempts."""

from __future__ import annotations

import pytest

from d365tool.jobs.expressions import (
    FUNCTION_DOCS,
    Untranslatable,
    compile_expression,
    expression_vars,
)
from d365tool.jobs.sqlfuncs import connect

COLS = ["first", "last", "amount", "city", "created", "Order Id"]


def c(text: str, vars: set[str] | None = None) -> str:
    return compile_expression(text, COLS, vars if vars is not None else {"limit"})[0]


@pytest.mark.parametrize(
    ("expr", "sql"),
    [
        ("[first] + ' ' + [last]", '"first" || \' \' || "last"'),
        ('"say \\"hi\\""', "'say \"hi\"'"),
        (
            "NOT amount > 1 OR !ISNULL(city)",
            'NOT (as_number("amount") > 1) OR NOT ("city" IS NULL)',
        ),
        ("'it''s'", "'it''s'"),
        ("UPPER(TRIM(city))", 'upper(trim("city"))'),
        ("LEFT(city, 3)", 'substr("city", 1, 3)'),
        ("RIGHT(city, 2)", 'substr("city", -2)'),
        ("SUBSTRING(city, 2, 3)", 'substr("city", 2, 3)'),
        ("REPLACE(city, 'a', 'b')", "replace(\"city\", 'a', 'b')"),
        ("LEN(city)", 'length("city")'),
        ("ROUND(amount, 2)", 'round("amount", 2)'),
        ("ABS(amount)", 'abs("amount")'),
        ("ISNULL(city)", '"city" IS NULL'),
        ("ISNULL(city, 'none')", "ifnull(\"city\", 'none')"),
        ("COALESCE(city, last, 'x')", 'coalesce("city", "last", \'x\')'),
        (
            "IIF(amount > 10, 'hi', 'lo')",
            "CASE WHEN as_number(\"amount\") > 10 THEN 'hi' ELSE 'lo' END",
        ),
        (
            "amount > 10 ? 'hi' : 'lo'",
            "CASE WHEN as_number(\"amount\") > 10 THEN 'hi' ELSE 'lo' END",
        ),
        ("CONCAT(first, ' ', last)", "coalesce(\"first\", '') || ' ' || coalesce(\"last\", '')"),
        (
            "amount = 1 AND NOT city <> 'Oslo'",
            'as_number("amount") = 1 AND NOT ("city" <> \'Oslo\')',
        ),
        ("amount == 1 || amount == 2", 'as_number("amount") IN (1, 2)'),
        ("city = NULL", '"city" IS NULL'),
        ("city != NULL", 'NOT ("city" IS NULL)'),
        ("amount >= @limit", '"amount" >= :limit'),
        ("amount >= @[User::limit]", '"amount" >= :limit'),
        ("YEAR(created)", "CAST(strftime('%Y', \"created\") AS INTEGER)"),
        ('DATEADD("month", 1, created)', "datetime(\"created\", 1 || ' months')"),
        ('DATEDIFF("day", created, TODAY())', None),
        ("CONTAINS(city, 'sl')", "instr(\"city\", 'sl') > 0"),
        ("STARTSWITH(city, 'Os')", "substr(\"city\", 1, length('Os')) = 'Os'"),
        ("(DT_I4)amount", 'CAST("amount" AS INTEGER)'),
        ("TO_REAL(amount) + 1", 'CAST("amount" AS REAL) + 1'),
        ("[Order Id] * 2", '"Order Id" * 2'),
        ("CITY", '"city"'),
    ],
)
def test_valid(expr, sql):
    got = c(expr)
    if sql is not None:
        assert got == sql


@pytest.mark.parametrize(
    ("expr", "message"),
    [
        ("", "empty expression"),
        ("nosuch + 1", "unknown column [nosuch]"),
        ("EVAL(city)", "function EVAL is not supported"),
        ("city; DROP TABLE x", "unexpected character ';'"),
        ("city) OR (1", "unexpected ')'"),
        ("'unterminated", "unterminated string literal"),
        ("first + last", "use CONCAT"),
        ("@nope", "unknown variable @nope"),
        ("#{Package\\x}", "unexpected '#'"),
        ("LEFT(city)", "LEFT expects 2 argument(s)"),
        ("city é", "unexpected character"),
        ("`city`", "unexpected character"),
    ],
)
def test_invalid(expr, message):
    with pytest.raises(
        Untranslatable, match=message.replace("[", "\\[").replace("(", "\\(").replace(")", "\\)")
    ):
        c(expr)


@pytest.mark.parametrize(
    "attack",
    [
        "'x'); DROP TABLE t; --",
        "city' OR '1'='1",
        '"a" || (SELECT name FROM sqlite_master)',
        "city -- comment",
        "LOAD_EXTENSION('evil')",
        "city /* x */",
        "[city]]; DROP TABLE t; --]",
    ],
)
def test_injection_attempts_are_rejected_or_harmless(attack):
    con = connect()
    con.execute('CREATE TABLE t ("first","last","amount","city","created","Order Id")')
    con.execute("INSERT INTO t VALUES ('a', 'b', 1, 'Oslo', '2024-01-01', 7)")
    try:
        sql = c(attack)
    except Untranslatable:
        return
    # Whatever compiled is one value expression: it runs as a column and changes nothing.
    con.execute(f"SELECT {sql} FROM t", {"limit": 1}).fetchall()
    assert con.execute("SELECT count(*) FROM t").fetchone()[0] == 1
    assert "sqlite_master" not in sql.replace("'", "")


def test_strings_are_escaped():
    sql = c("'O''Brien; DROP TABLE t'")
    con = connect()
    assert con.execute(f"SELECT {sql}").fetchone()[0] == "O'Brien; DROP TABLE t"


def test_unknown_columns_allowed_when_unknown():
    assert compile_expression("anything + 1", None, None)[0] == '"anything" + 1'


def test_vars_used_and_docs():
    assert expression_vars(c("amount > @limit AND city = ':notavar'")) == {"limit"}
    names = {n for n, _, _ in FUNCTION_DOCS}
    for fn in ("UPPER", "LOWER", "TRIM", "LEFT", "RIGHT", "SUBSTRING", "REPLACE", "LEN", "ROUND"):
        assert fn in names
    assert {"ABS", "ISNULL", "COALESCE", "IIF", "DATEADD", "CONCAT"} <= names


def test_functions_run_in_sqlite():
    con = connect()
    con.execute('CREATE TABLE t ("first","last","amount","city","created","Order Id")')
    con.execute("INSERT INTO t VALUES (' ann ', NULL, 12.345, 'Oslo', '2024-01-31', 7)")
    exprs = {
        "TRIM(first)": "ann",
        "CONCAT(TRIM(first), last, '!')": "ann!",
        "ROUND(amount, 1)": 12.3,
        "FINDSTRING(city, 's', 1)": 2,
        'DATEADD("day", 1, created)': "2024-02-01 00:00:00",
        "IIF(ISNULL(last), 'none', last)": "none",
        "TOKEN('a,b,c', ',', 2)": "b",
    }
    for e, want in exprs.items():
        assert con.execute(f"SELECT {c(e)} FROM t").fetchone()[0] == want, e


def test_comparisons_with_numbers_are_numeric_for_untyped_columns():
    # Text from files: '7' would otherwise sort after every number in SQLite.
    con = connect()
    con.execute('CREATE TABLE t ("name", "amount")')
    con.executemany(
        "INSERT INTO t VALUES (?, ?)",
        [("A", "10"), ("B", "25"), ("C", "7"), ("D", "007"), ("E", "n/a"), ("F", None)],
    )
    sql, _ = compile_expression("amount >= 10", ["name", "amount"], set())
    assert sql == 'as_number("amount") >= 10'
    assert [r[0] for r in con.execute(f"SELECT name FROM t WHERE {sql}")] == ["A", "B", "E"]
    sql, _ = compile_expression("amount = 7", ["name", "amount"], set())
    assert [r[0] for r in con.execute(f"SELECT name FROM t WHERE {sql}")] == ["C", "D"]
    # The data itself is untouched: ids like 007 stay text.
    assert con.execute("SELECT amount FROM t WHERE name = 'D'").fetchone()[0] == "007"


def test_numeric_vars_and_typed_columns():
    assert compile_expression("amount >= @lo", ["amount"], {"lo": 5})[0] == (
        'as_number("amount") >= :lo'
    )
    assert compile_expression("amount >= @lo", ["amount"], {"lo": "x"})[0] == '"amount" >= :lo'
    assert compile_expression("amount >= 5", ["amount"], None, {"amount": "num"})[0] == (
        '"amount" >= 5'
    )
    # Text compared with text stays a text comparison; NULL tests are untouched.
    assert compile_expression("city = 'Oslo'", ["city"])[0] == "\"city\" = 'Oslo'"
    assert compile_expression("amount = NULL", ["amount"])[0] == '"amount" IS NULL'
