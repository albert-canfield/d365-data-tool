"""The Python-implemented expression functions (REGEX_*, PROPER, FORMAT_*, TZ_CONVERT, ...):
compiled through the safe parser, run in SQLite, and checked when written as literals."""

from __future__ import annotations

import uuid

import pytest

from d365tool.jobs.expressions import (
    FUNCTION_DOCS,
    JOB_FUNCTIONS,
    Untranslatable,
    compile_expression,
)
from d365tool.jobs.rounding import SQL_FUNCTIONS
from d365tool.jobs.sqlfuncs import FUNCTIONS, NULL_AWARE, connect

COLS = ["name", "amount", "created", "payload", "code"]
ROW = ("anne-marie o'neil", "1234.5", "2024-12-30 23:30:00", '{"a": {"b": [10, 20]}}', "AB-12")


def value(expr: str):
    con = connect()
    con.execute(f"CREATE TABLE t ({', '.join(COLS)})")
    con.execute("INSERT INTO t VALUES (?, ?, ?, ?, ?)", ROW)
    sql, _ = compile_expression(expr, COLS, set())
    return con.execute(f"SELECT {sql} FROM t").fetchone()[0]


@pytest.mark.parametrize(
    ("expr", "want"),
    [
        ("PROPER(name)", "Anne-Marie O'Neil"),
        ("PROPER('DON''T STOP')", "Don't Stop"),
        ("REGEX_MATCH(code, '^[A-Z]{2}-\\d+$')", 1),
        ("REGEX_MATCH(code, '^\\d')", 0),
        ("REGEX_REPLACE(code, '([A-Z]+)-(\\d+)', '$2/$1')", "12/AB"),
        ("REGEX_EXTRACT(code, '\\d+')", "12"),
        ("REGEX_EXTRACT(code, '([A-Z])([A-Z])', 2)", "B"),
        ("PAD_LEFT(TO_TEXT(7), 3, '0')", "007"),
        ("PAD_RIGHT('ab', 4)", "ab  "),
        ("FORMAT_NUMBER(amount, 2)", "1,234.50"),
        ("FORMAT_NUMBER(amount, 0, '')", "1234"),
        ("FORMAT_NUMBER(amount, 1, '.')", "1.234,5"),
        ("FORMAT_DATE(created, 'dd/MM/yyyy HH:mm')", "30/12/2024 23:30"),
        ("FORMAT_DATE(created, 'ddd d MMM yy, h tt')", "Mon 30 Dec 24, 11 PM"),
        ("HASH('abc', 'md5')", "900150983cd24fb0d6963f7d28e17f72"),
        ("LEN(HASH(name))", 64),
        ("UUID5('dns', 'contoso.com')", str(uuid.uuid5(uuid.NAMESPACE_DNS, "contoso.com"))),
        ("JSON_VALUE(payload, '$.a.b[1]') + 1", 21),
        ("JSON_VALUE(payload, '$.a')", '{"b":[10,20]}'),
        ("JSON_VALUE('oops', '$.a')", None),
        ("ISNUMERIC(amount)", 1),
        ("ISNUMERIC(code)", 0),
        ("ISNUMERIC(NULL)", 0),
        ("ISDATE(created)", 1),
        ("ISDATE('2024-13-45')", 0),
        ("GREATEST(3, amount, NULL, 10)", "1234.5"),
        ("LEAST('pear', 'apple')", "apple"),
        ("REMOVE_ACCENTS('Crème brûlée, Straße')", "Creme brulee, Strasse"),
        ("TZ_CONVERT(created, 'UTC', 'Europe/London')", "2024-12-30 23:30:00"),
        ("TZ_CONVERT('2024-07-01 12:00:00', 'UTC', 'Europe/Amsterdam')", "2024-07-01 14:00:00"),
        ("TZ_CONVERT('2024-07-01T12:00:00+02:00', 'UTC', 'UTC')", "2024-07-01 10:00:00"),
        ("TZ_CONVERT('2024-07-01 12:00:00', '+05:30', 'UTC')", "2024-07-01 06:30:00"),
        ("WEEK(created)", 1),
        ("QUARTER(created)", 4),
        ("EOMONTH('2024-01-31', 1)", "2024-02-29"),
        ("EOMONTH(created)", "2024-12-31"),
        ("TO_HALF_WIDTH('ＡＢＣ１')", "ABC1"),
        ("TO_KATAKANA('ひらがな')", "ヒラガナ"),
        ("PROPER(NULL)", None),
    ],
)
def test_functions_compute(expr, want):
    assert value(expr) == want


def test_new_guid_is_new_per_row():
    con = connect()
    con.execute("CREATE TABLE t (x)")
    con.executemany("INSERT INTO t VALUES (?)", [(1,), (2,)])
    sql, _ = compile_expression("NEW_GUID()", ["x"], set())
    a, b = (r[0] for r in con.execute(f"SELECT {sql} FROM t"))
    assert a != b and uuid.UUID(a) and uuid.UUID(b)


@pytest.mark.parametrize(
    ("expr", "msg"),
    [
        ("REGEX_MATCH(name, '(')", "invalid regular expression"),
        ("REGEX_REPLACE(name, '[', 'x')", "invalid regular expression"),
        ("TZ_CONVERT(created, 'Mars/Olympus', 'UTC')", "unknown time zone 'Mars/Olympus'"),
        ("HASH(name, 'crc32')", "algorithm must be one of"),
        ("UUID5('nope', name)", "namespace must be"),
        ("JSON_VALUE(payload, '$..a')", "is not a JSON path"),
        ("GREATEST(1)", "GREATEST expects 2 or more argument(s), got 1"),
        ("PAD_LEFT(name)", "PAD_LEFT expects 2 to 3 argument(s), got 1"),
        ("PROPER(name, 1)", "PROPER expects 1 argument(s), got 2"),
        ("NEW_GUID(1)", "NEW_GUID expects 0 argument(s)"),
    ],
)
def test_bad_literal_settings_are_rejected(expr, msg):
    with pytest.raises(Untranslatable, match=msg.replace("(", r"\(").replace(")", r"\)")):
        compile_expression(expr, COLS, set())


def test_functions_stay_inside_the_safe_model():
    # Arguments are parsed like any expression: a quote can't break out of the call.
    sql, _ = compile_expression("PAD_LEFT(name, 3, ''') OR 1=1 --')", COLS, set())
    assert sql == "pad_left(\"name\", 3, ''') OR 1=1 --')"
    with pytest.raises(Untranslatable, match="unknown column"):
        compile_expression("PROPER(sqlite_master)", COLS, set())


def test_every_function_is_documented_and_registered():
    documented = " ".join(f"{sig} {desc}" for _, sig, desc in FUNCTION_DOCS)
    registered = set(FUNCTIONS) | set(NULL_AWARE) | set(SQL_FUNCTIONS) | {"new_guid", "clamp"}
    for name, (sql_name, _, _, _) in JOB_FUNCTIONS.items():
        assert name in documented, name
        assert sql_name in registered, sql_name


def test_null_in_null_out():
    for expr in ("REGEX_EXTRACT(NULL, 'a')", "FORMAT_DATE(NULL, 'yyyy')", "EOMONTH(NULL)"):
        assert value(expr) is None
    assert value("GREATEST(NULL, NULL)") is None
    assert value("FORMAT_DATE('not a date', 'yyyy')") is None
