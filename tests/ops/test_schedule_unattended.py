from __future__ import annotations

import json
from datetime import datetime
from xml.etree import ElementTree as ET

import pytest

from d365tool.config import AuthMode, ConfigError, Profile, save_profiles
from d365tool.schedule import generate, install
from d365tool.schedule.cron import CronExpr
from d365tool.schedule.safety import check_argv, check_env, looks_secret
from d365tool.schedule.spec import ScheduleSpec
from d365tool.schedule.unattended import (
    overall,
    pmset_hint,
    readiness,
    require_unattended,
    schedule_profiles,
    sign_in,
)
from d365tool.store import open_store

EXE = ["/usr/local/bin/d365"]
URL = "https://contoso.crm.dynamics.com"
NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJjb250b3NvIn0.c2lnbmF0dXJlLXBhcnQ"


def prof(auth: AuthMode, **kw) -> Profile:
    return Profile(url=URL, auth=auth, tenant="t", client_id="c", **kw)


PROFILES = {
    "cert": prof(AuthMode.CERTIFICATE, cert_path="/home/ops/contoso.pem"),
    "certpw": prof(
        AuthMode.CERTIFICATE, cert_path="/x.pfx", cert_password_ref="keychain:d365tool/pfx"
    ),
    "mi": prof(AuthMode.MANAGED_IDENTITY),
    "wi": prof(AuthMode.WORKLOAD_IDENTITY, federated_token_file="/var/run/token"),
    "wienv": prof(AuthMode.WORKLOAD_IDENTITY, federated_token_env="CONTOSO_FED"),
    "sp": prof(AuthMode.SERVICE_PRINCIPAL, secret_ref="keychain:d365tool/sp"),
    "browser": prof(AuthMode.BROWSER),
    "azcli": prof(AuthMode.AZCLI),
    "device": prof(AuthMode.DEVICE_CODE),
}


@pytest.fixture
def saved(home):
    save_profiles(PROFILES)


@pytest.fixture
def job(tmp_path):
    p = tmp_path / "jobs" / "contacts.yaml"
    p.parent.mkdir()
    p.write_text("job: contoso-contacts\nprofile: browser\n")
    return p


def spec(job, **kw) -> ScheduleSpec:
    base = {"name": "nightly", "jobs": [str(job)], "cron": "30 2 * * *", "profile": "cert"}
    return ScheduleSpec(**{**base, **kw})


@pytest.mark.parametrize(
    ("name", "ok"),
    [
        ("cert", True),
        ("mi", True),
        ("wi", True),
        ("certpw", False),
        ("wienv", False),
        ("sp", False),
        ("browser", False),
        ("azcli", False),
        ("device", False),
    ],
)
def test_sign_in_rules(name, ok):
    assert sign_in(name, PROFILES[name]).ok is ok


def test_sign_in_missing_and_from_env():
    assert sign_in("x", None).label == "missing"
    p = prof(AuthMode.CERTIFICATE, cert_path="/c.pem")
    p.from_env = True
    assert not sign_in("e", p).ok


def test_schedule_profiles(job, tmp_path):
    profiles = {**PROFILES, "cert": prof(AuthMode.CERTIFICATE, cert_path="/c", multiplex=["mi"])}
    assert schedule_profiles(spec(job), profiles) == ["cert", "mi"]
    assert schedule_profiles(spec(job, profile=None), profiles) == ["browser"]
    placeholder = tmp_path / "jobs" / "p.yaml"
    placeholder.write_text("job: p\nprofile: <set me>\n")
    only = {"default": PROFILES["mi"]}
    assert schedule_profiles(spec(placeholder, profile=None), only) == ["default"]


def test_require_unattended(job):
    require_unattended(spec(job), PROFILES)
    with pytest.raises(ConfigError, match="certificate"):
        require_unattended(spec(job, profile="browser"), PROFILES)
    with pytest.raises(ConfigError, match="browser"):
        require_unattended(spec(job, profile=None), PROFILES)


def test_task_xml_principal_and_wake():
    expr = CronExpr.parse("30 2 * * *")
    plain = ET.fromstring(generate.task_xml("n", EXE, expr, env={}).split("\n", 1)[1])
    assert plain.find("t:Principals", NS) is None
    assert plain.find("t:Settings/t:WakeToRun", NS) is None
    xml = generate.task_xml("n", EXE, expr, env={}, unattended=True, wake=True, user="CONTOSO\\ops")
    root = ET.fromstring(xml.split("\n", 1)[1])
    p = root.find("t:Principals/t:Principal", NS)
    assert p.get("id") == "Author" and p.find("t:LogonType", NS).text == "S4U"
    assert p.find("t:UserId", NS).text == "CONTOSO\\ops"
    assert root.find("t:Settings/t:WakeToRun", NS).text == "true"
    assert root.find("t:Actions", NS).get("Context") == "Author"


def test_plan_install_unattended(saved, job, monkeypatch):
    monkeypatch.setenv("USERDOMAIN", "CONTOSO")
    monkeypatch.setenv("USERNAME", "ops")
    plan = install.plan_install(spec(job, unattended=True, wake=True), "windows", EXE)
    assert "<LogonType>S4U</LogonType>" in plan.content and "CONTOSO\\ops" in plan.content
    assert "<WakeToRun>true</WakeToRun>" in plan.content and any("S4U" in n for n in plan.notes)
    with pytest.raises(ConfigError, match="signed out"):
        install.plan_install(spec(job, profile="sp", unattended=True), "windows", EXE)
    mac = install.plan_install(spec(job, unattended=True, wake=True), "macos", EXE)
    assert any("LaunchDaemon" in n for n in mac.notes)
    assert any("pmset repeat wakeorpoweron MTWRFSU 02:25:00" in n for n in mac.notes)
    linux = install.plan_install(spec(job, wake=True), "linux", EXE)
    assert any("can't wake" in n for n in linux.notes)
    assert install.plan_install(spec(job), "linux", EXE).notes == []


