"""Solutions page: list, compare across environments, components, export, import, publish."""

from __future__ import annotations

import re
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import platformdirs
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.routing import Route

from d365tool.config import ConfigError, Profile, ProfileKind, data_dir, load_profiles
from d365tool.solutions import (
    EXPORT_SETTINGS,
    IMPORT_MODES,
    ImportFailed,
    ImportOptions,
    SolutionGuardError,
    check_write,
    diff_components,
    next_version,
    ops,
    read_manifest,
    write_refusal,
)
from d365tool.solutions.api import VERSION_RE, SolutionError
from d365tool.ui import shell
from d365tool.ui.cloud import off_loop
from d365tool.ui.limits import QUERY_SECONDS, RemoteTimeout, remote
from d365tool.ui.querytasks import QueryTask, QueryTasks

if TYPE_CHECKING:
    from d365tool.ui.app import UI

TOKEN_RE = re.compile(r"^[0-9a-f]{16}$")
UPLOAD_DIR = "solution-uploads"
UPLOAD_KEEP_SECONDS = 24 * 3600
MAX_UPLOAD = 500 * 1024 * 1024
MAX_COMPARE = 4


def _on(v: Any) -> bool:
    return str(v or "").lower() in ("1", "on", "true", "yes")


def default_export_folder() -> str:
    try:
        return platformdirs.user_downloads_dir()
    except Exception:  # noqa: BLE001 - any platform quirk: fall back to the home folder
        return str(Path.home())


