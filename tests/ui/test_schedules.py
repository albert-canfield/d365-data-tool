from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from conftest import TOKEN
from onboarding_fixtures import mem_keyring  # noqa: F401

from d365tool.schedule import install as inst
from d365tool.schedule.spec import ScheduleSpec, build_command, list_specs, load_spec, save_spec
from d365tool.ui import schedules as sched

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}
EXE = ["/usr/local/bin/d365"]


class FakeOS:
    """Records process calls and keeps a user crontab in memory."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.crontab = ""
        self.launched: list[tuple[list[str], Path]] = []

    def run(self, argv, input=None, check=False, **kw):
        self.calls.append(list(argv))
        if argv[:2] == ["crontab", "-l"]:
            return subprocess.CompletedProcess(argv, 0, self.crontab, "")
        if argv[:2] == ["crontab", "-"]:
            self.crontab = input or ""
        return subprocess.CompletedProcess(argv, 0, "", "")

    def launch(self, argv, out):
        self.launched.append((list(argv), out))
        return 4242

    def writes(self) -> list[list[str]]:
        return [c for c in self.calls if c[:2] == ["crontab", "-"] or "bootstrap" in c]


@pytest.fixture(autouse=True)
def fake_os(monkeypatch, tmp_path):
    fake = FakeOS()
    monkeypatch.setattr(sched, "RUNNER", fake.run)
    monkeypatch.setattr(sched, "LAUNCHER", fake.launch)
    monkeypatch.setattr(sched, "OS_NAME", "linux")
    monkeypatch.setattr(sched, "EXE", EXE)
    monkeypatch.setattr(inst, "launch_agents_dir", lambda: tmp_path / "LaunchAgents")
    return fake


@pytest.fixture
def folder(jobs_dir):
    (jobs_dir / "contacts.yaml").write_text("job: contoso-contacts\nsteps: []\n")
    (jobs_dir / "flows").mkdir()
    (jobs_dir / "flows" / "nightly.yaml").write_text("flow: contoso-nightly\ntasks: []\n")
    (jobs_dir / "environments").mkdir()
    (jobs_dir / "environments" / "uat.yaml").write_text("params: {}\n")
    return jobs_dir


def form(**kw):
    base = {
        "csrf": TOKEN,
        "name": "nightly",
        "jobs": ["contacts.yaml", "flows/nightly.yaml"],
        "cron": "30 2 * * *",
        "profile": "dev",
        "env": "uat",
        "notify_when": "off",
        "action": "save",
    }
    return {**base, **kw}


def add(client, **kw):
    return client.post("/schedules/new", data=form(**kw), follow_redirects=False)


def test_nav_and_empty_list(client):
    r = client.get("/schedules")
    assert r.status_code == 200
    assert 'href="/schedules"' in r.text and "No schedules yet" in r.text


def test_form_offers_jobs_flows_envs_and_profiles(client, folder):
    r = client.get("/schedules/new")
    assert r.status_code == 200
    assert "contoso-contacts" in r.text and "contoso-nightly" in r.text
    assert 'value="flows/nightly.yaml"' in r.text and "sched-kind" in r.text and ">flow<" in r.text
    assert "<option >uat</option>" in r.text or ">uat</option>" in r.text
    assert ">dev</option>" in r.text
    assert "Every day at 02:00" in r.text  # default cron preview


def test_cron_preview(client):
    r = client.get("/schedules/cron-preview", params={"cron": "*/15 * * * *"})
    assert "Every 15 minutes" in r.text and r.text.count("<li>") == 5
    bad = client.get("/schedules/cron-preview", params={"cron": "61 * * * *"})
    assert "outside 0-59" in bad.text and "<li>" not in bad.text
    both = client.get("/schedules/cron-preview", params={"cron": "0 0 1 * 1"})
    assert "launchd" in both.text


def test_save_without_installing(client, folder, fake_os):
    r = add(client)
    assert r.status_code == 303 and r.headers["location"].startswith("/schedules?")
    spec = load_spec("nightly")
    assert spec.jobs == [
        str(folder.resolve() / "contacts.yaml"),
        str(folder.resolve() / "flows/nightly.yaml"),
    ]
    assert spec.env == "uat" and spec.profile == "dev" and spec.notify is None
    assert fake_os.writes() == []
    page = client.get("/schedules")
    assert "nightly" in page.text and 'aria-checked="false"' in page.text
    assert "Every day at 02:30" in page.text and "contoso-nightly" in page.text


def test_review_then_install(client, folder, fake_os):
    r = add(client, action="install")
    assert r.status_code == 303 and r.headers["location"].startswith("/schedules/nightly/install")
    preview = client.get(r.headers["location"])
    assert preview.status_code == 200
    assert "# d365tool:nightly" in preview.text and "30 2 * * *" in preview.text
    assert "run-all" in preview.text and "--env uat" in preview.text
    assert fake_os.writes() == []  # nothing installed by looking
    done = client.post("/schedules/nightly/install", data={"csrf": TOKEN}, follow_redirects=False)
    assert done.status_code == 303
    assert "# d365tool:nightly" in fake_os.crontab and "--env uat" in fake_os.crontab
    page = client.get("/schedules")
    assert 'aria-checked="true"' in page.text


def test_macos_preview_and_install(client, folder, fake_os, monkeypatch, tmp_path):
    monkeypatch.setattr(sched, "OS_NAME", "macos")
    add(client)
    preview = client.get("/schedules/nightly/install")
    assert "&lt;plist" in preview.text and "io.d365tool.nightly" in preview.text
    assert "launchctl bootstrap" in preview.text
    client.post("/schedules/nightly/install", data={"csrf": TOKEN})
    assert (tmp_path / "LaunchAgents" / "io.d365tool.nightly.plist").is_file()
    assert any("bootstrap" in c for c in fake_os.calls)


def test_plan_error_shown_without_install_button(client, folder, monkeypatch):
    monkeypatch.setattr(sched, "OS_NAME", "macos")
    add(client, cron="0 0 1 * 1")
    r = client.get("/schedules/nightly/install")
    assert (
        "launchd cannot combine" in r.text and 'action="/schedules/nightly/install"' not in r.text
    )


def test_edit(client, folder):
    add(client)
    created = load_spec("nightly").created_at
    page = client.get("/schedules/nightly/edit")
    assert page.status_code == 200 and 'value="30 2 * * *"' in page.text
    assert 'value="contacts.yaml" id="pick-1" checked' in page.text
    r = client.post(
        "/schedules/nightly/edit",
        data=form(
            name="ignored",
            jobs=["flows/nightly.yaml"],
            cron="0 6 * * 1",
            env="",
            notify_when="failure",
            webhook="https://hooks.contoso.com/x",
        ),
        follow_redirects=False,
    )
    assert r.status_code == 303
    spec = load_spec("nightly")
    assert [Path(j).name for j in spec.jobs] == ["nightly.yaml"] and spec.cron == "0 6 * * 1"
    assert spec.env is None and spec.created_at == created
    assert spec.notify and spec.notify.on == ["failure"] and spec.notify.webhook.endswith("/x")
    assert [s.name for s in list_specs()] == ["nightly"]
    assert "Mondays at 06:00" in client.get("/schedules").text


def test_edit_installed_goes_to_reinstall(client, folder):
    add(client)
    client.post("/schedules/nightly/install", data={"csrf": TOKEN})
    r = client.post("/schedules/nightly/edit", data=form(cron="0 3 * * *"), follow_redirects=False)
    assert r.headers["location"].startswith("/schedules/nightly/install")
    assert "Reinstall" in client.get(r.headers["location"]).text


def test_email_password_goes_to_keyring(client, folder, mem_keyring):  # noqa: F811
    r = add(
        client,
        notify_when="always",
        email_to="ops@contoso.com, data@contoso.com",
        email_from="d365@contoso.com",
        smtp_host="smtp.contoso.com",
        smtp_user="d365",
        smtp_password="s3cret",
    )
    assert r.status_code == 303
    spec = load_spec("nightly")
    em = spec.notify.email
    assert spec.notify.on == ["success", "failure"] and em.to == [
        "ops@contoso.com",
        "data@contoso.com",
    ]
    assert em.password_ref.startswith("keychain:") and "s3cret" in mem_keyring.data.values()
    assert "s3cret" not in spec.file().read_text()
    edit = client.get("/schedules/nightly/edit").text
    assert "stored" in edit and "s3cret" not in edit


@pytest.mark.parametrize(
    ("kw", "msg"),
    [
        ({"jobs": []}, "Pick at least one"),
        ({"cron": "61 * * * *"}, "outside 0-59"),
        ({"name": "bad name"}, "schedule names"),
        ({"jobs": ["../outside.yaml"]}, "inside the jobs folder"),
        ({"jobs": ["missing.yaml"]}, "does not exist"),
        ({"env": "prod"}, "environments/prod.yaml"),
        ({"profile": "nope"}, "nope"),
        ({"notify_when": "failure"}, "webhook URL or an email"),
        ({"notify_when": "failure", "webhook": "ftp://x"}, "https://"),
    ],
)
def test_validation(client, folder, kw, msg):
    r = add(client, **kw)
    assert r.status_code == 400 and msg in r.text
    assert list_specs() == []


def test_duplicate_name(client, folder):
    add(client)
    r = add(client)
    assert r.status_code == 400 and "already exists" in r.text


def test_remove_uninstalls(client, folder, fake_os):
    add(client)
    client.post("/schedules/nightly/install", data={"csrf": TOKEN})
    assert "d365tool:nightly" in fake_os.crontab
    confirm = client.get("/schedules/nightly/confirm-delete")
    assert 'hx-post="/schedules/nightly/delete"' in confirm.text
    r = client.post("/schedules/nightly/delete", headers=HX)
    assert r.headers["HX-Redirect"].startswith("/schedules?")
    assert list_specs() == [] and "d365tool:nightly" not in fake_os.crontab


def test_uninstall_keeps_spec(client, folder, fake_os):
    add(client)
    client.post("/schedules/nightly/install", data={"csrf": TOKEN})
    r = client.post("/schedules/nightly/uninstall", data={"csrf": TOKEN}, follow_redirects=False)
    assert r.status_code == 303
    assert "d365tool:nightly" not in fake_os.crontab and load_spec("nightly")


def test_run_now_starts_scheduler_command(client, folder, fake_os):
    add(client)
    r = client.post("/schedules/nightly/run", headers=H)
    assert "Started nightly" in r.text and "4242" in r.text
    ((argv, out),) = fake_os.launched
    assert argv == build_command(load_spec("nightly"), EXE)
    assert argv[argv.index("--env") + 1] == "uat"
    assert out.name == "nightly.log.out"


def test_log(client, folder):
    add(client)
    assert "No log yet" in client.get("/schedules/nightly/log").text
    from d365tool.schedule.spec import log_path

    log_path("nightly").parent.mkdir(parents=True, exist_ok=True)
    log_path("nightly").write_text("run 1 ok\n")
    assert "run 1 ok" in client.get("/schedules/nightly/log").text


def test_csrf_required(client, folder, fake_os):
    bad = form(csrf="nope")
    assert client.post("/schedules/new", data=bad).status_code == 403
    assert list_specs() == []
    save_spec(ScheduleSpec(name="nightly", jobs=[str(folder / "contacts.yaml")], cron="0 2 * * *"))
    for path in ("install", "uninstall", "delete", "run", "edit"):
        r = client.post(f"/schedules/nightly/{path}", data={"csrf": "nope"})
        assert r.status_code == 403, path
    assert fake_os.writes() == []
    assert fake_os.launched == [] and load_spec("nightly")


def test_unknown_schedule_404(client):
    assert client.get("/schedules/nope/edit").status_code == 404
    assert client.get("/schedules/bad name/install").status_code == 404


@pytest.fixture
def cert_profile(profiles):
    from d365tool.config import AuthMode, Profile, load_profiles, save_profiles

    all_ = load_profiles()
    all_["contoso-cert"] = Profile(
        url="https://contoso.crm.dynamics.com",
        auth=AuthMode.CERTIFICATE,
        tenant="t",
        client_id="c",
        cert_path="/home/ops/contoso.pem",
    )
    save_profiles(all_)


def test_form_has_unattended_options(client, folder, monkeypatch):
    monkeypatch.setattr(sched, "OS_NAME", "windows")
    r = client.get("/schedules/new")
    assert 'name="unattended"' in r.text and 'name="wake"' in r.text
    assert "Run whether I'm signed in or not" in r.text and "S4U" in r.text


def test_unattended_needs_unattended_sign_in(client, folder, cert_profile):
    bad = add(client, unattended="1")
    assert bad.status_code == 400 and "certificate" in bad.text and list_specs() == []
    ok = add(client, unattended="1", wake="1", profile="contoso-cert")
    assert ok.status_code == 303
    spec = load_spec("nightly")
    assert spec.unattended and spec.wake
    page = client.get("/schedules/nightly/edit").text
    assert 'name="unattended" value="1" checked' in page and 'name="wake" value="1" checked' in page


def test_windows_preview_s4u_and_wake(client, folder, cert_profile, fake_os, monkeypatch):
    monkeypatch.setattr(sched, "OS_NAME", "windows")
    add(client, unattended="1", wake="1", profile="contoso-cert")
    r = client.get("/schedules/nightly/install")
    assert "&lt;LogonType&gt;S4U&lt;/LogonType&gt;" in r.text
    assert "&lt;WakeToRun&gt;true&lt;/WakeToRun&gt;" in r.text
    assert "no password is stored" in r.text and "Ready to run unattended?" in r.text
    client.post("/schedules/nightly/install", data={"csrf": TOKEN})
    assert any(c[:2] == ["schtasks", "/Create"] for c in fake_os.calls)


def test_macos_preview_wake_guidance(client, folder, monkeypatch, fake_os):
    monkeypatch.setattr(sched, "OS_NAME", "macos")
    add(client, wake="1")
    r = client.get("/schedules/nightly/install")
    assert "sudo pmset repeat wakeorpoweron MTWRFSU 02:25:00" in r.text
    assert not any("pmset" in " ".join(c) for c in fake_os.calls)


def test_list_shows_readiness_checklist(client, folder, cert_profile):
    add(client)
    add(client, name="unattended", unattended="1", profile="contoso-cert", jobs=["contacts.yaml"])
    page = client.get("/schedules").text
    assert "Ready to run unattended?" in page
    for key in ("signin", "logon", "wake", "files", "last", "next"):
        assert f'data-check="{key}"' in page
    assert "Needs your signed-in session" in page and "Works without you signed in" in page
    assert "needs attention" in page and "None yet" in page


def toggle(client, state, name="nightly", view="row"):
    return client.post(f"/schedules/{name}/toggle", data={"state": state, "view": view}, headers=HX)


def test_new_schedule_starts_off_and_toggle_installs(client, folder, fake_os):
    add(client)
    assert load_spec("nightly").enabled is False
    page = client.get("/schedules").text
    assert 'role="switch"' in page and 'aria-checked="false"' in page
    assert "paused" in page
    r = toggle(client, "on")
    assert r.status_code == 200 and 'aria-checked="true"' in r.text and "<tr" in r.text
    assert "# d365tool:nightly" in fake_os.crontab
    assert load_spec("nightly").enabled is True


def test_toggle_off_keeps_definition_and_unschedules(client, folder, fake_os):
    add(client, cron="0 20 * * 6")
    toggle(client, "on")
    assert "d365tool:nightly" in fake_os.crontab
    r = toggle(client, "off")
    assert r.status_code == 200 and 'aria-checked="false"' in r.text
    assert "d365tool:nightly" not in fake_os.crontab
    spec = load_spec("nightly")
    assert spec.enabled is False and spec.cron == "0 20 * * 6" and len(spec.jobs) == 2
    assert [s.name for s in list_specs()] == ["nightly"]


def test_state_survives_reload(client, folder, fake_os):
    add(client, cron="0 20 * * 6")
    toggle(client, "on")
    page = client.get("/schedules").text
    assert 'aria-checked="true"' in page and ">On<" in page
    assert "20:00" in page and "paused" not in page
    toggle(client, "off")
    page = client.get("/schedules").text
    assert 'aria-checked="false"' in page and ">Off<" in page and "paused" in page
    toggle(client, "on")
    assert "d365tool:nightly" in fake_os.crontab
    assert 'aria-checked="true"' in client.get("/schedules").text


def test_toggle_switch_view_on_edit_page(client, folder, fake_os):
    add(client)
    edit = client.get("/schedules/nightly/edit").text
    assert 'role="switch"' in edit and 'aria-checked="false"' in edit
    r = toggle(client, "on", view="switch")
    assert 'aria-checked="true"' in r.text and "<tr" not in r.text
    assert 'aria-checked="true"' in client.get("/schedules/nightly/edit").text


def test_editing_an_off_schedule_keeps_it_off(client, folder, fake_os):
    add(client)
    r = client.post("/schedules/nightly/edit", data=form(cron="0 21 * * 6"), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/schedules?")
    assert fake_os.writes() == [] and load_spec("nightly").enabled is False


def test_toggle_needs_csrf_and_known_name(client, folder, fake_os):
    add(client)
    assert client.post("/schedules/nightly/toggle", data={"state": "on"}).status_code in (400, 403)
    assert "d365tool:nightly" not in fake_os.crontab
    assert toggle(client, "on", name="nope").status_code == 404


def test_toggle_failure_is_reported_and_state_kept(client, folder, fake_os, monkeypatch):
    add(client)

    def boom(*a, **k):
        raise OSError("scheduler unavailable")

    monkeypatch.setattr(inst, "install", boom)
    r = toggle(client, "on")
    assert "scheduler unavailable" in r.text and 'aria-checked="false"' in r.text
    assert load_spec("nightly").enabled is False
