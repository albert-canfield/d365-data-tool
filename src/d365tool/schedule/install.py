"""Install / remove generated schedules with the OS tools. All process calls go through `run`."""

from __future__ import annotations

import locale
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from d365tool.config import ConfigError
from d365tool.schedule import generate
from d365tool.schedule.cron import CronExpr
from d365tool.schedule.spec import ScheduleSpec, build_command, log_path
from d365tool.schedule.unattended import pmset_hint, require_unattended

Runner = Callable[..., subprocess.CompletedProcess]


def current_os() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    return "linux"


def console_encoding() -> str:
    """The code page console tools such as schtasks write in when piped: the OEM code page
    on Windows (cp437, cp850, ...), the locale's encoding elsewhere."""
    if sys.platform == "win32":
        try:
            import ctypes

            return f"cp{ctypes.windll.kernel32.GetOEMCP()}"  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            pass
    return locale.getpreferredencoding(False) or "utf-8"


def decode_output(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return data.decode(console_encoding(), errors="replace")
        except LookupError:
            return data.decode("utf-8", errors="replace")


def _schtasks(run: Runner, args: list[str], *, check: bool = False) -> subprocess.CompletedProcess:
    """Run schtasks capturing bytes (its output is in the console code page, not UTF-8) and
    return the result with text output; with `check`, a failure raises CalledProcessError."""
    argv = ["schtasks", *args]
    raw = run(argv, capture_output=True)
    got = subprocess.CompletedProcess(
        argv,
        getattr(raw, "returncode", 0),
        decode_output(getattr(raw, "stdout", None)),
        decode_output(getattr(raw, "stderr", None)),
    )
    if check and got.returncode != 0:
        raise subprocess.CalledProcessError(got.returncode, got.args, got.stdout, got.stderr)
    return got


def launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


@dataclass
class Plan:
    os: str
    target: str
    content: str
    steps: list[str]
    notes: list[str] = field(default_factory=list)


def windows_user() -> str | None:
    user = os.environ.get("USERNAME")
    domain = os.environ.get("USERDOMAIN")
    return f"{domain}\\{user}" if user and domain else user


def _notes(spec: ScheduleSpec, os_name: str) -> list[str]:
    notes = []
    if os_name == "macos":
        if spec.unattended:
            notes.append(
                "A LaunchAgent runs only while you're signed in. To run signed out, an "
                "administrator can install this plist as a LaunchDaemon in /Library/LaunchDaemons "
                "with a UserName key."
            )
        if spec.wake:
            hint = pmset_hint(spec.cron)
            notes.append(
                "launchd can't wake the Mac. An administrator can set a wake time"
                + (f": {hint}" if hint else " with `pmset repeat`.")
            )
    elif os_name == "linux":
        if spec.wake:
            notes.append("cron can't wake the computer; runs missed while it sleeps are skipped.")
    elif spec.unattended:
        notes.append(
            "Registered with an S4U logon: runs whether you're signed in or not, no password is "
            "stored. Needs the 'Log on as a batch job' right."
        )
    return notes


def plan_install(
    spec: ScheduleSpec, os_name: str | None = None, exe: list[str] | None = None
) -> Plan:
    """What would be installed, without touching the system."""
    os_name = os_name or current_os()
    expr = CronExpr.parse(spec.cron)
    if spec.unattended:
        require_unattended(spec)
    argv = build_command(spec, exe)
    notes = _notes(spec, os_name)
    log = str(log_path(spec.name))
    if os_name == "macos":
        plist = launch_agents_dir() / f"{generate.launchd_label(spec.name)}.plist"
        content = generate.launchd_plist(spec.name, argv, expr, log).decode("utf-8")
        return Plan(
            os_name,
            str(plist),
            content,
            [
                f"launchctl bootout gui/<uid>/{generate.launchd_label(spec.name)} (if loaded)",
                f"launchctl bootstrap gui/<uid> {plist}",
            ],
            notes,
        )
    if os_name == "linux":
        line = generate.crontab_line(spec.name, argv, expr, log)
        return Plan(
            os_name, "user crontab", line, ["crontab -l", "crontab - (merged entry)"], notes
        )
    if os_name == "windows":
        xml = generate.task_xml(
            spec.name,
            argv,
            expr,
            unattended=spec.unattended,
            wake=spec.wake,
            user=windows_user() if spec.unattended else None,
        )
        task = f"{generate.TASK_FOLDER}\\{spec.name}"
        return Plan(
            os_name,
            f"Task Scheduler: {task}",
            xml,
            [f"schtasks /Create /TN {task} /XML <file> /F"],
            notes,
        )
    raise ConfigError(f"unsupported OS '{os_name}'")


def _uid() -> int:
    # launchd only exists on macOS; getuid is missing on Windows (reached there only in tests).
    getuid = getattr(os, "getuid", None)
    return getuid() if getuid else 0


def install(
    spec: ScheduleSpec,
    *,
    os_name: str | None = None,
    exe: list[str] | None = None,
    run: Runner = subprocess.run,
) -> Plan:
    plan = plan_install(spec, os_name, exe)
    log_path(spec.name).parent.mkdir(parents=True, exist_ok=True)
    if plan.os == "macos":
        path = Path(plan.target)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(plan.content, encoding="utf-8")
        domain = f"gui/{_uid()}"
        run(
            ["launchctl", "bootout", f"{domain}/{generate.launchd_label(spec.name)}"],
            capture_output=True,
            text=True,
        )
        run(
            ["launchctl", "bootstrap", domain, str(path)],
            check=True,
            capture_output=True,
            text=True,
        )
    elif plan.os == "linux":
        got = run(["crontab", "-l"], capture_output=True, text=True)
        existing = got.stdout if got.returncode == 0 else ""
        merged = generate.merge_crontab(existing, spec.name, plan.content)
        run(["crontab", "-"], input=merged, check=True, text=True, capture_output=True)
    else:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            xml = Path(tmp) / f"{spec.name}.xml"
            xml.write_text(plan.content, encoding="utf-16")
            task = f"{generate.TASK_FOLDER}\\{spec.name}"
            _schtasks(run, ["/Create", "/TN", task, "/XML", str(xml), "/F"], check=True)
    return plan


def uninstall(name: str, *, os_name: str | None = None, run: Runner = subprocess.run) -> None:
    os_name = os_name or current_os()
    if os_name == "macos":
        path = launch_agents_dir() / f"{generate.launchd_label(name)}.plist"
        run(
            ["launchctl", "bootout", f"gui/{_uid()}/{generate.launchd_label(name)}"],
            capture_output=True,
            text=True,
        )
        path.unlink(missing_ok=True)
    elif os_name == "linux":
        got = run(["crontab", "-l"], capture_output=True, text=True)
        if got.returncode == 0:
            merged = generate.merge_crontab(got.stdout, name, None)
            run(["crontab", "-"], input=merged, check=True, text=True, capture_output=True)
    else:
        _schtasks(run, ["/Delete", "/TN", f"{generate.TASK_FOLDER}\\{name}", "/F"])


def is_installed(name: str, *, os_name: str | None = None, run: Runner = subprocess.run) -> bool:
    os_name = os_name or current_os()
    if os_name == "macos":
        return (launch_agents_dir() / f"{generate.launchd_label(name)}.plist").exists()
    if os_name == "linux":
        got = run(["crontab", "-l"], capture_output=True, text=True)
        return got.returncode == 0 and generate.cron_tag(name) in got.stdout
    return _schtasks(run, ["/Query", "/TN", f"{generate.TASK_FOLDER}\\{name}"]).returncode == 0