def test_pmset_hint():
    assert pmset_hint("30 2 * * *") == "sudo pmset repeat wakeorpoweron MTWRFSU 02:25:00"
    assert pmset_hint("2 0 * * 1") == "sudo pmset repeat wakeorpoweron U 23:57:00"
    assert pmset_hint("0 6 * * 1-5") == "sudo pmset repeat wakeorpoweron MTWRF 05:55:00"
    assert pmset_hint("*/15 * * * *") is None and pmset_hint("0 0 1 * *") is None


@pytest.mark.parametrize(
    "value",
    [
        JWT,
        "Server=sql.contoso.com;Database=crm;User Id=sa;Password=hunter2",
        "client_secret=abc",
        "-----BEGIN PRIVATE KEY-----",
        "Q2xpZW50U2VjcmV0Rm9yQ29udG9zbw8Q~xYz+Aq9vK3mN7pR2",
    ],
)
def test_looks_secret(value):
    assert looks_secret(value)


@pytest.mark.parametrize(
    "value",
    [
        "/Users/ops/Library/Mobile Documents/com~apple~CloudDocs/jobs/contacts.yaml",
        "/tmp/370a5974-17a8-4b1f-80cd-6b505d3cd28d/scratchpad/home",
        "C:\\Users\\ops\\AppData\\Local\\d365tool\\schedule-logs\\nightly.log",
        "contoso-uat",
        "/tmp/-Users-ops-Library-Mobile-Documents-com-apple-CloudDocs-DEV-Contoso-D365-Tool/x",
        "C:\\Users\\ops\\AppData\\Local\\Packages\\Microsoft.WindowsTerminal_8wekyb3d8bbwe",
        "--log-file",
        "run-all",
    ],
)
def test_not_secret(value):
    assert not looks_secret(value)


def test_check_env_and_argv():
    assert check_env({"D365TOOL_HOME": "/home/ops/.d365tool"})
    for key in ("CLIENT_SECRET", "DB_PASSWORD", "D365_TOKEN", "API_KEY", "pwd"):
        with pytest.raises(ConfigError, match="secret"):
            check_env({key: "x"})
    with pytest.raises(ConfigError):
        check_env({"D365TOOL_HOME": JWT})
    with pytest.raises(ConfigError):
        check_argv([*EXE, "run-all", "--profile", JWT])


def test_generators_refuse_secrets(monkeypatch):
    expr = CronExpr.parse("0 2 * * *")
    with pytest.raises(ConfigError):
        generate.task_xml("n", EXE, expr, env={"MY_SECRET": "x"})
    with pytest.raises(ConfigError):
        generate.crontab_line("n", [*EXE, "Password=x"], expr, "/l/n.log")
    monkeypatch.setenv("D365TOOL_HOME", JWT)
    with pytest.raises(ConfigError):
        generate.launchd_plist("n", EXE, expr, "/l/n.log")


@pytest.mark.parametrize("os_name", ["macos", "linux", "windows"])
def test_artefacts_hold_no_secrets(saved, job, os_name):
    s = spec(job, profile="sp", env="uat")
    plan = install.plan_install(s, os_name, EXE)
    assert "keychain:" not in plan.content and not looks_secret(plan.content)


def test_readiness(saved, job):
    now = datetime(2026, 1, 5, 12, 0)
    checks = {
        c.key: c for c in readiness(spec(job, unattended=True, wake=True), "windows", now=now)
    }
    assert checks["signin"].status == "ok" and checks["logon"].status == "ok"
    assert "S4U" in checks["logon"].detail and checks["wake"].status == "ok"
    assert checks["files"].status == "ok" and checks["last"].status == "warn"
    assert checks["next"].items[0] == "Tue 06 Jan 2026, 02:30" and len(checks["next"].items) == 5

    interactive = {c.key: c for c in readiness(spec(job, profile="browser"), "macos", now=now)}
    assert interactive["signin"].status == "warn" and interactive["logon"].status == "warn"
    blocked = readiness(spec(job, profile="browser", unattended=True), "linux", now=now)
    assert overall(blocked) == "bad"
    gone = readiness(spec(job.parent / "gone.yaml"), "linux", now=now)
    assert {c.key: c.status for c in gone}["files"] == "bad"

    mac_wake = {c.key: c for c in readiness(spec(job, wake=True), "macos", now=now)}
    assert "pmset" in mac_wake["wake"].items[0]


def test_last_success_reads_orchestration_runs(saved, job):
    with open_store("cert") as store:
        dry = store.start_run("orchestration", "1 jobs")
        store.finish_run(dry, "ok", detail=json.dumps({"jobs": [str(job)], "dry_run": True}))
        other = store.start_run("orchestration", "1 jobs")
        store.finish_run(other, "ok", detail=json.dumps({"jobs": ["/x.yaml"], "dry_run": False}))
    checks = {c.key: c for c in readiness(spec(job), "linux")}
    assert checks["last"].status == "warn"
    with open_store("cert") as store:
        good = store.start_run("orchestration", "1 jobs")
        store.finish_run(good, "ok", detail=json.dumps({"jobs": [str(job)], "dry_run": False}))
    checks = {c.key: c for c in readiness(spec(job), "linux")}
    assert checks["last"].status == "ok" and checks["last"].detail.startswith("20")
