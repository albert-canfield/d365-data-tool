"""First-run welcome: Microsoft sign-in from the browser, environment discovery, first profile."""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from d365tool import auth
from d365tool.config import (
    AuthMode,
    ConfigError,
    Profile,
    ProfileKind,
    load_profiles,
    save_profiles,
)
from d365tool.ui import onboarding_discovery as disco
from d365tool.ui.onboarding_profiles import unique_name

if TYPE_CHECKING:
    from d365tool.ui.app import UI

KEEP_TASKS = 20
SKIP_COOKIE = "d365tool_skip_welcome"
WELCOME_EXEMPT = ("/welcome", "/static", "/data-connections", "/cloud")


@dataclass
class SignInTask:
    id: str
    mode: str
    client_id: str
    tenant: str | None
    cloud: str
    status: str = "running"  # running / done / error
    device: dict[str, str] | None = None
    username: str | None = None
    error: str | None = None
    started: float = 0.0
    thread: threading.Thread | None = None
    # Set for "Sign in again" on one environment: its name, the account it uses and where
    # the page shows the result (view, row id, run id).
    profile: str | None = None
    account: str | None = None
    then: dict[str, str] = field(default_factory=dict)

    @property
    def done(self) -> bool:
        return self.status != "running"

    def wait(self, timeout: float = 10) -> None:
        if self.thread is not None:
            self.thread.join(timeout)


def describe_auth_error(e: BaseException, account: str | None = None) -> str:
    msg = str(e).strip() or type(e).__name__
    if isinstance(e, auth.WrongAccountError):
        return msg
    if wrong := auth.wrong_account_message(msg, account):
        return wrong
    low = msg.lower()
    if "aadsts65001" in low or "consent" in low:
        return (
            "Your organisation hasn't approved this sign-in app. Ask an administrator, "
            "or use your own app registration (see 'Use your own app registration')."
        )
    if "aadsts700016" in low or "not found in the directory" in low:
        return "That app (client) id isn't registered in this tenant. Check the id and tenant."
    if "aadsts50011" in low or "redirect" in low and "mismatch" in low:
        return "The app registration needs the redirect URI http://localhost (Mobile and desktop)."
    if "timed out" in low or "timeout" in low:
        return "The sign-in wasn't finished in time. Try again."
    if "user canceled" in low or "access_denied" in low:
        return "The sign-in was cancelled."
    return f"Sign-in failed: {msg}"


class SignInTasks:
    """Interactive sign-ins, each in its own thread so the page can poll their progress."""

    def __init__(self) -> None:
        self._tasks: dict[str, SignInTask] = {}
        self._lock = threading.Lock()

    def get(self, task_id: str) -> SignInTask | None:
        return self._tasks.get(task_id)

    def start(
        self,
        mode: str,
        client_id: str,
        tenant: str | None,
        cloud: str,
        *,
        profile: str | None = None,
        then: dict[str, str] | None = None,
        sign_in_kwargs: dict[str, Any] | None = None,
    ) -> SignInTask:
        with self._lock:
            busy = next((t for t in self._tasks.values() if not t.done), None)
            # A code sign-in may start while a browser one waits (the browser didn't open).
            if (
                busy is not None
                and time.time() - busy.started < 360
                and (busy.mode == mode or mode != AuthMode.DEVICE_CODE.value)
            ):
                return busy
            task = SignInTask(
                id=secrets.token_hex(8),
                mode=mode,
                client_id=client_id,
                tenant=tenant,
                cloud=cloud,
                started=time.time(),
                profile=profile,
                account=(sign_in_kwargs or {}).get("expect_account"),
                then=dict(then or {}),
            )
            self._tasks[task.id] = task
            done = sorted((t for t in self._tasks.values() if t.done), key=lambda t: t.started)
            for t in done[: max(0, len(self._tasks) - KEEP_TASKS)]:
                self._tasks.pop(t.id, None)

        def prompt(uri: str, code: str, expires_on: Any) -> None:
            exp = expires_on.strftime("%H:%M") if isinstance(expires_on, datetime) else ""
            task.device = {"uri": uri, "code": code, "expires": exp}

        extra = {k: v for k, v in (sign_in_kwargs or {}).items() if v is not None}

        def target() -> None:
            try:
                record = auth.sign_in(
                    mode,
                    client_id=client_id,
                    tenant=tenant,
                    cloud=cloud,
                    prompt_callback=prompt,
                    **extra,
                )
                task.username = record.username
                task.status = "done"
            except BaseException as e:  # noqa: BLE001 - shown on the page
                task.error = describe_auth_error(e, task.account)
                task.status = "error"

        task.thread = threading.Thread(target=target, name=f"signin-{task.id}", daemon=True)
        task.thread.start()
        return task


