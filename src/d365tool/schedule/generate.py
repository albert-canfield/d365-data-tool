"""Turn a cron expression and a command into launchd / crontab / Task Scheduler artefacts."""

from __future__ import annotations

import itertools
import os
import plistlib
import re
import shlex
import subprocess
from xml.sax.saxutils import escape

from d365tool.schedule.cron import CronError, CronExpr
from d365tool.schedule.safety import check_argv, check_env

LABEL_PREFIX = "io.d365tool."
TASK_FOLDER = "d365tool"
MAX_ENTRIES = 200
MONTH_NAMES = (
    "January February March April May June July August September October November December"
).split()
DAY_NAMES = "Sunday Monday Tuesday Wednesday Thursday Friday Saturday".split()


def launchd_label(name: str) -> str:
    return LABEL_PREFIX + name


ENV_KEYS = ("D365TOOL_HOME",)  # the only variables a schedule passes on; never secrets


def _env() -> dict[str, str]:
    return check_env({k: os.environ[k] for k in ENV_KEYS if k in os.environ})


def calendar_intervals(expr: CronExpr) -> list[dict[str, int]]:
    """launchd StartCalendarInterval dicts; an omitted key is a wildcard."""
    if expr.both_day_fields_restricted:
        raise CronError("launchd cannot combine a day-of-month and a day-of-week restriction")
    fields: list[tuple[str, frozenset[int], int, int]] = [
        ("Minute", expr.minutes, 0, 59),
        ("Hour", expr.hours, 0, 23),
        ("Day", expr.days, 1, 31),
        ("Month", expr.months, 1, 12),
        ("Weekday", expr.weekdays, 0, 6),
    ]
    axes = []
    for key, values, lo, hi in fields:
        full = values == frozenset(range(lo, hi + 1))
        axes.append([(key, None)] if full else [(key, v) for v in sorted(values)])
    combos = list(itertools.product(*axes))
    if len(combos) > MAX_ENTRIES:
        raise CronError(
            f"this schedule expands to {len(combos)} launchd entries (max {MAX_ENTRIES})"
        )
    return [{k: v for k, v in combo if v is not None} for combo in combos]


def launchd_plist(name: str, argv: list[str], expr: CronExpr, log_file: str) -> bytes:
    plist: dict[str, object] = {
        "Label": launchd_label(name),
        "ProgramArguments": check_argv(argv),
        "StartCalendarInterval": calendar_intervals(expr),
        "StandardOutPath": log_file + ".out",
        "StandardErrorPath": log_file + ".err",
    }
    if _env():
        plist["EnvironmentVariables"] = _env()
    return plistlib.dumps(plist)


def cron_tag(name: str) -> str:
    return f"# d365tool:{name}"


def crontab_line(name: str, argv: list[str], expr: CronExpr, log_file: str) -> str:
    cmd = " ".join(shlex.quote(a) for a in check_argv(argv))
    prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in _env().items())
    body = f"{prefix} {cmd}".strip() + f" >> {shlex.quote(log_file + '.out')} 2>&1"
    body = body.replace("%", "\\%")  # cron treats a bare % as a newline
    return f"{expr.text} {body} {cron_tag(name)}"


def merge_crontab(existing: str, name: str, line: str | None) -> str:
    """Replace (or, with line=None, drop) the entry tagged for `name`."""
    tag = cron_tag(name)
    kept = [ln for ln in existing.splitlines() if not re.search(rf"{re.escape(tag)}\s*$", ln)]
    if line:
        kept.append(line)
    return "\n".join(kept) + "\n" if kept else ""


def _time_of_day(hour: int, minute: int) -> str:
    return f"2000-01-01T{hour:02d}:{minute:02d}:00"


def _repeat_step(minutes: frozenset[int]) -> int | None:
    """Return n if the minutes are exactly 0, n, 2n, ... within the hour (n divides 60)."""
    if len(minutes) < 2:
        return None
    step = sorted(minutes)[1]
    if sorted(minutes) == list(range(0, 60, step)) and 60 % step == 0:
        return step
    return None


