from __future__ import annotations

import pytest

from d365tool.sql.localdb import (
    connect,
    sqlite_value,
    t_add,
    t_charindex,
    t_concat,
    t_date,
    t_dateadd,
    t_datediff,
    t_datepart,
    t_len,
    t_now,
    t_right,
)


def test_dateadd():
    assert t_dateadd("month", 1, "2024-01-31T10:00:00Z") == "2024-02-29T10:00:00Z"
    assert t_dateadd("yy", -1, "2024-02-29") == "2023-02-28"
    assert t_dateadd("hour", 5, "2024-01-01") == "2024-01-01T05:00:00"
    assert t_dateadd("day", 1, None) is None
    with pytest.raises(ValueError):
        t_dateadd("fortnight", 1, "2024-01-01")


def test_datediff_counts_boundaries():
    assert t_datediff("year", "2023-12-31T23:59:00Z", "2024-01-01T00:00:00Z") == 1
    assert t_datediff("month", "2024-01-31", "2024-02-01") == 1
    assert t_datediff("day", "2024-01-01T23:00:00Z", "2024-01-02T01:00:00Z") == 1
    assert t_datediff("hour", "2024-01-01T10:59:00", "2024-01-01T11:00:00") == 1
    assert t_datediff("week", "2024-01-06", "2024-01-07") == 1  # Saturday -> Sunday
    assert t_datediff("quarter", "2024-03-31", "2024-04-01") == 1


def test_datepart():
    assert t_datepart("weekday", "2024-01-07") == 1  # Sunday
    assert t_datepart("dayofyear", "2024-02-01") == 32
    assert t_datepart("quarter", "2024-11-01") == 4
    assert t_datepart("minute", "2024-01-01T10:42:00+02:00") == 42
    assert t_datepart("hour", "2024-01-01T10:42:00+02:00") == 8


def test_string_helpers():
    assert t_charindex("B", "abcb", 3) == 4
    assert t_charindex("z", "abc") == 0
    assert t_len("ab  ") == 2 and t_right("contoso", 3) == "oso"
    assert t_add("a", "b") == "ab" and t_add("1", 2) == 3 and t_add(1, 2) == 3
    assert t_add(None, 1) is None and t_concat("a", None, 1) == "a1"
    assert t_date("2024-01-02T03:04:05Z") == "2024-01-02"
    assert t_now().endswith("Z")


def test_sqlite_values_and_nocase_collation():
    assert sqlite_value(True) == 1 and sqlite_value({"a": 1}) == '{"a": 1}'
    con = connect()
    con.execute('CREATE TABLE t ("x" COLLATE NOCASE)')
    con.execute("INSERT INTO t VALUES ('Contoso')")
    assert con.execute("SELECT COUNT(*) FROM t WHERE x = 'CONTOSO'").fetchone() == (1,)