def token_getter(client_id: str, username: str, cloud: str = "public") -> disco.TokenGetter:
    """Tokens from the saved sign-in only; never opens a browser from a web request."""
    record = auth.load_auth_record(client_id, username)
    if record is None:
        raise ConfigError("You're not signed in with that account any more. Sign in again.")
    cred = auth.interactive_credential(
        AuthMode.BROWSER,
        client_id=client_id,
        authority=auth.CLOUDS[cloud]["authority"],
        record=record,
        silent_only=True,
    )

    async def get(scope: str) -> str:
        try:
            tok = await asyncio.to_thread(cred.get_token, scope)
        except Exception as e:
            if type(e).__name__ == "AuthenticationRequiredError":
                raise ConfigError(
                    "This needs a fresh sign-in (or consent for this API). Sign in again."
                ) from None
            raise
        return str(tok.token)

    return get


def _cloud(v: Any) -> str:
    v = str(v or "public")
    return v if v in auth.CLOUDS else "public"


class Onboarding:
    def __init__(self, ui: UI) -> None:
        self.ui = ui
        self.tasks = SignInTasks()
        # Injected by tests (an httpx transport for the discovery and BC APIs).
        self.transport: Any = None

    def routes(self) -> list[Route]:
        return [
            Route("/welcome", self.welcome),
            Route("/welcome/skip", self.skip),
            Route("/welcome/signin", self.signin_start, methods=["POST"]),
            Route("/welcome/signin/{task_id}", self.signin_task),
            Route("/welcome/environments", self.environments),
            Route("/welcome/pick", self.pick, methods=["POST"]),
            Route("/welcome/forget", self.forget, methods=["POST"]),
            Route("/connections/bc/environments", self.bc_environments),
            Route("/connections/bc/companies", self.bc_companies),
        ]

    def _ctx(self) -> dict[str, Any]:
        return {
            "clouds": auth.CLOUDS,
            "default_client_id": auth.DEFAULT_PUBLIC_CLIENT_ID,
            "accounts": auth.list_accounts(),
        }

    async def welcome(self, request: Request) -> Response:
        try:
            has_profiles = bool(load_profiles())
        except ConfigError:
            has_profiles = True
        return self.ui.render(request, "welcome.html", has_profiles=has_profiles, **self._ctx())

    async def skip(self, request: Request) -> Response:
        resp = RedirectResponse("/connections/new", status_code=303)
        resp.set_cookie(SKIP_COOKIE, "1", httponly=True, samesite="strict")
        return resp

    async def signin_start(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        mode = str(form.get("mode") or "browser")
        if mode not in (AuthMode.BROWSER.value, AuthMode.DEVICE_CODE.value):
            raise HTTPException(400, "Unknown sign-in mode")
        client_id = str(form.get("client_id") or "").strip() or auth.DEFAULT_PUBLIC_CLIENT_ID
        tenant = str(form.get("tenant") or "").strip() or None
        task = self.tasks.start(mode, client_id, tenant, _cloud(form.get("cloud")))
        return self.ui.render(request, "_signin_task.html", t=task)

    async def signin_task(self, request: Request) -> Response:
        task = self.tasks.get(request.path_params["task_id"])
        if task is None:
            raise HTTPException(404, "No such sign-in")
        return self.ui.render(request, "_signin_task.html", t=task)

    async def environments(self, request: Request) -> Response:
        q = request.query_params
        client_id = q.get("client_id") or auth.DEFAULT_PUBLIC_CLIENT_ID
        username = q.get("username") or ""
        cloud = _cloud(q.get("cloud"))
        try:
            get = token_getter(client_id, username, cloud)
            envs = await disco.discover_environments(get, cloud, transport=self.transport)
        except Exception as e:
            return self.ui.render(
                request, "_environments.html", envs=[], error=_err(e), **_who(q, cloud)
            )
        taken = set(load_profiles())
        known = {p.url.lower(): n for n, p in load_profiles().items()}
        rows = []
        for env in envs:
            suggested = unique_name(env.name, taken)
            taken.add(suggested)
            rows.append(
                {"env": env, "suggested": suggested, "existing": known.get(env.url.lower())}
            )
        return self.ui.render(
            request, "_environments.html", envs=rows, error=None, **_who(q, cloud)
        )

    async def pick(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        name = str(form.get("name") or "").strip()
        client_id = str(form.get("client_id") or "").strip() or auth.DEFAULT_PUBLIC_CLIENT_ID
        username = str(form.get("username") or "").strip() or None
        from d365tool.ui.app import NAME_RE

        try:
            if not NAME_RE.match(name):
                raise ValueError("Name must be 1-64 letters, digits, '.', '_' or '-'.")
            profiles = load_profiles()
            if name in profiles:
                raise ValueError(f"A connection named '{name}' already exists.")
            prof = Profile(
                kind=ProfileKind.DATAVERSE,
                url=str(form.get("url") or ""),
                auth=AuthMode.BROWSER,
                tenant=str(form.get("tenant") or "").strip() or None,
                client_id=None if client_id == auth.DEFAULT_PUBLIC_CLIENT_ID else client_id,
                account=username,
            )
            profiles[name] = prof
            save_profiles(profiles)
            from d365tool.ui.shell import set_env_type

            set_env_type(name, str(form.get("env_type") or ""))
        except (ValueError, ConfigError, OSError) as e:
            return self.ui.error(request, str(e))
        from d365tool.ui.app import describe_error, whoami_info
        from d365tool.ui.onboarding_profiles import record_test

        info = None
        err = None
        try:
            info = await whoami_info(self.ui.client_factory, prof)
            record_test(name, True, f"Connected as {info.get('fullname') or info.get('user_id')}")
        except Exception as e:
            err = describe_error(e)
            record_test(name, False, err)
        resp = self.ui.render(
            request, "_welcome_done.html", name=name, prof=prof, info=info, test_error=err
        )
        return resp

    async def forget(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        auth.forget_account(str(form.get("client_id") or ""), str(form.get("username") or ""))
        return RedirectResponse("/welcome", status_code=303)

    def _bc_getter(self, request: Request) -> disco.TokenGetter:
        q = request.query_params
        client_id = q.get("client_id") or auth.DEFAULT_PUBLIC_CLIENT_ID
        username = q.get("account") or q.get("username") or ""
        if not username:
            accounts = [a for a in auth.list_accounts() if a["client_id"] == client_id]
            if not accounts:
                raise ConfigError("Sign in with Microsoft first (Welcome page) to list these.")
            username = accounts[0]["username"]
        return token_getter(client_id, username)

    async def bc_environments(self, request: Request) -> Response:
        try:
            items = await disco.bc_environments(self._bc_getter(request), transport=self.transport)
        except Exception as e:
            return self.ui.render(request, "_bc_options.html", what="environments", error=_err(e))
        opts = [(i["name"], f"{i['name']} ({i['type']}, {i['country']})") for i in items]
        return self.ui.render(
            request, "_bc_options.html", what="environments", options=opts, error=None
        )

    async def bc_companies(self, request: Request) -> Response:
        q = request.query_params
        tenant, env = q.get("tenant", "").strip(), q.get("environment", "").strip()
        if not (tenant and env):
            return self.ui.render(
                request,
                "_bc_options.html",
                what="companies",
                error="Enter the tenant id and environment first.",
            )
        try:
            items = await disco.bc_companies(
                self._bc_getter(request), tenant, env, transport=self.transport
            )
        except Exception as e:
            return self.ui.render(request, "_bc_options.html", what="companies", error=_err(e))
        opts = [(i["name"], i["display"]) for i in items]
        return self.ui.render(
            request, "_bc_options.html", what="companies", options=opts, error=None
        )


def _err(e: BaseException) -> str:
    if isinstance(e, ConfigError | disco.DiscoveryError):
        return str(e)
    if type(e).__module__.startswith(("azure", "msal")):
        return describe_auth_error(e)
    return f"{type(e).__name__}: {e}"


def _who(q: Any, cloud: str) -> dict[str, Any]:
    return {
        "client_id": q.get("client_id") or auth.DEFAULT_PUBLIC_CLIENT_ID,
        "username": q.get("username") or "",
        "cloud": cloud,
    }


class WelcomeRedirect:
    """Send page visits to /welcome while no connection exists (unless the user skipped)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "GET" and self._should(scope):
            await RedirectResponse("/welcome", status_code=302)(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _should(scope: Scope) -> bool:
        path = scope.get("path", "")
        if any(path == p or path.startswith(p + "/") for p in WELCOME_EXEMPT):
            return False
        if path.startswith("/connections/"):
            return False
        headers = dict(scope.get("headers") or [])
        if b"hx-request" in headers:
            return False
        if f"{SKIP_COOKIE}=1".encode() in headers.get(b"cookie", b""):
            return False
        try:
            return not load_profiles()
        except ConfigError:
            return False
