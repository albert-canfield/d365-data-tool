"""Decimal-safe rounding and price functions, in SQL steps and job expressions."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from d365tool.jobs import rounding as rd
from d365tool.jobs.expressions import Untranslatable, compile_expression
from d365tool.jobs.models import Step
from d365tool.jobs.sqlfuncs import connect, error_text
from d365tool.jobs.steps import StepError, execute_step


def sql(expr: str):
    con = connect()
    return con.execute(f"SELECT {expr}").fetchone()[0]


def expr(text: str):
    con = connect()
    compiled, _ = compile_expression(text, [], set())
    return con.execute(f"SELECT {compiled}").fetchone()[0]


def both(text: str):
    """The same call as SQL and as an expression must agree."""
    a, b = sql(text), expr(text)
    assert a == b and type(a) is type(b), (text, a, b)
    return a


# (call, expected) for every mode, both signs, and several steps.
CASES = [
    # Rounding up must not see float noise: 2.00 + 5% is 2.10 and 1.10 + 10% is 1.21
    # (1.1 * 1.1 is 1.2100000000000002 in floating point; naively rounded up, 1.22).
    ("ROUND_UP(2.00 * 1.05, 0.01)", 2.1),
    ("ROUND_UP(1.10 * 1.1, 0.01)", 1.21),
    ("ADD_PCT(1.10, 10, 'up')", 1.21),
    ("ROUND_UP(210.00000000000003, 1)", 210),
    ("ROUND_UP(2.00 * 1.05 * 100, 1)", 210),
    ("ROUND_UP(1.1 * 1.1, 0.01)", 1.21),
    ("ROUND_UP(0.1 + 0.2, 0.1)", 0.3),
    ("ADD_PCT(2.00, 5, 'up')", 2.1),
    ("ADD_PCT(2.00, 5)", 2.1),
    # half_up: halves away from zero.
    ("ROUND_HALF_UP(1.175)", 1.18),
    ("ROUND_HALF_UP(1.175, 0.01)", 1.18),
    ("ROUND_HALF_UP(-1.175)", -1.18),
    ("ROUND_HALF_UP(1.174)", 1.17),
    ("ROUND_HALF_UP(2.675)", 2.68),
    ("ROUND_HALF_UP(1.025, 0.05)", 1.05),
    ("ROUND_HALF_UP(1.024, 0.05)", 1.0),
    ("ROUND_HALF_UP(2.35, 0.10)", 2.4),
    ("ROUND_HALF_UP(-2.35, 0.1)", -2.4),
    ("ROUND_HALF_UP(1234.5, 1)", 1235),
    ("ROUND_HALF_UP(1.0025, 0.005)", 1.005),
    ("ROUND_HALF_UP(1249, 5)", 1250),
    # half_even: halves to the even multiple.
    ("ROUND_HALF_EVEN(1.165)", 1.16),
    ("ROUND_HALF_EVEN(1.175)", 1.18),
    ("ROUND_HALF_EVEN(-1.165)", -1.16),
    ("ROUND_HALF_EVEN(2.5, 1)", 2),
    ("ROUND_HALF_EVEN(3.5, 1)", 4),
    ("ROUND_HALF_EVEN(1.025, 0.05)", 1.0),
    ("ROUND_HALF_EVEN(1.075, 0.05)", 1.1),
    ("ROUND_HALF_EVEN(0.25, 0.10)", 0.2),
    # half_down: halves toward zero.
    ("ROUND_HALF_DOWN(1.175)", 1.17),
    ("ROUND_HALF_DOWN(-1.175)", -1.17),
    ("ROUND_HALF_DOWN(1.176)", 1.18),
    ("ROUND_HALF_DOWN(2.5, 1)", 2),
    # up: toward +infinity; down: toward -infinity.
    ("ROUND_UP(1.171)", 1.18),
    ("ROUND_UP(-1.179)", -1.17),
    ("ROUND_UP(1.17)", 1.17),
    ("ROUND_UP(1.01, 0.05)", 1.05),
    ("ROUND_UP(1.01, 0.10)", 1.1),
    ("ROUND_UP(1.01, 1)", 2),
    ("ROUND_UP(-1.01, 1)", -1),
    ("ROUND_DOWN(1.179)", 1.17),
    ("ROUND_DOWN(-1.171)", -1.18),
    ("ROUND_DOWN(1.09, 0.05)", 1.05),
    ("ROUND_DOWN(1.99, 1)", 1),
    ("ROUND_DOWN(-1.01, 1)", -2),
    # toward / away from zero.
    ("ROUND_TOWARD_ZERO(1.179)", 1.17),
    ("ROUND_TOWARD_ZERO(-1.179)", -1.17),
    ("ROUND_TOWARD_ZERO(-1.09, 0.05)", -1.05),
    ("ROUND_AWAY_FROM_ZERO(1.171)", 1.18),
    ("ROUND_AWAY_FROM_ZERO(-1.171)", -1.18),
    ("ROUND_AWAY_FROM_ZERO(1.01, 0.10)", 1.1),
    # A mode named as text.
    ("ROUND_TO_STEP(1.175, 0.01, 'half_up')", 1.18),
    ("ROUND_TO_STEP(1.165, 0.01, 'half_even')", 1.16),
    ("ROUND_TO_STEP(1.171, 0.05, 'up')", 1.2),
    ("ROUND_TO_STEP(-1.171, 0.05, 'down')", -1.2),
    ("ROUND_TO_STEP(1.179, 0.01, 'toward_zero')", 1.17),
    ("ROUND_TO_STEP(1.171, 0.01, 'Away From Zero')", 1.18),
    ("ROUND_TO_STEP(1.165, 0.01, 'bankers')", 1.16),
    ("ROUND_TO_STEP(1.1234, 0.01, 'none')", 1.1234),
    ("ROUND_TO_STEP(1.175, 0.01)", 1.18),
    # Price endings.
    ("ROUND_TO_ENDING(2.31, 0.09, 'up')", 2.39),
    ("ROUND_TO_ENDING(2.31, 0.09, 'down')", 2.29),
    ("ROUND_TO_ENDING(2.31, 0.09)", 2.29),
    ("ROUND_TO_ENDING(2.35, 0.09, 'nearest')", 2.39),
    ("ROUND_TO_ENDING(2.34, 0.09)", 2.39),
    ("ROUND_TO_ENDING(2.39, 0.09, 'up')", 2.39),
    ("ROUND_TO_ENDING(2.31, 0.99, 'up')", 2.99),
    ("ROUND_TO_ENDING(2.31, 0.99, 'down')", 1.99),
    ("ROUND_TO_ENDING(2.48, 0.99)", 1.99),
    ("ROUND_TO_ENDING(2.49, 0.99)", 2.99),  # halfway: up
    ("ROUND_TO_ENDING(2.50, 0.99)", 2.99),
    ("ROUND_TO_ENDING(123, 9, 'up')", 129),
    ("ROUND_TO_ENDING(2.10, 0.5, 'up')", 2.5),
    ("ROUND_TO_ENDING(2.10, 0.05, 'up', 1)", 3.05),
    ("ROUND_TO_ENDING(2.10, 0, 'up', 5)", 5),
    ("ROUND_TO_ENDING(-2.35, 0.09, 'up')", -2.31),
    ("ROUND_TO_ENDING(-2.35, 0.09, 'down')", -2.41),
    # Caps, changes and arithmetic.
    ("CLAMP(5, 1, 3)", 3),
    ("CLAMP(0.5, 1, 3)", 1),
    ("CLAMP(2.5, 1, 3)", 2.5),
    ("CLAMP(-5, NULL, 3)", -5),
    ("CLAMP(5, 1, NULL)", 5),
    ("PCT_CHANGE(2, 2.1)", 5.0),
    ("PCT_CHANGE(2.00, 1.5)", -25.0),
    ("PCT_CHANGE(0, 1)", None),
    ("ADD_PCT(10, -15)", 8.5),
    ("ADD_PCT(1.175, 0, 'half_even')", 1.18),
    ("ADD_PCT(19.99, 3.5, 'up', 0.05)", 20.7),
    ("ADD_PCT(19.99, 3.5, 'down', 0.10)", 20.6),
    ("ADD_PCT(19.99, 3.5, 'half_up', 1)", 21),
    ("ADD_PCT(4, 25, 'none')", 5),
    ("ADD_PCT(2.00, 5, 'none')", 2.1),
    ("ADD_AMOUNT(2.00, 0.06)", 2.06),
    ("ADD_AMOUNT(0.1, 0.2, 'none')", 0.3),
    ("ADD_AMOUNT(2.31, 0.004)", 2.31),
    ("ADD_AMOUNT(2.31, 0.005)", 2.32),
    ("ADD_AMOUNT(-2.31, -0.005)", -2.32),
    ("ADD_AMOUNT(2.31, 0.01, 'up', 0.05)", 2.35),
    # Numeric text is read exactly as written.
    ("ROUND_HALF_UP('1.175')", 1.18),
    ("ROUND_UP(' 2.001 ', '0.01')", 2.01),
    ("ADD_PCT('2.00', '5', 'up', '0.01')", 2.1),
]


@pytest.mark.parametrize(("call", "expected"), CASES)
def test_sql_and_expression_agree(call, expected):
    got = both(call)
    assert got == expected, (call, got)
    if isinstance(expected, int) and not isinstance(expected, bool):
        assert isinstance(got, int), (call, got)


@pytest.mark.parametrize(
    "call",
    [
        "ROUND_HALF_UP(NULL)",
        "ROUND_UP(NULL, 0.05)",
        "ROUND_TO_STEP(NULL, 0.01, 'up')",
        "ROUND_TO_ENDING(NULL, 0.09)",
        "CLAMP(NULL, 1, 2)",
        "PCT_CHANGE(NULL, 1)",
        "PCT_CHANGE(1, NULL)",
        "ADD_PCT(NULL, 5)",
        "ADD_PCT(2, NULL)",
        "ADD_AMOUNT(NULL, 1)",
        "ADD_AMOUNT(2, NULL)",
        "ROUND_HALF_UP('not a number')",
    ],
)
def test_null_in_null_out(call):
    assert both(call) is None


@pytest.mark.parametrize(
    ("call", "message"),
    [
        ("ROUND_HALF_UP(1, 0)", "ROUND_HALF_UP: step must be a positive number"),
        ("ROUND_HALF_EVEN(1, -0.05)", "ROUND_HALF_EVEN: step must be a positive number"),
        ("ROUND_UP(1, 'abc')", "ROUND_UP: step must be a positive number"),
        ("ROUND_TO_STEP(1, 0.01, 'sideways')", "ROUND_TO_STEP: rounding must be one of half_up"),
        (
            "ROUND_TO_ENDING(1, 0.09, 'sideways')",
            "ROUND_TO_ENDING: rounding must be one of nearest",
        ),
        ("ROUND_TO_ENDING(1, 0)", "ROUND_TO_ENDING: an ending of 0 needs a period"),
        ("ROUND_TO_ENDING(1, 1.5, 'up', 1)", "ROUND_TO_ENDING: ending 1.5 must be below"),
        ("ADD_PCT(1, 5, 'up', 0)", "ADD_PCT: step must be a positive number"),
        ("ADD_AMOUNT(1, 5, 'nearest')", "ADD_AMOUNT: rounding must be one of"),
    ],
)
def test_bad_settings_name_the_function(call, message):
    # Written as literals: rejected when the expression is compiled.
    with pytest.raises(Untranslatable, match=message):
        compile_expression(call, [], set())
    # In SQL: the step fails with the function's own message.
    con = connect()
    with pytest.raises(Exception) as e:
        con.execute(f"SELECT {call}").fetchone()
    assert message in error_text(e.value)


def test_a_bad_step_from_a_column_fails_the_step_clearly():
    con = connect()
    con.execute("CREATE TABLE prices (price, step)")
    con.execute("INSERT INTO prices VALUES (1.234, 0)")
    step = Step.model_validate(
        {"name": "rounded", "sql": "SELECT ROUND_UP(price, step) AS p FROM prices"}
    )
    with pytest.raises(StepError, match="ROUND_UP: step must be a positive number"):
        execute_step(con, step, {}, base_dir=Path("."))
    step = Step.model_validate(
        {
            "name": "rounded2",
            "transform": {
                "type": "derived_column",
                "input": "prices",
                "columns": {"p": "ROUND_HALF_UP([price], [step])"},
            },
        }
    )
    with pytest.raises(StepError, match="ROUND_HALF_UP: step must be a positive number"):
        execute_step(con, step, {}, base_dir=Path("."))


def test_wrong_argument_counts():
    with pytest.raises(Untranslatable, match="ROUND_UP expects 1 to 2 argument"):
        compile_expression("ROUND_UP(1, 2, 3)", [], set())
    with pytest.raises(Untranslatable, match="CLAMP expects 3 argument"):
        compile_expression("CLAMP(1, 2)", [], set())
    with pytest.raises(Exception, match="wrong number of arguments"):
        sql("ROUND_UP(1, 2, 3)")


def test_columns_and_lower_case_names_in_sql():
    con = connect()
    con.execute("CREATE TABLE lines (price, pct)")
    con.executemany("INSERT INTO lines VALUES (?, ?)", [(2.0, 5), ("2.00", "5"), (1.175, 0)])
    got = [r[0] for r in con.execute("SELECT add_pct(price, pct, 'up') FROM lines")]
    assert got == [2.1, 2.1, 1.18]
    compiled, kind = compile_expression("ADD_PCT([price], [pct], 'up')", ["price", "pct"], set())
    assert compiled == 'add_pct("price", "pct", \'up\')' and kind == "num"
    assert [r[0] for r in con.execute(f"SELECT {compiled} FROM lines")] == got


def test_functions_are_deterministic_for_sqlite():
    # Deterministic functions may be used in indexes and generated columns.
    con = connect()
    con.execute("CREATE TABLE t (x)")
    con.execute("CREATE INDEX t_r ON t (round_half_up(x, 0.05))")
    con.execute("INSERT INTO t VALUES (1.024)")
    assert con.execute("SELECT round_half_up(x, 0.05) FROM t").fetchone()[0] == 1.0


def test_to_decimal_reads_floats_from_their_shortest_repr():
    assert rd.to_decimal(2.00 * 1.05) == Decimal("2.1")
    assert rd.to_decimal(0.1 + 0.2) == Decimal("0.3")
    assert rd.to_decimal(210.00000000000003) == Decimal("210")
    assert rd.to_decimal(1.175) == Decimal("1.175")
    assert rd.to_decimal(1e20) == Decimal("1E+20")
    assert rd.to_decimal(float("inf")) is None and rd.to_decimal("1,5") is None
    assert rd.to_decimal(True) == 1 and rd.to_decimal(" -3.50 ") == Decimal("-3.50")


def test_ending_period():
    assert rd.ending_period(Decimal("0.09")) == Decimal("0.1")
    assert rd.ending_period(Decimal("0.99")) == 1
    assert rd.ending_period(Decimal("0.5")) == 1
    assert rd.ending_period(Decimal("9")) == 10
