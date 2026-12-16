"""Running schedules while nobody is signed in, waking the computer, and the readiness checklist.

Windows: "Run whether I'm signed in or not" registers the task with LogonType S4U. S4U needs no
stored password: the other choice, Password logon, keeps the user's Windows password with Task
Scheduler, has to be typed into this tool (and passed to schtasks) and breaks whenever the
password changes. An S4U task gets a local, network-less logon in which DPAPI-protected data
(Credential Manager, so the keyring, and the browser/device-code token cache) can't be opened.
So unattended schedules must use a sign-in that needs none of that: a service principal with a
certificate file without a keyring password (keep the file readable only by this user), a
managed identity, or workload identity with a token file. S4U also needs the "Log on as a batch
job" right, which administrators have and IT can grant.

macOS: a LaunchAgent runs only while the user is signed in and the login keychain is unlocked;
running signed out needs an administrator to install the job as a LaunchDaemon (in
/Library/LaunchDaemons with a UserName key), which this tool only describes. Waking needs
`pmset repeat`, also run by an administrator; this tool only shows the command.

Linux: cron runs whether or not the user is signed in, but the desktop keyring is locked then,
so the same sign-in rule applies. cron can't wake a sleeping computer.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml

from d365tool.config import (
    AuthMode,
    ConfigError,
    Profile,
    load_profiles,
    resolve_profile_name,
    store_path,
)
from d365tool.schedule.cron import CronError, CronExpr, describe
from d365tool.schedule.spec import ScheduleSpec

UNATTENDED_AUTH = {AuthMode.CERTIFICATE, AuthMode.MANAGED_IDENTITY, AuthMode.WORKLOAD_IDENTITY}
INTERACTIVE_AUTH = {AuthMode.BROWSER, AuthMode.DEVICE_CODE, AuthMode.AZCLI}
PLACEHOLDER_PROFILE = "<set me>"
PMSET_DAYS = "UMTWRFS"
NO_DEFAULT = "(default)"  # pmset letters, Sunday first like cron

AUTH_LABELS = {
    AuthMode.AZCLI: "Azure CLI sign-in",
    AuthMode.BROWSER: "saved browser sign-in",
    AuthMode.DEVICE_CODE: "saved device-code sign-in",
    AuthMode.SERVICE_PRINCIPAL: "app with a client secret",
    AuthMode.CERTIFICATE: "app with a certificate",
    AuthMode.MANAGED_IDENTITY: "managed identity",
    AuthMode.WORKLOAD_IDENTITY: "workload identity",
}


@dataclass
class SignIn:
    profile: str
    ok: bool
    label: str
    reason: str = ""


@dataclass
class Check:
    key: str
    label: str
    status: str  # ok / warn / bad / info
    detail: str
    items: list[str] = field(default_factory=list)


def sign_in(name: str, prof: Profile | None) -> SignIn:
    """Whether a profile can sign in with nobody at the keyboard and no DPAPI/keychain."""
    if prof is None:
        if name == NO_DEFAULT:
            return SignIn(name, False, "missing", "a job names no connection and none is default")
        return SignIn(name, False, "missing", f"no environment connection named '{name}'")
    label = AUTH_LABELS.get(prof.auth, prof.auth.value)
    if prof.from_env:
        return SignIn(name, False, label, "defined by environment variables this shell has")
    if prof.auth not in UNATTENDED_AUTH:
        why = (
            "uses your saved sign-in, which needs you signed in"
            if prof.auth in INTERACTIVE_AUTH
            else "its secret is in the keyring, which is locked while you're signed out"
        )
        return SignIn(name, False, label, why)
    if prof.auth == AuthMode.CERTIFICATE and prof.cert_password_ref:
        return SignIn(name, False, label, "the certificate password is in the keyring")
    if prof.auth == AuthMode.WORKLOAD_IDENTITY and not prof.federated_token_file:
        return SignIn(name, False, label, "needs a federated token file, not a variable")
    return SignIn(name, True, label)


def _job_profile(path: Path) -> str | None:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError):
        return None
    p = str(data.get("profile") or "").strip() if isinstance(data, dict) else ""
    return p if p and p != PLACEHOLDER_PROFILE else None


def schedule_profiles(spec: ScheduleSpec, profiles: dict[str, Profile]) -> list[str]:
    """Profiles a schedule signs in with: its own, or each job's (else the default), plus
    the identities those profiles share traffic with."""
    if spec.profile:
        names = [spec.profile]
    else:
        names = []
        for j in spec.jobs:
            n = _job_profile(Path(j))
            if n is None:
                try:
                    n = resolve_profile_name(None, profiles)
                except ConfigError:
                    n = NO_DEFAULT
            if n not in names:
                names.append(n)
    for n in list(names):
        for m in profiles[n].multiplex if n in profiles else []:
            if m not in names:
                names.append(m)
    return names


def sign_ins(spec: ScheduleSpec, profiles: dict[str, Profile] | None = None) -> list[SignIn]:
    if profiles is None:
        try:
            profiles = load_profiles()
        except ConfigError:
            profiles = {}
    return [sign_in(n, profiles.get(n)) for n in schedule_profiles(spec, profiles)]


def require_unattended(spec: ScheduleSpec, profiles: dict[str, Profile] | None = None) -> None:
    bad = [s for s in sign_ins(spec, profiles) if not s.ok]
    if bad:
        detail = "; ".join(f"{s.profile} ({s.label}): {s.reason}" for s in bad)
        raise ConfigError(
            "Running while signed out needs a sign-in that works unattended: an app with a "
            "certificate file (no keyring password), a managed identity or workload identity. "
            f"Not usable: {detail}."
        )


def pmset_hint(cron: str) -> str | None:
    """A `pmset repeat` command that wakes the Mac 5 minutes before a daily/weekly schedule."""
    try:
        e = CronExpr.parse(cron)
    except CronError:
        return None
    if len(e.hours) != 1 or len(e.minutes) != 1 or e.days != frozenset(range(1, 32)):
        return None
    at = next(iter(e.hours)) * 60 + next(iter(e.minutes))
    total = (at - 5) % (24 * 60)
    shift = 1 if total > at else 0  # waking before midnight means the previous day
    letters = {PMSET_DAYS[(d - shift) % 7] for d in e.weekdays}
    days = "".join(c for c in "MTWRFSU" if c in letters)
    return f"sudo pmset repeat wakeorpoweron {days} {total // 60:02d}:{total % 60:02d}:00"


def last_success(profile: str, jobs: list[str]) -> float | None:
    """When the store last finished an orchestration of exactly these files (read-only)."""
    path = store_path(profile)
    if not path.is_file():
        return None
    want = {str(Path(j).resolve()) for j in jobs}
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        rows = conn.execute(
            "SELECT finished_at, started_at, detail FROM runs"
            " WHERE kind='orchestration' AND status='ok' ORDER BY id DESC LIMIT 200"
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    for finished, started, detail in rows:
        try:
            d = json.loads(detail or "{}")
        except ValueError:
            continue
        if not d.get("dry_run") and set(d.get("jobs") or []) == want:
            return float(finished or started)
    return None


def readiness(
    spec: ScheduleSpec,
    os_name: str,
    *,
    profiles: dict[str, Profile] | None = None,
    now: datetime | None = None,
) -> list[Check]:
    """The "Ready to run unattended?" checklist for one schedule."""
    checks: list[Check] = []
    ins = sign_ins(spec, profiles)
    signed_ok = bool(ins) and all(s.ok for s in ins)
    items = [f"{s.profile}: {s.label}" + (f" ({s.reason})" if s.reason else "") for s in ins]
    if signed_ok:
        checks.append(Check("signin", "Sign-in", "ok", "Works without you signed in", items))
    elif any(s.label == "missing" for s in ins):
        checks.append(Check("signin", "Sign-in", "bad", "Connection not found", items))
    else:
        checks.append(Check("signin", "Sign-in", "warn", "Needs your signed-in session", items))

    if spec.unattended and not signed_ok:
        logged = Check("logon", "Signed out", "bad", "Switch to an unattended sign-in")
    elif os_name == "windows":
        logged = (
            Check("logon", "Signed out", "ok", "Runs whether you're signed in or not (S4U)")
            if spec.unattended
            else Check("logon", "Signed out", "warn", "Runs only while you're signed in")
        )
    elif os_name == "macos":
        logged = Check(
            "logon",
            "Signed out",
            "warn",
            "Runs only while you're signed in (LaunchAgent); see Help for a LaunchDaemon",
        )
    else:
        logged = (
            Check("logon", "Signed out", "ok", "cron runs whether you're signed in or not")
            if signed_ok
            else Check("logon", "Signed out", "warn", "cron runs, but the sign-in needs you")
        )
    checks.append(logged)

    if os_name == "windows":
        wake = (
            Check("wake", "Wake", "ok", "Wakes the computer for each run")
            if spec.wake
            else Check("wake", "Wake", "info", "Doesn't wake it; a missed run starts on wake")
        )
    elif os_name == "macos":
        hint = pmset_hint(spec.cron)
        wake = (
            Check(
                "wake",
                "Wake",
                "warn",
                "Set a wake time as an administrator" if hint else "Set a wake time with pmset",
                [hint] if hint else [],
            )
            if spec.wake
            else Check("wake", "Wake", "info", "Doesn't wake it; a missed run starts on wake")
        )
    else:
        wake = Check(
            "wake",
            "Wake",
            "warn" if spec.wake else "info",
            "cron can't wake the computer; runs missed while asleep are skipped",
        )
    checks.append(wake)

    missing = [j for j in spec.jobs if not Path(j).is_file()]
    checks.append(
        Check("files", "Jobs folder", "bad", "Files missing", missing)
        if missing
        else Check(
            "files",
            "Jobs folder",
            "ok",
            f"{len(spec.jobs)} file{'' if len(spec.jobs) == 1 else 's'} reachable",
        )
    )

    first = next((s.profile for s in ins if s.label != "missing"), None)
    last = last_success(first, spec.jobs) if first else None
    checks.append(
        Check(
            "last",
            "Last successful run",
            "ok" if last else "warn",
            datetime.fromtimestamp(last).strftime("%Y-%m-%d %H:%M") if last else "None yet",
        )
    )

    try:
        nxt = CronExpr.parse(spec.cron).next_runs(now or datetime.now(), 5)
        checks.append(
            Check(
                "next",
                "Next runs",
                "info" if nxt else "warn",
                describe(spec.cron) if nxt else "None in five years",
                [t.strftime("%a %d %b %Y, %H:%M") for t in nxt],
            )
        )
    except CronError as e:
        checks.append(Check("next", "Next runs", "bad", str(e)))
    return checks


def overall(checks: list[Check]) -> str:
    statuses = {c.status for c in checks}
    return "bad" if "bad" in statuses else "warn" if "warn" in statuses else "ok"
