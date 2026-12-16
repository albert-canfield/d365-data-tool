from __future__ import annotations

from datetime import datetime

import pytest

from d365tool.schedule.cron import CronError, CronExpr, describe


def test_parse_fields():
    e = CronExpr.parse("*/15 1-3,22 * jan,mar mon-fri")
    assert e.minutes == {0, 15, 30, 45}
    assert e.hours == {1, 2, 3, 22}
    assert e.months == {1, 3}
    assert e.weekdays == {1, 2, 3, 4, 5}


def test_sunday_seven_and_macro():
    assert CronExpr.parse("0 0 * * 7").weekdays == {0}
    assert CronExpr.parse("@daily").hours == {0}


@pytest.mark.parametrize(
    "bad",
    [
        "* * * *",
        "60 * * * *",
        "* 24 * * *",
        "*/0 * * * *",
        "5-2 * * * *",
        "a * * * *",
        "1,,2 * * * *",
    ],
)
def test_invalid(bad):
    with pytest.raises(CronError):
        CronExpr.parse(bad)


def test_next_runs_daily():
    e = CronExpr.parse("0 2 * * *")
    runs = e.next_runs(datetime(2026, 1, 1, 3, 0), 3)
    assert runs == [datetime(2026, 1, 2, 2), datetime(2026, 1, 3, 2), datetime(2026, 1, 4, 2)]


def test_next_runs_weekday_and_step():
    e = CronExpr.parse("30 */6 * * mon")
    first = e.next_runs(datetime(2026, 1, 1), 4)  # a Thursday
    assert first[0] == datetime(2026, 1, 5, 0, 30)
    assert [t.hour for t in first] == [0, 6, 12, 18]


def test_dom_or_dow_when_both_restricted():
    e = CronExpr.parse("0 0 13 * fri")
    runs = e.next_runs(datetime(2026, 1, 1), 3)
    assert datetime(2026, 1, 2) in runs and datetime(2026, 1, 13) in runs


@pytest.mark.parametrize(
    ("expr", "text"),
    [
        ("30 2 * * *", "Every day at 02:30"),
        ("*/15 * * * *", "Every 15 minutes"),
        ("* * * * *", "Every minute"),
        ("@hourly", "Every hour"),
        ("15 * * * *", "Every hour at :15"),
        ("0 */6 * * *", "Every 6 hours"),
        ("0 6 * * 1", "Mondays at 06:00"),
        ("0 6 * * mon-fri", "Weekdays at 06:00"),
        ("0 6 * * 1,3,5", "Mondays, Wednesdays and Fridays at 06:00"),
        ("0 8,17 * * *", "Every day at 08:00 and 17:00"),
        ("0 9-17 * * 1-5", "Weekdays, every hour from 09:00 to 17:00"),
        ("0 0 1 * *", "On day 1 of the month at 00:00"),
        ("0 0 1 1 *", "On day 1 of the month at 00:00 (January only)"),
        ("*/7 * * * *", "*/7 * * * *"),
        ("0 0 1 * 1", "0 0 1 * 1"),
        ("not cron", "not cron"),
    ],
)
def test_describe(expr, text):
    assert describe(expr) == text