def task_xml(
    name: str,
    argv: list[str],
    expr: CronExpr,
    env: dict[str, str] | None = None,
    *,
    unattended: bool = False,
    wake: bool = False,
    user: str | None = None,
) -> str:
    """Task Scheduler XML. `unattended` registers it with an S4U logon (runs whether the user
    is signed in or not, no password stored); `wake` wakes the computer for each run."""
    check_argv(argv)
    if expr.both_day_fields_restricted:
        raise CronError(
            "Task Scheduler cannot combine a day-of-month and a day-of-week restriction"
        )
    env = _env() if env is None else check_env(env)
    all_hours = expr.hours == frozenset(range(24))
    step = _repeat_step(expr.minutes) if all_hours else None
    if step:
        starts = [(0, 0)]
        repetition = (
            f"<Repetition><Interval>PT{step}M</Interval><Duration>P1D</Duration>"
            "<StopAtDurationEnd>true</StopAtDurationEnd></Repetition>"
        )
    else:
        starts = [(h, m) for h in sorted(expr.hours) for m in sorted(expr.minutes)]
        repetition = ""
    if len(starts) > MAX_ENTRIES:
        raise CronError(f"this schedule expands to {len(starts)} triggers (max {MAX_ENTRIES})")

    all_months = expr.months == frozenset(range(1, 13))
    if not expr.dom_star or (not all_months and expr.dow_star):
        months = "".join(f"<{MONTH_NAMES[m - 1]} />" for m in sorted(expr.months))
        days = "".join(f"<Day>{d}</Day>" for d in sorted(expr.days))
        sched = (
            f"<ScheduleByMonth><DaysOfMonth>{days}</DaysOfMonth>"
            f"<Months>{months}</Months></ScheduleByMonth>"
        )
    elif not all_months:
        raise CronError("Task Scheduler cannot combine a weekday list with a month list")
    elif not expr.dow_star:
        wd = "".join(f"<{DAY_NAMES[d]} />" for d in sorted(expr.weekdays))
        sched = (
            "<ScheduleByWeek><WeeksInterval>1</WeeksInterval>"
            f"<DaysOfWeek>{wd}</DaysOfWeek></ScheduleByWeek>"
        )
    else:
        sched = "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>"

    triggers = "".join(
        f"<CalendarTrigger><StartBoundary>{_time_of_day(h, m)}</StartBoundary>"
        f"{repetition}<Enabled>true</Enabled>{sched}</CalendarTrigger>"
        for h, m in starts
    )
    if env:
        sets = " ".join(f'set "{k}={v}" &&' for k, v in env.items())
        command = "cmd.exe"
        arguments = f"/c {sets} {subprocess.list2cmdline(argv)}"
    else:
        command, arguments = argv[0], subprocess.list2cmdline(argv[1:])
    principals = ""
    if unattended:
        uid = f"<UserId>{escape(user)}</UserId>" if user else ""
        principals = (
            f'<Principals><Principal id="Author">{uid}<LogonType>S4U</LogonType>'
            "<RunLevel>LeastPrivilege</RunLevel></Principal></Principals>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        f"<RegistrationInfo><Description>d365tool schedule {escape(name)}"
        "</Description></RegistrationInfo>"
        f"<Triggers>{triggers}</Triggers>"
        "<Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>"
        "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>"
        "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>"
        "<StartWhenAvailable>true</StartWhenAvailable>"
        "<ExecutionTimeLimit>PT12H</ExecutionTimeLimit>"
        f"{'<WakeToRun>true</WakeToRun>' if wake else ''}</Settings>"
        f"{principals}"
        f'<Actions Context="Author"><Exec><Command>{escape(command)}</Command>'
        f"<Arguments>{escape(arguments)}</Arguments></Exec></Actions></Task>"
    )
