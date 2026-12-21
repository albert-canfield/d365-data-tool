"""Schedules page: list, add/edit, preview-then-install, remove and run-now for OS schedules."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from d365tool.config import (
    ConfigError,
    is_secret_ref,
    load_profiles,
    secret_ref_for,
    store_secret,
)
from d365tool.notify import NotifyConfig
from d365tool.notify.core import EmailSettings
from d365tool.schedule import install as inst
from d365tool.schedule.cron import CronError, CronExpr, describe
from d365tool.schedule.spec import (
    ScheduleSpec,
    build_command,
    check_name,
    delete_spec,
    list_specs,
    load_spec,
    log_path,
    save_spec,
    spec_path,
)
from d365tool.schedule.unattended import overall, readiness, require_unattended
from d365tool.ui.cloud import off_loop
from d365tool.ui.workspace import JobEntry, PathError

if TYPE_CHECKING:
    from d365tool.ui.app import UI
    from d365tool.ui.designer import Designer

Launcher = Callable[[list[str], Path], int]

PREVIEW_RUNS = 5
LOG_TAIL = 200


def launch_detached(argv: list[str], out: Path) -> int:
    """Start `argv` in the background, appending its output to `out`; returns the pid."""
    out.parent.mkdir(parents=True, exist_ok=True)
    kw: dict[str, Any] = {}
    if sys.platform == "win32":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kw["start_new_session"] = True
    with out.open("ab") as fh:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, **kw)
    return proc.pid


# Process hooks; tests replace these so nothing reaches the OS scheduler or starts a process.
RUNNER: inst.Runner = subprocess.run
LAUNCHER: Launcher = launch_detached
OS_NAME: str | None = None
EXE: list[str] | None = None


def next_runs(cron: str, count: int = PREVIEW_RUNS) -> list[datetime]:
    return CronExpr.parse(cron).next_runs(datetime.now(), count)


def _lines(text: str) -> list[str]:
    return [s for s in (x.strip() for x in text.replace("\n", ",").split(",")) if s]


class Schedules:
    def __init__(
        self,
        ui: UI,
        designer: Designer,
        *,
        run: inst.Runner | None = None,
        launch: Launcher | None = None,
        os_name: str | None = None,
        exe: list[str] | None = None,
    ) -> None:
        self.ui = ui
        self.designer = designer
        self._run = run
        self._launch = launch
        self._os = os_name
        self._exe = exe

    @property
    def run(self) -> inst.Runner:
        return self._run or RUNNER

    @property
    def launch(self) -> Launcher:
        return self._launch or LAUNCHER

    @property
    def os_name(self) -> str:
        return self._os or OS_NAME or inst.current_os()

    @property
    def exe(self) -> list[str] | None:
        return self._exe or EXE

    def routes(self) -> list[Route]:
        return [
            Route("/schedules", self.index),
            Route("/schedules/new", self.form_page, methods=["GET", "POST"]),
            Route("/schedules/cron-preview", self.cron_preview),
            Route("/schedules/{name}/edit", self.form_page, methods=["GET", "POST"]),
            Route("/schedules/{name}/install", self.install_page, methods=["GET", "POST"]),
            Route("/schedules/{name}/uninstall", self.uninstall, methods=["POST"]),
            Route("/schedules/{name}/toggle", self.toggle, methods=["POST"]),
            Route("/schedules/{name}/confirm-delete", self.confirm_delete),
            Route("/schedules/{name}/delete", self.delete, methods=["POST"]),
            Route("/schedules/{name}/run", self.run_now, methods=["POST"]),
            Route("/schedules/{name}/log", self.log),
        ]

    # helpers

    def _spec(self, request: Request) -> ScheduleSpec:
        name = request.path_params["name"]
        try:
            return load_spec(check_name(name))
        except ConfigError as e:
            raise HTTPException(404, str(e)) from e

    def _entries(self) -> list[JobEntry]:
        ws = self.designer.ws
        return [e for e in [*ws.all_jobs(), *ws.all_flows()] if not e.error]

    def _by_path(self) -> dict[str, JobEntry]:
        out: dict[str, JobEntry] = {}
        for e in self._entries():
            try:
                out[str(self.designer.ws.resolve(e.ref))] = e
            except PathError:
                continue
        return out

    def _installed(self, name: str) -> bool | None:
        try:
            return inst.is_installed(name, os_name=self.os_name, run=self.run)
        except (OSError, subprocess.SubprocessError):
            return None

    def _targets(self, spec: ScheduleSpec, by_path: dict[str, JobEntry]) -> list[dict[str, Any]]:
        out = []
        for j in spec.jobs:
            e = by_path.get(j)
            out.append(
                {
                    "path": j,
                    "name": e.name if e else Path(j).name,
                    "kind": e.kind if e else "file",
                    "ref": e.ref if e else None,
                    "missing": not Path(j).exists(),
                }
            )
        return out

    def _profiles(self) -> list[str]:
        try:
            return list(load_profiles())
        except ConfigError:
            return []

    # pages

    async def index(self, request: Request) -> Response:
        rows = await off_loop(self._index_rows)
        return self.ui.render(
            request,
            "schedules.html",
            rows=rows,
            msg=request.query_params.get("msg"),
            os_label=_os_label(self.os_name),
        )

    def _index_rows(self) -> list[dict[str, Any]]:
        by_path = self._by_path()
        return [self._row(s, by_path) for s in list_specs()]

    def _row(self, s: ScheduleSpec, by_path: dict[str, JobEntry]) -> dict[str, Any]:
        installed = self._installed(s.name)
        # The OS scheduler is the truth for "on"; the saved flag is used if it can't be asked.
        on = installed if installed is not None else s.enabled
        try:
            nxt: datetime | None = next_runs(s.cron, 1)[0] if on else None
        except (CronError, IndexError):
            nxt = None
        checks = readiness(s, self.os_name)
        last = next((c for c in checks if c.key == "last"), None)
        return {
            "s": s,
            "targets": self._targets(s, by_path),
            "human": describe(s.cron),
            "on": on,
            "next": nxt,
            "installed": installed,
            "checks": checks,
            "ready": overall(checks),
            "last": last.detail if last and last.status == "ok" else None,
        }

    def _form_values(self, spec: ScheduleSpec | None) -> dict[str, Any]:
        if spec is None:
            return {"cron": "0 2 * * *", "jobs": [], "notify_when": "off", "smtp_port": "587"}
        n = spec.notify
        when = "off"
        if n:
            when = "always" if len(set(n.on)) > 1 else n.on[0] if n.on else "off"
        em = n.email if n else None
        return {
            "name": spec.name,
            "jobs": list(spec.jobs),
            "cron": spec.cron,
            "profile": spec.profile or "",
            "env": spec.env or "",
            "notify_when": when,
            "webhook": (n.webhook if n else None) or "",
            "email_to": ", ".join(em.to) if em else "",
            "smtp_host": em.smtp_host if em else "",
            "smtp_port": str(em.smtp_port) if em else "587",
            "email_from": em.sender if em else "",
            "smtp_user": (em.username if em else None) or "",
            "password_stored": bool(em and em.password_ref),
            "unattended": "1" if spec.unattended else "",
            "wake": "1" if spec.wake else "",
        }

    async def _render_form(
        self,
        request: Request,
        editing: ScheduleSpec | None,
        values: dict[str, Any],
        error: str | None = None,
        status: int = 200,
    ) -> Response:
        ws = self.designer.ws
        entries, environments = await off_loop(lambda: (self._entries(), ws.environments()))
        options = []
        for e in entries:
            try:
                path = str(ws.resolve(e.ref))
            except PathError:
                continue
            options.append({"value": e.ref, "path": path, "name": e.name, "kind": e.kind, "e": e})
        known = {o["path"] for o in options}
        extra = [j for j in (editing.jobs if editing else []) if j not in known]
        selected = set(values.get("jobs") or [])
        for o in options:
            o["checked"] = o["value"] in selected or o["path"] in selected
        cron = str(values.get("cron") or "")
        sw_on = None
        if editing:
            inst_now = await off_loop(self._installed, editing.name)
            sw_on = editing.enabled if inst_now is None else inst_now
        return self.ui.render(
            request,
            "schedules.html",
            status=status,
            mode="form",
            editing=editing.name if editing else None,
            sw=editing,
            sw_on=sw_on,
            v=values,
            options=options,
            extra=[
                {"value": j, "checked": j in selected, "missing": not Path(j).exists()}
                for j in extra
            ],
            environments=environments,
            profile_names=self._profiles(),
            root=str(ws.root),
            os_name=self.os_name,
            error=error,
            preview=self._preview(cron),
        )

    def _preview(self, cron: str) -> dict[str, Any]:
        try:
            expr = CronExpr.parse(cron)
        except CronError as e:
            return {
                "cron": cron,
                "error": str(e) if cron.strip() else None,
                "human": "",
                "runs": [],
            }
        warn = None
        if expr.both_day_fields_restricted:
            warn = (
                "Day of month and weekday are both set, so it runs on either."
                " launchd (macOS) cannot install this."
            )
        return {
            "cron": cron,
            "error": None,
            "human": describe(cron),
            "runs": expr.next_runs(datetime.now(), PREVIEW_RUNS),
            "warn": warn,
        }

    async def cron_preview(self, request: Request) -> Response:
        cron = request.query_params.get("cron", "")
        return self.ui.render(request, "_sched_cron.html", preview=self._preview(cron))

    async def form_page(self, request: Request) -> Response:
        editing = self._spec(request) if "name" in request.path_params else None
        if request.method == "GET":
            return await self._render_form(request, editing, self._form_values(editing))
        await self.ui.check_csrf(request)
        form = await request.form()
        values: dict[str, Any] = {k: str(v) for k, v in form.items() if k != "jobs"}
        values["jobs"] = [str(j) for j in form.getlist("jobs")]
        if editing:
            values["name"] = editing.name
            values["password_stored"] = bool(
                editing.notify and editing.notify.email and editing.notify.email.password_ref
            )
        try:
            spec = await off_loop(self._build, values, editing)
        except (ConfigError, CronError, PathError, ValueError) as e:
            return await self._render_form(request, editing, values, error=str(e), status=400)
        save_spec(spec)
        installed = bool(editing) and await off_loop(self._installed, spec.name)
        if values.get("action") == "install" or installed:
            note = "Saved. Reinstall to apply the changes." if installed else "Saved."
            return _see_other(f"/schedules/{quote(spec.name)}/install?" + urlencode({"msg": note}))
        note = (
            f"Saved {spec.name}. It stays off."
            if editing
            else f"Saved {spec.name}. It is off until you turn it on."
        )
        return _see_other("/schedules?" + urlencode({"msg": note}))

    def _build(self, v: dict[str, Any], editing: ScheduleSpec | None) -> ScheduleSpec:
        name = check_name(str(v.get("name") or "").strip())
        if editing is None and spec_path(name).exists():
            raise ConfigError(f"A schedule named '{name}' already exists.")
        ws = self.designer.ws
        allowed_extra = set(editing.jobs) if editing else set()
        jobs: list[str] = []
        for ref in v.get("jobs") or []:
            if ref in allowed_extra:
                path = ref
            else:
                p = ws.resolve(ref)
                if not p.is_file():
                    raise PathError(f"{ref} does not exist")
                path = str(p)
            if path not in jobs:
                jobs.append(path)
        if not jobs:
            raise ConfigError("Pick at least one job or flow to run.")
        expr = CronExpr.parse(str(v.get("cron") or ""))
        profile = str(v.get("profile") or "").strip() or None
        if profile and profile not in self._profiles():
            raise ConfigError(f"No environment connection named '{profile}'.")
        env = str(v.get("env") or "").strip() or None
        if env and env not in ws.environments():
            raise ConfigError(f"No environment file environments/{env}.yaml in the jobs folder.")
        spec = ScheduleSpec(
            name=name,
            jobs=jobs,
            cron=expr.text,
            profile=profile,
            env=env,
            notify=self._notify(v, name, editing),
            created_at=editing.created_at if editing else 0.0,
            enabled=editing.enabled if editing else False,
            unattended=v.get("unattended") == "1",
            wake=v.get("wake") == "1",
        )
        if spec.unattended:
            require_unattended(spec)
        return spec

    def _notify(
        self, v: dict[str, Any], name: str, editing: ScheduleSpec | None
    ) -> NotifyConfig | None:
        when = str(v.get("notify_when") or "off")
        if when == "off":
            return None
        on: list[Any] = {"failure": ["failure"], "success": ["success"]}.get(
            when, ["success", "failure"]
        )
        webhook = str(v.get("webhook") or "").strip() or None
        if webhook and not webhook.startswith(("https://", "http://")):
            raise ConfigError("The webhook URL must start with https://")
        to = _lines(str(v.get("email_to") or ""))
        email = None
        if to:
            host = str(v.get("smtp_host") or "").strip()
            sender = str(v.get("email_from") or "").strip()
            if not host or not sender:
                raise ConfigError("Email needs an SMTP server and a From address.")
            try:
                port = int(str(v.get("smtp_port") or "587"))
            except ValueError as e:
                raise ConfigError("The SMTP port must be a number.") from e
            user = str(v.get("smtp_user") or "").strip() or None
            old = editing.notify.email if editing and editing.notify else None
            ref = old.password_ref if old else None
            password = str(v.get("smtp_password") or "")
            if password:
                if is_secret_ref(password):
                    ref = password
                else:
                    ref = secret_ref_for(f"schedule-{name}-smtp")
                    store_secret(ref, password)
            email = EmailSettings(
                smtp_host=host,
                smtp_port=port,
                username=user,
                password_ref=ref if user else None,
                sender=sender,
                to=to,
            )
        if not webhook and not email:
            raise ConfigError("Notifications need a webhook URL or an email address.")
        return NotifyConfig(on=on, webhook=webhook, email=email)

    async def install_page(self, request: Request) -> Response:
        spec = self._spec(request)
        error = None
        if request.method == "POST":
            await self.ui.check_csrf(request)
            try:
                await off_loop(
                    lambda: inst.install(spec, os_name=self.os_name, exe=self.exe, run=self.run)
                )
            except subprocess.CalledProcessError as e:
                error = f"Install failed: {e.stderr or e}"
            except (OSError, ConfigError, CronError) as e:
                error = f"Install failed: {e}"
            else:
                spec.enabled = True
                save_spec(spec)
                return _see_other("/schedules?" + urlencode({"msg": f"Installed {spec.name}."}))
        try:
            plan: inst.Plan | None = inst.plan_install(spec, self.os_name, self.exe)
        except (ConfigError, CronError) as e:
            plan, error = None, error or str(e)
        return self.ui.render(
            request,
            "schedules.html",
            status=400 if error and request.method == "POST" else 200,
            mode="install",
            s=spec,
            plan=plan,
            command=build_command(spec, self.exe),
            human=describe(spec.cron),
            installed=await off_loop(self._installed, spec.name),
            os_label=_os_label(self.os_name),
            checks=readiness(spec, self.os_name),
            error=error,
            msg=request.query_params.get("msg"),
        )

    async def uninstall(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        spec = self._spec(request)
        try:
            await off_loop(lambda: inst.uninstall(spec.name, os_name=self.os_name, run=self.run))
        except (subprocess.CalledProcessError, OSError) as e:
            return _see_other("/schedules?" + urlencode({"msg": f"Uninstall failed: {e}"}))
        spec.enabled = False
        save_spec(spec)
        return _see_other(
            "/schedules?" + urlencode({"msg": f"Uninstalled {spec.name}. Its settings are kept."})
        )

    async def toggle(self, request: Request) -> Response:
        """Turn a schedule on (install) or off (uninstall); the definition and logs stay."""
        await self.ui.check_csrf(request)
        spec = self._spec(request)
        form = await request.form()
        want_on = str(form.get("state")) == "on"
        word = "on" if want_on else "off"
        error = None
        try:
            if want_on:
                await off_loop(
                    lambda: inst.install(spec, os_name=self.os_name, exe=self.exe, run=self.run)
                )
            else:
                await off_loop(
                    lambda: inst.uninstall(spec.name, os_name=self.os_name, run=self.run)
                )
        except subprocess.CalledProcessError as e:
            error = f"Could not turn {spec.name} {word}: {e.stderr or e}"
        except (OSError, ConfigError, CronError) as e:
            error = f"Could not turn {spec.name} {word}: {e}"
        else:
            spec.enabled = want_on
            save_spec(spec)
        if form.get("view") == "switch":
            on = await off_loop(self._installed, spec.name)
            return self.ui.render(
                request,
                "_sched_switch.html",
                s=spec,
                on=spec.enabled if on is None else on,
                view="switch",
                err=error,
            )
        row = await off_loop(lambda: self._row(spec, self._by_path()))
        return self.ui.render(request, "_sched_row.html", r=row, err=error)

    async def confirm_delete(self, request: Request) -> Response:
        spec = self._spec(request)
        return self.ui.render(
            request,
            "_confirm.html",
            message=f"Delete schedule '{spec.name}'? It is removed from the OS scheduler too.",
            action=f"/schedules/{quote(spec.name)}/delete",
            label="Delete",
        )

    async def delete(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        spec = self._spec(request)
        try:
            await off_loop(lambda: inst.uninstall(spec.name, os_name=self.os_name, run=self.run))
        except (subprocess.CalledProcessError, OSError) as e:
            return self.ui.error(request, f"Uninstall failed, nothing deleted: {e}")
        delete_spec(spec.name)
        url = "/schedules?" + urlencode({"msg": f"Deleted {spec.name}."})
        if request.headers.get("hx-request"):
            return Response(status_code=204, headers={"HX-Redirect": url})
        return _see_other(url)

    async def run_now(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        spec = self._spec(request)
        argv = build_command(spec, self.exe)
        out = Path(str(log_path(spec.name)) + ".out")
        try:
            pid = await off_loop(self.launch, argv, out)
        except OSError as e:
            return self.ui.render(request, "_sched_ran.html", s=spec, error=str(e))
        return self.ui.render(request, "_sched_ran.html", s=spec, pid=pid, out=str(out), error=None)

    async def log(self, request: Request) -> Response:
        spec = self._spec(request)
        parts = await off_loop(_log_parts, spec.name)
        return self.ui.render(request, "_sched_log.html", s=spec, parts=parts)


def _log_parts(name: str) -> list[dict[str, str]]:
    parts = []
    for p in (log_path(name), Path(str(log_path(name)) + ".out")):
        if p.is_file():
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-LOG_TAIL:]
            parts.append({"path": str(p), "text": "\n".join(lines)})
    return parts


def _os_label(os_name: str) -> str:
    return {"macos": "launchd", "linux": "crontab", "windows": "Task Scheduler"}.get(
        os_name, os_name
    )


def _see_other(url: str) -> Response:
    return RedirectResponse(url, status_code=303)
