"""Per-environment sign-in state and "Sign in again" with the environment's own settings."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from d365tool import auth
from d365tool.config import AuthMode, ConfigError, Profile
from d365tool.ui import onboarding_profiles as op

if TYPE_CHECKING:
    from d365tool.ui.app import UI
    from d365tool.ui.onboarding import SignInTasks

CHECK_SECONDS = 20
VIEWS = ("row", "edit", "run", "task")
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _slot(v: Any, default: str = "") -> str:
    v = str(v or "")
    return v if _ID.fullmatch(v) else default


def _view(v: Any) -> str:
    v = str(v or "")
    return v if v in VIEWS else "row"


async def check(prof: Profile) -> auth.SignInState:
    """The profile's sign-in state, off the event loop and within a time limit."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(auth.signin_state, prof), CHECK_SECONDS)
    except TimeoutError:
        return auth.SignInState("unknown", "Couldn't check the sign-in in time.")
    except (ConfigError, OSError) as e:
        return auth.SignInState("unknown", f"Couldn't check the sign-in: {e}")


class SignInAgain:
    def __init__(self, ui: UI, tasks: SignInTasks) -> None:
        self.ui = ui
        self.tasks = tasks

    def routes(self) -> list[Route]:
        return [
            Route("/connections/{name}/signin-state", self.state),
            Route("/connections/{name}/signin", self.start, methods=["POST"]),
        ]

    async def state(self, request: Request) -> Response:
        q = request.query_params
        view = "edit" if q.get("view") == "edit" else "row"
        i = _slot(q.get("i"), "edit")
        try:
            name, prof = self.ui.resolve(request.path_params["name"])
        except ConfigError as e:
            return self.ui.render(
                request, "_signin_state.html", n=None, s=None, error=str(e), i=i, view=view
            )
        s = await check(prof)
        last = None if prof.from_env else op.last_test(name)
        return self.ui.render(
            request,
            "_signin_state.html",
            n=name,
            p=prof,
            s=s,
            last=last,
            error=None,
            i=i,
            view=view,
        )

    async def start(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        try:
            name, prof = self.ui.resolve(request.path_params["name"])
        except ConfigError as e:
            return self.ui.render(request, "_test_msg.html", ok=False, message=str(e))
        if prof.auth not in auth.INTERACTIVE_MODES:
            return self.ui.render(
                request, "_test_msg.html", ok=False, message=auth.no_sign_in_reason(prof)
            )
        mode = str(form.get("mode") or prof.auth.value)
        if mode not in (AuthMode.BROWSER.value, AuthMode.DEVICE_CODE.value):
            mode = prof.auth.value
        settings = auth.profile_sign_in(prof)
        then = {
            "view": _view(form.get("view")),
            "i": _slot(form.get("i"), "edit"),
            "run": _slot(form.get("run")),
            "resumable": "1" if str(form.get("resumable") or "") == "1" else "",
        }
        task = self.tasks.start(
            mode,
            settings.pop("client_id"),
            settings.pop("tenant"),
            settings.pop("cloud"),
            profile=name,
            then=then,
            sign_in_kwargs=settings,
        )
        return self.ui.render(request, "_signin_task.html", t=task)