class SolutionsPage:
    def __init__(self, ui: UI) -> None:
        self.ui = ui
        # Imports and exports keep running when the page is closed; never cancel on idle.
        self.tasks = QueryTasks(idle_seconds=float("inf"))
        self.poll = 2.0

    def routes(self) -> list[Route]:
        return [
            Route("/solutions", self.page),
            Route("/solutions/list", self.list_fragment),
            Route("/solutions/compare", self.compare_page),
            Route("/solutions/compare/matrix", self.compare_matrix),
            Route("/solutions/compare/components", self.compare_components),
            Route("/solutions/import", self.import_page),
            Route("/solutions/import/stage", self.stage, methods=["POST"]),
            Route("/solutions/import/run", self.run_import, methods=["POST"]),
            Route("/solutions/publish/confirm", self.publish_confirm),
            Route("/solutions/publish", self.publish, methods=["POST"]),
            Route("/solutions/task/{task_id}", self.task),
            Route("/solutions/task/{task_id}/file", self.task_file),
            Route("/solutions/task/{task_id}/log", self.task_log),
            Route("/solutions/s/{unique}", self.detail_page),
            Route("/solutions/s/{unique}/components", self.components_fragment),
            Route("/solutions/s/{unique}/dependencies", self.dependencies_fragment),
            Route("/solutions/s/{unique}/export", self.export, methods=["POST"]),
        ]

    # helpers

    def _env(self, request: Request, name: str | None = None) -> tuple[str, Profile]:
        return self.ui.resolve(name or request.query_params.get("profile"))

    def _view(self, name: str, prof: Profile) -> dict[str, Any]:
        v = shell.env_view(name, prof)
        v["production"] = v["type"] == "Production"
        v["refusal"] = write_refusal(name, prof)
        return v

    def _err(self, request: Request, e: BaseException) -> Response:
        from d365tool.ui.app import describe_error

        if isinstance(e, SolutionError | SolutionGuardError):
            return self.ui.error(request, str(e))
        return self.ui.error(request, describe_error(e))

    # list

    async def page(self, request: Request) -> Response:
        try:
            name, prof = self._env(request)
        except ConfigError as e:
            return self.ui.render(request, "solutions.html", profile=None, error=str(e))
        return self.ui.render(
            request,
            "solutions.html",
            profile=name,
            error=None,
            env=self._view(name, prof),
            system=_on(request.query_params.get("system")),
        )

    async def list_fragment(self, request: Request) -> Response:
        system = _on(request.query_params.get("system"))
        try:
            name, prof = self._env(request)
            sols = await remote(
                ops.list_for(name, prof, self.ui.client_factory, include_system=True)
            )
        except Exception as e:  # noqa: BLE001 - shown in the page
            return self._err(request, e)
        hidden = sum(1 for s in sols if s.system)
        shown = sols if system else [s for s in sols if not s.system]
        return self.ui.render(
            request,
            "_solutions_list.html",
            profile=name,
            sols=shown,
            hidden=0 if system else hidden,
            total=len(sols),
        )

    # detail

    async def detail_page(self, request: Request) -> Response:
        unique = request.path_params["unique"]
        try:
            name, prof = self._env(request)
            sol = await remote(ops.info(name, prof, self.ui.client_factory, unique))
        except ConfigError as e:
            return self.ui.render(
                request, "solution_detail.html", profile=None, error=str(e), unique=unique
            )
        except Exception as e:  # noqa: BLE001 - shown in the page
            from d365tool.ui.app import describe_error

            return self.ui.render(
                request,
                "solution_detail.html",
                profile=request.query_params.get("profile"),
                error=str(e) if isinstance(e, SolutionError) else describe_error(e),
                unique=unique,
            )
        return self.ui.render(
            request,
            "solution_detail.html",
            profile=name,
            error=None,
            unique=unique,
            s=sol,
            env=self._view(name, prof),
            settings=EXPORT_SETTINGS,
            folder=default_export_folder(),
            suggested=next_version(sol.version),
        )

    async def components_fragment(self, request: Request) -> Response:
        unique = request.path_params["unique"]
        try:
            name, prof = self._env(request)
            d = await remote(ops.detail(name, prof, self.ui.client_factory, unique))
        except Exception as e:  # noqa: BLE001
            return self._err(request, e)
        return self.ui.render(request, "_solution_components.html", profile=name, d=d)

    async def dependencies_fragment(self, request: Request) -> Response:
        unique = request.path_params["unique"]
        try:
            name, prof = self._env(request)
            deps = await remote(ops.dependencies(name, prof, self.ui.client_factory, unique))
        except Exception as e:  # noqa: BLE001
            return self._err(request, e)
        return self.ui.render(request, "_solution_deps.html", deps=deps, unique=unique)

    # compare

    def _compare_envs(self, request: Request) -> tuple[list[str], dict[str, Profile]]:
        try:
            profiles = load_profiles()
        except ConfigError:
            profiles = {}
        picked = [e for e in request.query_params.getlist("envs") if e in profiles]
        picked = list(dict.fromkeys(picked))[:MAX_COMPARE]
        return picked, profiles

    async def compare_page(self, request: Request) -> Response:
        picked, profiles = self._compare_envs(request)
        try:
            current, _ = self._env(request)
        except ConfigError:
            current = None
        if not picked and current:
            picked = [current]
        return self.ui.render(
            request,
            "solutions_compare.html",
            profile=current,
            picked=picked,
            candidates=[
                (n, shell.env_view(n, p))
                for n, p in profiles.items()
                if p.kind == ProfileKind.DATAVERSE
            ],
            differs=_on(request.query_params.get("differs")),
            system=_on(request.query_params.get("system")),
            ready=2 <= len(picked) <= MAX_COMPARE,
            solution=request.query_params.get("solution", ""),
            max_envs=MAX_COMPARE,
            too_many=len(set(request.query_params.getlist("envs"))) > MAX_COMPARE,
        )

    async def compare_matrix(self, request: Request) -> Response:
        picked, profiles = self._compare_envs(request)
        if len(picked) < 2:
            return self.ui.error(request, "Pick two to four environments to compare.")
        envs = {n: profiles[n] for n in picked}
        try:
            rows, errors = await remote(
                ops.compare_envs(
                    envs,
                    self.ui.client_factory,
                    include_system=_on(request.query_params.get("system")),
                ),
                "The environments",
                seconds=QUERY_SECONDS,
            )
        except RemoteTimeout as e:
            return self.ui.error(request, str(e))
        differs = _on(request.query_params.get("differs"))
        total = len(rows)
        if differs:
            rows = [r for r in rows if r["differs"]]
        return self.ui.render(
            request,
            "_solutions_matrix.html",
            envs=picked,
            rows=rows,
            errors=errors,
            total=total,
            differs=differs,
            different=sum(1 for r in rows if r["differs"]),
        )

    async def compare_components(self, request: Request) -> Response:
        q = request.query_params
        a, b, unique = q.get("a", ""), q.get("b", ""), q.get("solution", "").strip()
        try:
            profiles = load_profiles()
        except ConfigError as e:
            return self.ui.error(request, str(e))
        if a not in profiles or b not in profiles or a == b:
            return self.ui.error(request, "Pick two different environments.")
        if not unique:
            return self.ui.error(request, "Enter a solution unique name.")
        f = self.ui.client_factory
        try:
            ca = await remote(ops.components_of(a, profiles[a], f, unique))
        except Exception as e:  # noqa: BLE001
            return self.ui.error(request, f"{a}: {e}")
        try:
            cb = await remote(ops.components_of(b, profiles[b], f, unique))
        except Exception as e:  # noqa: BLE001
            return self.ui.error(request, f"{b}: {e}")
        diff = diff_components(ca, cb)
        counts = {
            side: sum(len(g["items"]) for g in groups)  # type: ignore[arg-type]
            for side, groups in diff.items()
        }
        return self.ui.render(
            request,
            "_solution_compdiff.html",
            a=a,
            b=b,
            unique=unique,
            diff=diff,
            counts=counts,
            count_a=len(ca),
            count_b=len(cb),
        )

    # tasks

    def _start(self, kind: str, work: Any, ctx: dict[str, Any]) -> QueryTask:
        state: dict[str, Any] = {"msg": "Starting", "pct": None, "log": []}

        def progress(msg: str, pct: float | None) -> None:
            state["msg"], state["pct"] = msg, pct
            log = state["log"]
            if not log or log[-1] != msg:
                log.append(msg)

        async def run(_: Any) -> Any:
            return await work(progress)

        return self.tasks.start(kind, run, {**ctx, "state": state})

    def _task_view(self, request: Request, t: QueryTask) -> Response:
        from d365tool.ui.app import describe_error

        err = None
        result = t.result
        if t.status == "error" and t.error is not None:
            err = str(t.error) if isinstance(t.error, SolutionError) else describe_error(t.error)
            if isinstance(t.error, ImportFailed):
                result = t.error.result
        ctx = t.ctx
        extra: dict[str, Any] = {}
        if t.kind == "stage" and t.status == "done":
            name = ctx["profile"]
            try:
                prof = load_profiles()[name]
                extra["env"] = self._view(name, prof)
            except (ConfigError, KeyError):
                extra["env"] = None
            extra["modes"] = IMPORT_MODES
        return self.ui.render(
            request,
            "_solution_task.html",
            t=t,
            c=ctx,
            st=ctx["state"],
            result=result,
            err=err,
            profile=ctx.get("profile"),
            **extra,
        )

    def _get_task(self, request: Request) -> QueryTask:
        t = self.tasks.get(request.path_params["task_id"])
        if t is None:
            raise HTTPException(404, "No such task")
        return t

    async def task(self, request: Request) -> Response:
        return self._task_view(request, self._get_task(request))

    async def task_file(self, request: Request) -> Response:
        t = self._get_task(request)
        if t.kind != "export" or t.status != "done":
            raise HTTPException(404, "No file")
        path = Path(t.result["path"])
        if not path.is_file():
            raise HTTPException(404, "The file is no longer there")
        return FileResponse(path, filename=path.name, media_type="application/zip")

    async def task_log(self, request: Request) -> Response:
        t = self._get_task(request)
        res = t.result
        if res is None and isinstance(t.error, ImportFailed):
            res = t.error.result
        if t.kind != "import" or res is None or not res.formatted:
            raise HTTPException(404, "No import log")
        return Response(
            res.formatted,
            media_type="application/xml; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{res.unique_name}-import-log.xml"'
            },
        )

    # export

    async def export(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        unique = request.path_params["unique"]
        try:
            name, prof = self._env(request, str(form.get("profile") or "") or None)
        except ConfigError as e:
            return self.ui.error(request, str(e))
        managed = str(form.get("package") or "unmanaged") == "managed"
        settings = [k for k in EXPORT_SETTINGS if _on(form.get(f"set_{k}"))]
        use_async = _on(form.get("use_async"))
        folder = str(form.get("folder") or "").strip() or default_export_folder()
        bump = str(form.get("bump_to") or "").strip() if _on(form.get("bump")) else ""
        confirm = str(form.get("confirm_name") or "")
        confirm_prod = _on(form.get("confirm_production"))
        if bump:
            if not VERSION_RE.match(bump):
                return self.ui.error(request, "A version looks like 1.0.0.0.")
            try:
                check_write(name, prof, confirm_name=confirm, confirm_production=confirm_prod)
            except SolutionGuardError as e:
                return self.ui.error(request, str(e))
        factory = self.ui.client_factory
        poll = self.poll

        async def work(progress: Any) -> dict[str, Any]:
            path, sol, size = await ops.export(
                name,
                prof,
                factory,
                unique,
                Path(folder),
                managed=managed,
                settings=settings,
                use_async=use_async,
                bump_to=bump or None,
                confirm_name=confirm,
                confirm_production=confirm_prod,
                progress=progress,
                poll=poll,
            )
            return {"path": str(path), "version": sol.version, "size": size}

        label = f"Exporting {unique} ({'managed' if managed else 'unmanaged'})"
        t = self._start("export", work, {"profile": name, "label": label, "unique": unique})
        return self._task_view(request, t)

    # import

    async def import_page(self, request: Request) -> Response:
        try:
            name, prof = self._env(request)
        except ConfigError as e:
            return self.ui.render(request, "solution_import.html", profile=None, error=str(e))
        return self.ui.render(
            request,
            "solution_import.html",
            profile=name,
            error=None,
            env=self._view(name, prof),
        )

    def _uploads(self) -> Path:
        d = data_dir() / UPLOAD_DIR
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _clean_uploads(self) -> None:
        cutoff = time.time() - UPLOAD_KEEP_SECONDS
        for f in self._uploads().glob("*.zip"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass

    def _upload_path(self, token: str) -> Path:
        if not TOKEN_RE.match(token):
            raise HTTPException(400, "Bad upload reference")
        return self._uploads() / f"{token}.zip"

    async def stage(self, request: Request) -> Response:
        form = await request.form(max_files=2, max_fields=20)
        sent = request.headers.get("x-csrf-token") or str(form.get("csrf") or "")
        if not secrets.compare_digest(sent.encode(), self.ui.token.encode()):
            raise HTTPException(403, "Missing or invalid CSRF token")
        try:
            name, prof = self._env(request, str(form.get("profile") or "") or None)
        except ConfigError as e:
            return self.ui.error(request, str(e))
        up = form.get("file")
        if not isinstance(up, UploadFile) or not up.filename:
            return self.ui.error(request, "Choose a solution .zip file first.")
        data = await up.read()
        if len(data) > MAX_UPLOAD:
            return self.ui.error(request, "That file is larger than 500 MB.")
        try:
            manifest = await off_loop(read_manifest, data)
        except SolutionError as e:
            return self.ui.error(request, str(e))
        token = secrets.token_hex(8)

        def keep() -> None:
            self._clean_uploads()
            self._upload_path(token).write_bytes(data)

        await off_loop(keep, timeout=300)
        file_name = Path(up.filename).name
        factory = self.ui.client_factory

        async def work(progress: Any) -> Any:
            progress("Staging", None)
            return await ops.stage(name, prof, factory, data, file_name)

        t = self._start(
            "stage",
            work,
            {
                "profile": name,
                "label": f"Checking {file_name} against {name}",
                "token": token,
                "file_name": file_name,
                "manifest": manifest,
            },
        )
        return self._task_view(request, t)

    def _confirm_error(self, request: Request, msg: str) -> Response:
        return self.ui.render(request, "_error.html", message=msg)

    async def run_import(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        try:
            name, prof = self._env(request, str(form.get("profile") or "") or None)
        except ConfigError as e:
            return self.ui.error(request, str(e))
        token = str(form.get("token") or "")
        path = self._upload_path(token)
        if not path.is_file():
            return self.ui.error(request, "The uploaded file has expired; upload it again.")
        mode = str(form.get("mode") or "update")
        if mode not in IMPORT_MODES:
            raise HTTPException(400, "Unknown import mode")
        opts = ImportOptions(
            overwrite_unmanaged=_on(form.get("overwrite")),
            publish_workflows=_on(form.get("publish_workflows")),
            convert_to_managed=_on(form.get("convert_to_managed")),
            mode=mode,  # type: ignore[arg-type]
            apply_upgrade=mode == "holding" and _on(form.get("apply_upgrade")),
        )
        confirm = str(form.get("confirm_name") or "")
        confirm_prod = _on(form.get("confirm_production"))
        try:
            check_write(name, prof, confirm_name=confirm, confirm_production=confirm_prod)
        except SolutionGuardError as e:
            return self._confirm_error(request, str(e))
        data = await off_loop(path.read_bytes, timeout=300)
        file_name = str(form.get("file_name") or path.name)
        factory = self.ui.client_factory
        poll = self.poll

        async def work(progress: Any) -> Any:
            try:
                return await ops.import_(
                    name,
                    prof,
                    factory,
                    data,
                    opts,
                    confirm_name=confirm,
                    confirm_production=confirm_prod,
                    file_name=file_name,
                    progress=progress,
                    poll=poll,
                )
            finally:
                path.unlink(missing_ok=True)

        t = self._start(
            "import",
            work,
            {"profile": name, "label": f"Importing {file_name} into {name}", "opts": opts},
        )
        return self._task_view(request, t)

    # publish

    async def publish_confirm(self, request: Request) -> Response:
        try:
            name, prof = self._env(request)
        except ConfigError as e:
            return self.ui.error(request, str(e))
        env = self._view(name, prof)
        if env["refusal"]:
            return self.ui.error(request, env["refusal"])
        return self.ui.render(request, "_solution_publish.html", profile=name, env=env)

    async def publish(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        try:
            name, prof = self._env(request, str(form.get("profile") or "") or None)
        except ConfigError as e:
            return self.ui.error(request, str(e))
        confirm = str(form.get("confirm_name") or "")
        confirm_prod = _on(form.get("confirm_production"))
        try:
            check_write(name, prof, confirm_name=confirm, confirm_production=confirm_prod)
        except SolutionGuardError as e:
            env = self._view(name, prof)
            if env["refusal"]:
                return self.ui.error(request, str(e))
            return self.ui.render(
                request, "_solution_publish.html", profile=name, env=env, error=str(e)
            )
        factory = self.ui.client_factory

        async def work(progress: Any) -> float:
            progress("Publishing all customizations", None)
            return await ops.publish(
                name, prof, factory, confirm_name=confirm, confirm_production=confirm_prod
            )

        t = self._start(
            "publish", work, {"profile": name, "label": f"Publishing customizations in {name}"}
        )
        return self._task_view(request, t)
