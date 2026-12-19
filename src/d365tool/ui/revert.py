"""Revert a run from the app.

- `GET /runs/{id}/revert`: starts the dry run of the revert (nothing is written) and shows
  it as a task: per table what the revert would write and where, the records left alone
  and why, files, what was sent (can't be recalled), the review workbook, and the
  confirmation;
- `POST /runs/{id}/revert/confirm` (`confirm=1`, CSRF token, `plan=<revert dry run>`):
  writes the revert for real, refused on a read-only environment;
- `GET /runs/{id}/revert/task/{task}`: the task fragment (polled while it runs);
- `GET /runs/{id}/revert/workbook`: the revert review workbook of revert run `id`.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.routing import Route

from d365tool.config import ConfigError
from d365tool.store import open_store

if TYPE_CHECKING:
    from d365tool.ui.app import UI

log = logging.getLogger("d365tool.ui")
KEEP = 30
SHOWN = 50


@dataclass
class RevertTask:
    id: str
    run_id: int
    profile: str
    kind: str  # dry / real
    status: str = "running"  # running / done / refused / error
    report: dict[str, Any] | None = None
    error: str | None = None
    # Why the revert can't be written for real (read-only, ...), after a dry run.
    why_not: str | None = None
    revert_run: int | None = None
    events: list[str] = field(default_factory=list)
    started: float = field(default_factory=time.time)
    thread: threading.Thread | None = None

    @property
    def done(self) -> bool:
        return self.status != "running"


class RevertPage:
    def __init__(self, ui: UI) -> None:
        self.ui = ui
        self._tasks: dict[str, RevertTask] = {}
        self._lock = threading.Lock()

    def routes(self) -> list[Route]:
        return [
            Route("/runs/{run_id:int}/revert", self.page),
            Route("/runs/{run_id:int}/revert/confirm", self.confirm, methods=["POST"]),
            Route("/runs/{run_id:int}/revert/task/{task_id}", self.task),
            Route("/runs/{run_id:int}/revert/workbook", self.workbook),
        ]

    def _profile(self, request: Request) -> str:
        try:
            return self.ui.resolve(request.query_params.get("profile"))[0]
        except ConfigError as e:
            raise HTTPException(404, str(e)) from e

    def _start(self, run_id: int, profile: str, kind: str, plan_run: int | None) -> RevertTask:
        from d365tool.revert.service import (
            Connections,
            RevertRefused,
            check_writes,
            plan_of,
            revert_dry_run,
            revert_for_real,
        )

        with self._lock:
            busy = next(
                (t for t in self._tasks.values() if t.run_id == run_id and t.profile == profile
                 and not t.done),
                None,
            )  # fmt: skip
            if busy is not None:
                return busy
            task = RevertTask(secrets.token_hex(8), run_id, profile, kind)
            self._tasks[task.id] = task
            done = sorted((t for t in self._tasks.values() if t.done), key=lambda t: t.started)
            for t in done[: max(0, len(self._tasks) - KEEP)]:
                self._tasks.pop(t.id, None)
        factory = self.ui.client_factory

        def started(rev: int) -> None:
            task.revert_run = rev

        async def go() -> dict[str, Any]:
            with open_store(profile) as store:
                conns = Connections(client_factory=factory, stores={profile: store})
                try:
                    if kind == "dry":
                        rep = await revert_dry_run(
                            store, profile, run_id, conns=conns, on_event=task.events.append,
                            on_start=started,
                        )  # fmt: skip
                        if rep["status"] == "planned" and rep.get("has_work"):
                            try:
                                check_writes(plan_of(store, run_id, rep["run_id"])[1], conns)
                            except RevertRefused as e:
                                task.why_not = str(e)
                        elif rep["status"] == "planned":
                            task.why_not = "nothing to revert: every record and file is left alone"
                        return rep
                    return await revert_for_real(
                        store, profile, run_id, conns=conns, confirmed=True, plan_run=plan_run,
                        on_event=task.events.append, on_start=started,
                    )  # fmt: skip
                finally:
                    await conns.aclose()

        def target() -> None:
            try:
                task.report = asyncio.run(go())
                task.status = "done"
            except RevertRefused as e:
                task.error = str(e)
                task.status = "refused"
            except BaseException as e:  # noqa: BLE001 - shown on the page
                log.warning("revert of run %s failed", run_id, exc_info=e)
                task.error = f"{type(e).__name__}: {e}"
                task.status = "error"

        task.thread = threading.Thread(target=target, name=f"revert-{task.id}", daemon=True)
        task.thread.start()
        return task

    def _ctx(self, task: RevertTask) -> dict[str, Any]:
        rep = task.report or {}
        return {
            "t": task,
            "rep": rep,
            "skipped": (rep.get("skipped") or [])[:SHOWN],
            "more_skipped": max(0, len(rep.get("skipped") or []) - SHOWN),
            "results_bad": [
                r
                for s in rep.get("step_results") or []
                for r in s.get("results") or []
                if r.get("result") != "ok"
            ][:SHOWN],
        }

    async def page(self, request: Request) -> Response:
        """The dry run of the revert of a run, as a task with its confirmation."""
        run_id = int(request.path_params["run_id"])
        profile = self._profile(request)

        def check() -> dict[str, Any]:
            with open_store(profile) as store:
                run = store.get_run(run_id)
                if run is None:
                    raise HTTPException(404, f"No run {run_id}")
                return run

        from d365tool.ui.cloud import off_loop

        run = await off_loop(check)
        task = self._start(run_id, profile, "dry", None)
        return self.ui.render(request, "revert.html", profile=profile, run=run, **self._ctx(task))

    async def task(self, request: Request) -> Response:
        task = self._tasks.get(request.path_params["task_id"])
        if task is None or task.run_id != int(request.path_params["run_id"]):
            raise HTTPException(404, "No such revert")
        return self.ui.render(request, "_revert_task.html", profile=task.profile, **self._ctx(task))

    async def confirm(self, request: Request) -> Response:
        """Write the revert for real: needs `confirm=1` and the CSRF token."""
        form = await self.ui.check_csrf(request)
        run_id = int(request.path_params["run_id"])
        profile = self._profile(request)
        if str(form.get("confirm") or "") != "1":
            return self.ui.error(request, "Confirm first: a revert writes for real.")
        plan = str(form.get("plan") or "").strip()
        task = self._start(run_id, profile, "real", int(plan) if plan.isdigit() else None)
        return self.ui.render(request, "_revert_task.html", profile=profile, **self._ctx(task))

    async def workbook(self, request: Request) -> Response:
        from d365tool.revert.status import detail_of
        from d365tool.revert.workbook import WORKBOOK

        run_id = int(request.path_params["run_id"])
        profile = self._profile(request)
        with open_store(profile) as store:
            run = store.get_run(run_id)
        if run is None or run["kind"] != "revert":
            raise HTTPException(404, "No revert run")
        folder = detail_of(run).get("log_dir")
        path = Path(folder) / WORKBOOK if folder else None
        if path is None or not path.is_file():
            raise HTTPException(404, "No revert workbook")
        return FileResponse(path, filename=f"revert {run_id} - {WORKBOOK}")
