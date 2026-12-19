"""Starlette app for the local web UI (server-rendered, htmx)."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import mimetypes
import re
import secrets
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from d365tool import auth
from d365tool.client import DataverseClient, DataverseError
from d365tool.config import (
    ConfigError,
    Profile,
    load_profiles,
    resolve_profile_name,
)
from d365tool.jobs.control import mark_interrupted
from d365tool.mcp.server import compact_entity
from d365tool.metadata.cache import MetadataCache
from d365tool.metadata.models import UnknownEntityError
from d365tool.oscompat import is_dataless
from d365tool.query_runner import (
    QueryProgress,
    explain_query,
    load_metadata,
    make_client,
    run_query,
)
from d365tool.sql import SqlTranslationError
from d365tool.store import open_store
from d365tool.ui import cloud, errors, fieldhelp, pacingform, shell
from d365tool.ui.limits import QUERY_SECONDS, page_deadline, remote
from d365tool.ui.querytasks import QueryTask, QueryTasks
from d365tool.ui.runview import (
    MARK_TITLES,
    TRACE_FILES,
    Resumes,
    change_file,
    detail_context,
    list_context,
    output_file,
    review_file,
    run_folder,
    run_mark,
    trace_context,
)
from d365tool.ui.timing import RequestTiming

HERE = Path(__file__).parent
PREVIEW_ROWS = 500
ENTITY_LIST_CAP = 400
PAGE_SIZE = 50
RUN_FILES = ("operations.csv", "rejected.csv", "summary.csv", "run.log")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
BAD_STATUSES = ("failed", "interrupted", "completed_with_errors")
LOCAL_HOSTS = ["127.0.0.1", "localhost", "[::1]", "::1", "testserver"]

ClientFactory = Callable[[Profile], DataverseClient]
log = logging.getLogger("d365tool.ui")


def describe_error(e: BaseException) -> str:
    if isinstance(e, UnknownEntityError):
        return str(e.args[0]) if e.args else str(e)
    if isinstance(e, SqlTranslationError | DataverseError | ConfigError | ValueError):
        return str(e)
    if type(e).__module__.startswith("azure"):
        detail = _auth_detail(e)
        log.warning("sign-in failed: %s", detail, exc_info=e)
        if wrong := auth.wrong_account_message(detail):
            return wrong
        return (
            f"Sign-in failed: {detail}. Use Sign in again on the environment's row in "
            "Environments; if it keeps failing, restart the app."
        )
    return f"{type(e).__name__}: {e}"


def _auth_detail(e: BaseException) -> str:
    """The most specific message in an azure-identity error chain (the outer one is often
    just 'Authentication failed:')."""
    seen: list[str] = []
    cur: BaseException | None = e
    while cur is not None and len(seen) < 5:
        for text in (getattr(cur, "message", None), str(cur)):
            text = (text or "").strip().rstrip(":").strip()
            if text and text not in seen:
                seen.append(text)
        cur = cur.__cause__ or cur.__context__
    specific = [t for t in seen if not t.endswith("Authentication failed")]
    return (specific or seen or [type(e).__name__])[-1]


class UI:
    def __init__(
        self,
        default_profile: str | None = None,
        client_factory: ClientFactory | None = None,
        token: str | None = None,
    ) -> None:
        self.default_profile = default_profile
        self.client_factory: ClientFactory = client_factory or make_client
        self.token = token or secrets.token_urlsafe(32)
        self.templates = Jinja2Templates(directory=str(HERE / "templates"))
        self.templates.env.filters["ts"] = _fmt_ts
        self.templates.env.filters["ago"] = shell.ago
        self.templates.env.filters["snippet"] = lambda s: re.sub(
            r"\$\{([^}]*)\}", r"\1", str(s or "")
        ).rstrip("\n")
        self.templates.env.globals["status_class"] = shell.STATUS_CLASS
        self.templates.env.globals["run_mark"] = run_mark
        self.templates.env.globals["mark_titles"] = MARK_TITLES
        self.templates.env.globals["asset"] = asset_url
        self.templates.env.globals["help_entry"] = fieldhelp.help_for
        self.templates.env.globals["pacing_form"] = pacingform
        self.templates.env.globals["cloud_provider"] = cloud.PROVIDER
        self.templates.env.tests["token_error"] = auth.is_token_error
        self.running_tasks: Callable[[], int] = lambda: 0
        self.query_tasks = QueryTasks()
        self.resumes = Resumes()

    def render(self, request: Request, template: str, status: int = 200, **ctx: Any) -> Response:
        try:
            profiles = load_profiles()
        except ConfigError:
            profiles = {}
        current = ctx.get("profile") or request.query_params.get("profile")
        if current in profiles and request.query_params.get("profile") == current:
            shell.remember_env(current)
        if current not in profiles:
            current = (self.default_name() or next(iter(profiles))) if profiles else None
        envs = {n: shell.env_view(n, p) for n, p in profiles.items()}
        section = shell.section_of(request.url.path)
        ctx.update(
            csrf=self.token,
            profiles=profiles,
            profile=ctx.get("profile"),
            nav=request.url.path,
            section=section,
            current_profile=current,
            current_writes=bool(current and profiles[current].allow_writes),
            env_views=envs,
            current_env=envs.get(current) if current else None,
            switch_urls={n: shell.switch_url(request, n) for n in profiles},
            nav_items=[
                (sid, label, shell.nav_href(path, sid, current), icon, group)
                for sid, label, path, icon, group in shell.SECTIONS
            ],
            running=self.running_tasks(),
            env_types=shell.ENV_TYPES,
        )
        ctx["section_label"] = next((s[1] for s in shell.SECTIONS if s[0] == section), "")
        ctx["cmdk"] = shell.palette_data(current, ctx["switch_urls"])
        return self.templates.TemplateResponse(request, template, ctx, status_code=status)

    def resolve(self, name: str | None) -> tuple[str, Profile]:
        profiles = load_profiles()
        if not name and not self.default_profile:
            name = shell.pick_default_env(profiles)
        resolved = resolve_profile_name(name or self.default_profile, profiles)
        return resolved, profiles[resolved]

    def default_name(self) -> str | None:
        try:
            if self.default_profile:
                return resolve_profile_name(self.default_profile)
            return shell.pick_default_env(load_profiles())
        except ConfigError:
            return None

    async def check_csrf(self, request: Request) -> dict[str, Any]:
        form = await request.form()
        sent = request.headers.get("x-csrf-token") or str(form.get("csrf") or "")
        if not secrets.compare_digest(sent.encode(), self.token.encode()):
            raise HTTPException(403, "Missing or invalid CSRF token")
        return dict(form)

    def error(self, request: Request, msg: str, status: int = 200) -> Response:
        return self.render(request, "_error.html", status=status, message=msg)

    # explorer

    async def explorer(self, request: Request) -> Response:
        try:
            name, _ = self.resolve(request.query_params.get("profile"))
        except ConfigError as e:
            return self.render(request, "explorer.html", profile=None, error=str(e))
        return self.render(
            request,
            "explorer.html",
            profile=name,
            error=None,
            entity=request.query_params.get("entity", ""),
        )

    async def _cache_op(self, name: str, prof: Profile, fn: Any) -> Any:
        with open_store(name) as store:
            async with self.client_factory(prof) as client:
                return await fn(MetadataCache(client, store))

    async def entities(self, request: Request) -> Response:
        q = request.query_params.get("q", "").strip().lower()
        refresh = request.method == "POST"
        if refresh:
            await self.check_csrf(request)
        try:
            name, prof = self.resolve(request.query_params.get("profile"))
            rows = await remote(
                self._cache_op(name, prof, lambda c: c.list_entities(refresh=refresh))
            )
        except Exception as e:
            return self.error(request, describe_error(e))
        hits = [r for r in rows if not q or any(q in (x or "").lower() for x in r)]
        return self.render(
            request,
            "_entities.html",
            profile=name,
            rows=hits[:ENTITY_LIST_CAP],
            total=len(rows),
            matched=len(hits),
            refreshed=refresh,
        )

    async def entity(self, request: Request) -> Response:
        key = request.path_params["entity"].lower()
        refresh = request.method == "POST"
        if refresh:
            await self.check_csrf(request)
        try:
            name, prof = self.resolve(request.query_params.get("profile"))

            async def go(cache: MetadataCache) -> dict[str, Any]:
                if refresh:
                    await cache.get(key, refresh=True)
                await load_metadata(cache, [key])
                meta = cache.lookup_loaded(key) or cache.lookup_by_set(key)
                if meta is None:
                    raise UnknownEntityError(f"No entity '{key}'.")
                data = compact_entity(meta)
                data["many_to_many"] = [
                    {
                        "name": r.schema_name,
                        "other": r.entity2 if r.entity1 == meta.logical_name else r.entity1,
                        "intersect": r.intersect_entity,
                    }
                    for r in meta.many_to_many
                ]
                return data

            data = await remote(self._cache_op(name, prof, go))
        except Exception as e:
            return self.error(request, describe_error(e))
        return self.render(request, "_entity.html", profile=name, e=data)

    # query editor

    async def query_page(self, request: Request) -> Response:
        try:
            name, _ = self.resolve(request.query_params.get("profile"))
        except ConfigError as e:
            return self.render(request, "query.html", profile=None, error=str(e), sql="")
        return self.render(
            request, "query.html", profile=name, error=None, sql=request.query_params.get("sql", "")
        )

    async def _query_args(self, request: Request) -> tuple[str, Profile, str]:
        form = await self.check_csrf(request)
        sql = str(form.get("sql", "")).strip()
        if not sql:
            raise ValueError("Enter a SQL statement first.")
        name, prof = self.resolve(str(form.get("profile") or "") or None)
        return name, prof, sql

    async def explain(self, request: Request) -> Response:
        try:
            name, prof, sql = await self._query_args(request)
            text = await remote(explain_query(name, prof, sql, client_factory=self.client_factory))
        except HTTPException:
            raise
        except Exception as e:
            return self.error(request, describe_error(e))
        return self.render(request, "_explain.html", text=text, parts=split_explain(text))

    async def run(self, request: Request) -> Response:
        if request.headers.get("x-query-background") or (await request.form()).get("background"):
            return await self.run_background(request)
        try:
            name, prof, sql = await self._query_args(request)
            res = await remote(
                run_query(
                    name, prof, sql, max_rows=PREVIEW_ROWS, client_factory=self.client_factory
                ),
                seconds=QUERY_SECONDS,
            )
        except HTTPException:
            raise
        except Exception as e:
            return self.error(request, describe_error(e))
        return self.render(
            request,
            "_results.html",
            header=res.header,
            rows=res.rows,
            warnings=res.warnings,
            truncated=res.truncated,
            cap=PREVIEW_ROWS,
        )

    async def run_background(self, request: Request) -> Response:
        try:
            name, prof, sql = await self._query_args(request)
        except HTTPException:
            raise
        except Exception as e:
            return self.error(request, describe_error(e))
        factory = self.client_factory

        async def work(progress: QueryProgress) -> Any:
            return await run_query(
                name, prof, sql, max_rows=PREVIEW_ROWS, client_factory=factory, progress=progress
            )

        t = self.query_tasks.start("sql", work, {"profile": name})
        return self.query_task_view(request, t)

    def query_task_view(self, request: Request, t: QueryTask) -> Response:
        if not t.done:
            return self.render(request, "_query_running.html", t=t)
        if t.status == "error":
            assert t.error is not None
            return self.render(request, "_error.html", message=describe_error(t.error))
        if t.status == "stopped":
            p = t.progress
            rows = [] if p.local else list(p.rows)
            return self.render(
                request,
                "_results.html",
                header=[c.name for c in p.columns],
                rows=rows,
                warnings=[],
                truncated=False,
                cap=PREVIEW_ROWS,
                stopped={
                    "rows": len(rows),
                    "fetched": p.fetched,
                    "local": p.local,
                    "seconds": round(t.elapsed),
                    "reason": t.stop_reason,
                },
            )
        if t.kind == "fetch":
            return self.render(request, "_results.html", **t.result)
        res = t.result
        return self.render(
            request,
            "_results.html",
            header=res.header,
            rows=res.rows,
            warnings=res.warnings,
            truncated=res.truncated,
            cap=PREVIEW_ROWS,
            seconds=t.elapsed,
        )

    async def query_task(self, request: Request) -> Response:
        t = self.query_tasks.get(request.path_params["task_id"])
        if t is None:
            raise HTTPException(404, "No such query")
        return self.query_task_view(request, t)

    async def query_cancel(self, request: Request) -> Response:
        await self.check_csrf(request)
        t = await asyncio.to_thread(
            self.query_tasks.cancel, request.path_params["task_id"], "stopped"
        )
        if t is None:
            raise HTTPException(404, "No such query")
        return self.query_task_view(request, t)

    async def download(self, request: Request) -> Response:
        fmt = request.query_params.get("fmt", "csv")
        if fmt not in ("csv", "xlsx"):
            raise HTTPException(400, "Unknown format")
        try:
            name, prof, sql = await self._query_args(request)
            res = await run_query(name, prof, sql, client_factory=self.client_factory)
        except HTTPException:
            raise
        except Exception as e:
            return self.error(request, describe_error(e), status=400)
        if fmt == "xlsx":
            body = await asyncio.to_thread(xlsx_bytes, res.header, res.rows)
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            body = csv_bytes(res.header, res.rows)
            media = "text/csv; charset=utf-8"
        return Response(
            body,
            media_type=media,
            headers={"Content-Disposition": f'attachment; filename="query.{fmt}"'},
        )

    # runs

    def _runs_profile(self, request: Request) -> tuple[str, Profile]:
        return self.resolve(request.query_params.get("profile"))

    async def runs(self, request: Request) -> Response:
        try:
            name, _ = self._runs_profile(request)
        except ConfigError as e:
            return self.render(request, "runs.html", profile=None, error=str(e), runs=[])

        def gather() -> dict[str, Any]:
            with open_store(name) as store:
                mark_interrupted(store)
                return list_context(store, name, self.resumes)

        ctx = await cloud.off_loop(gather)
        return self.render(request, "runs.html", profile=name, error=None, **ctx)

    async def run_detail(self, request: Request) -> Response:
        run_id = int(request.path_params["run_id"])
        try:
            name, _ = self._runs_profile(request)
        except ConfigError as e:
            raise HTTPException(404, str(e)) from e
        ev_page = _int(request.query_params.get("ev_page"), 1)
        ops_page = max(1, _int(request.query_params.get("ops_page"), 1))
        rej_page = max(1, _int(request.query_params.get("rej_page"), 1))
        errors_only = request.query_params.get("trace") == "errors"
        ctx = await cloud.off_loop(
            self._run_detail_ctx, name, run_id, ev_page, ops_page, rej_page, errors_only
        )
        return self.render(request, "run_detail.html", profile=name, **ctx)

    def _run_detail_ctx(
        self,
        name: str,
        run_id: int,
        ev_page: int,
        ops_page: int,
        rej_page: int,
        errors_only: bool = False,
    ) -> dict[str, Any]:
        with open_store(name) as store:
            mark_interrupted(store)
            run = store.get_run(run_id)
            if run is None:
                raise HTTPException(404, f"No run {run_id}")
            live = detail_context(store, run, name, self.resumes, ev_page)
            folder = run_folder(store, run) if run["kind"] in ("job", "flow") else None
            live.update(trace_context(folder, errors_only))
            wr = store.get_write_run(run_id)
            ops: list[dict[str, Any]] = []
            ops_total = 0
            if wr:
                ops_total = store.conn.execute(
                    "SELECT COUNT(*) FROM write_ops WHERE run_id=?", (run_id,)
                ).fetchone()[0]
                cur = store.conn.execute(
                    "SELECT row_index, action, match_key, record_id, result, http_status, message"
                    " FROM write_ops WHERE run_id=? ORDER BY row_index LIMIT ? OFFSET ?",
                    (run_id, PAGE_SIZE, (ops_page - 1) * PAGE_SIZE),
                )
                cols = [d[0] for d in cur.description]
                ops = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
        summary = json.loads(wr["summary_json"]) if wr and wr["summary_json"] else None
        files: list[str] = []
        rej_cols: list[str] = []
        rej_rows: list[list[str]] = []
        rej_total = 0
        log_dir = Path(wr["log_dir"]) if wr else None
        if log_dir and log_dir.is_dir():
            files = [f for f in RUN_FILES if (log_dir / f).is_file()]
            if "rejected.csv" in files and not is_dataless(log_dir / "rejected.csv"):
                rej_cols, rej_rows, rej_total = read_csv_page(
                    log_dir / "rejected.csv", rej_page, PAGE_SIZE
                )
        return dict(
            run=run,
            wr=wr,
            summary=summary,
            ops=ops,
            ops_total=ops_total,
            ops_page=ops_page,
            rej_cols=rej_cols,
            rej_rows=rej_rows,
            rej_total=rej_total,
            rej_page=rej_page,
            page_size=PAGE_SIZE,
            files=files,
            **live,
        )

    async def run_file(self, request: Request) -> Response:
        run_id = int(request.path_params["run_id"])
        fname = request.path_params["fname"]
        if fname not in RUN_FILES:
            raise HTTPException(404, "No such file")
        try:
            name, _ = self._runs_profile(request)
        except ConfigError as e:
            raise HTTPException(404, str(e)) from e

        def write_run() -> Any:
            with open_store(name) as store:
                return store.get_write_run(run_id)

        wr = await cloud.off_loop(write_run)
        if not wr:
            raise HTTPException(404, "Run has no log folder")
        base = Path(wr["log_dir"]).resolve()
        path = (base / fname).resolve()
        if not path.is_relative_to(base) or not path.is_file():
            raise HTTPException(404, "No such file")
        return FileResponse(path, filename=fname, media_type="text/csv; charset=utf-8")

    async def run_trace_file(self, request: Request) -> Response:
        """A job run's journal (events.jsonl) or progress.json."""
        run_id = int(request.path_params["run_id"])
        fname = request.path_params["fname"]
        if fname not in TRACE_FILES:
            raise HTTPException(404, "No such file")
        try:
            name, _ = self._runs_profile(request)
        except ConfigError as e:
            raise HTTPException(404, str(e)) from e

        def find() -> Path | None:
            with open_store(name) as store:
                run = store.get_run(run_id)
                return run_folder(store, run) if run is not None else None

        folder = await cloud.off_loop(find)
        if folder is None:
            raise HTTPException(404, "Run has no run folder")
        base = folder.resolve()
        path = (base / fname).resolve()
        if not path.is_relative_to(base) or not path.is_file():
            raise HTTPException(404, "No such file")
        media = "application/json" if fname.endswith(".json") else "application/x-ndjson"
        return FileResponse(path, filename=f"run-{run_id}-{fname}", media_type=media)

    async def run_review(self, request: Request) -> Response:
        """A job or flow run's review workbook (review.xlsx in its run folder)."""
        run_id = int(request.path_params["run_id"])
        try:
            name, _ = self._runs_profile(request)
        except ConfigError as e:
            raise HTTPException(404, str(e)) from e

        def find() -> Path | None:
            with open_store(name) as store:
                return review_file(store, run_id)

        path = await cloud.off_loop(find)
        if path is None:
            raise HTTPException(404, "This run has no review workbook")
        return FileResponse(
            path,
            filename=f"run-{run_id}-{path.name}",
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    async def run_change_file(self, request: Request) -> Response:
        """A run's change file (`?kind=rejected`: its rejected rows; `?kind=changed`: the rows
        not written because their record changed since the review)."""
        run_id = int(request.path_params["run_id"])
        index = int(request.path_params["index"])
        rejected = request.query_params.get("kind") == "rejected"
        changed = request.query_params.get("kind") == "changed"
        try:
            name, _ = self._runs_profile(request)
        except ConfigError as e:
            raise HTTPException(404, str(e)) from e

        def find() -> Path | None:
            with open_store(name) as store:
                return change_file(store, run_id, index, rejected, changed)

        path = await cloud.off_loop(find)
        if path is None:
            raise HTTPException(404, "No such change file")
        return FileResponse(path, filename=path.name, media_type="text/csv; charset=utf-8")

    async def run_output_file(self, request: Request) -> Response:
        """The local file a run's file destination wrote (a dry run's: its preview)."""
        run_id = int(request.path_params["run_id"])
        index = int(request.path_params["index"])
        try:
            name, _ = self._runs_profile(request)
        except ConfigError as e:
            raise HTTPException(404, str(e)) from e

        def find() -> Path | None:
            with open_store(name) as store:
                return output_file(store, run_id, index)

        path = await cloud.off_loop(find)
        if path is None:
            raise HTTPException(404, "No such output file")
        media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return FileResponse(path, filename=path.name, media_type=media)


def asset_url(name: str) -> str:
    """A static file's URL with its modification time, so browsers never keep a stale copy."""
    try:
        v = int((HERE / "static" / name).stat().st_mtime)
    except OSError:
        return f"/static/{name}"
    return f"/static/{name}?v={v}"


def _fmt_ts(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else ""


def _int(v: str | None, default: int) -> int:
    try:
        return int(v) if v is not None else default
    except ValueError:
        return default


def read_csv_page(path: Path, page: int, size: int) -> tuple[list[str], list[list[str]], int]:
    with path.open(newline="", encoding="utf-8") as fh:
        r = csv.reader(fh)
        header = next(r, [])
        start = (page - 1) * size
        rows: list[list[str]] = []
        total = 0
        for row in r:
            if start <= total < start + size:
                rows.append(row)
            total += 1
    return header, rows, total


async def whoami_info(factory: ClientFactory, prof: Profile) -> dict[str, str | None]:
    return await remote(_whoami_info(factory, prof))


async def _whoami_info(factory: ClientFactory, prof: Profile) -> dict[str, str | None]:
    async with factory(prof) as client:
        who = await client.whoami(act_as=False)
        info: dict[str, str | None] = {
            "user_id": who.get("UserId"),
            "business_unit_id": who.get("BusinessUnitId"),
            "organization_id": who.get("OrganizationId"),
            "fullname": None,
            "business_unit": None,
            "organization": None,
        }
        try:
            u = await client.get(f"systemusers({who['UserId']})", {"$select": "fullname"})
            info["fullname"] = u.get("fullname")
            bu = await client.get(f"businessunits({who['BusinessUnitId']})", {"$select": "name"})
            info["business_unit"] = bu.get("name")
            org = await client.get(f"organizations({who['OrganizationId']})", {"$select": "name"})
            info["organization"] = org.get("name")
        except DataverseError:
            pass
        if prof.impersonate is not None:
            # WhoAmI always answers for the signed-in user, so probe with a read that
            # Dataverse refuses when the caller can't act for the Run as user.
            ra = prof.impersonate
            await client.get(f"systemusers({ra.id})", {"$select": "systemuserid"})
            info["acting_as"] = ra.label
            info["acting_as_id"] = ra.id
        return info


def split_explain(text: str) -> dict[str, str]:
    """Split `explain` output into its FetchXML / OData / Local / Columns / Warnings sections."""
    parts: dict[str, list[str]] = {"head": []}
    cur = "head"
    for line in text.splitlines():
        m = re.fullmatch(r"(FetchXML|OData|Local|Columns|Warnings):", line)
        if m:
            cur = m.group(1).lower()
            parts[cur] = []
        else:
            parts[cur].append(line)
    return {k: re.sub(r"(?m)^  ", "", "\n".join(v).strip("\n")) for k, v in parts.items()}


def csv_bytes(header: list[str], rows: list[list[Any]]) -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(["" if v is None else v for v in r] for r in rows)
    return buf.getvalue().encode("utf-8-sig")


def xlsx_bytes(header: list[str], rows: list[list[Any]]) -> bytes:
    from openpyxl import Workbook

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("query")
    ws.append(header)
    for r in rows:
        ws.append(
            ["" if v is None else v if isinstance(v, int | float | str) else str(v) for v in r]
        )
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def create_app(
    default_profile: str | None = None,
    client_factory: ClientFactory | None = None,
    token: str | None = None,
    allowed_hosts: list[str] | None = None,
    jobs_dir: Path | None = None,
    logs_dir: Path | None = None,
) -> Starlette:
    from d365tool.ui.debugger import Debugger
    from d365tool.ui.designer import Designer
    from d365tool.ui.flowdesigner import FlowDesigner
    from d365tool.ui.mcp import McpPage
    from d365tool.ui.onboarding import Onboarding, WelcomeRedirect
    from d365tool.ui.onboarding_connections import Connections
    from d365tool.ui.projects import ProjectsPage
    from d365tool.ui.querytools import QueryTools
    from d365tool.ui.revert import RevertPage
    from d365tool.ui.runview import RunActions
    from d365tool.ui.schedules import Schedules
    from d365tool.ui.scriptfiles import ScriptsPage
    from d365tool.ui.signin_again import SignInAgain
    from d365tool.ui.solutions import SolutionsPage
    from d365tool.ui.ssisimport import SsisImport

    ui = UI(default_profile, client_factory, token)
    designer = Designer(ui, jobs_dir or Path("jobs"), logs_dir)
    run_actions = RunActions(ui, designer)
    run_actions.resumes = ui.resumes
    flows = FlowDesigner(ui, designer)
    designer.flows = flows
    ui.running_tasks = lambda: (
        sum(1 for t in list(designer.tasks._tasks.values()) if not t.done)
        + len(flows.tasks.running())
    )
    onboarding = Onboarding(ui)
    connections = Connections(ui)
    solutions = SolutionsPage(ui)

    async def http_error(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, HTTPException)
        if isinstance(exc, cloud.StillDownloading):
            return cloud.waiting_response(ui, request, exc)
        return HTMLResponse(
            f"<!doctype html><title>Error</title><p>{exc.status_code}: "
            f"{_escape(str(exc.detail))}</p>",
            status_code=exc.status_code,
        )

    routes = [
        *shell.Shell(ui, designer).routes(),
        *onboarding.routes(),
        *SignInAgain(ui, onboarding.tasks).routes(),
        *connections.routes(),
        Route("/explorer", ui.explorer),
        Route("/explorer/entities", ui.entities, methods=["GET", "POST"]),
        Route("/explorer/entity/{entity}", ui.entity, methods=["GET", "POST"]),
        *solutions.routes(),
        Route("/query", ui.query_page),
        Route("/query/explain", ui.explain, methods=["POST"]),
        Route("/query/run", ui.run, methods=["POST"]),
        Route("/query/download", ui.download, methods=["POST"]),
        Route("/query/task/{task_id}", ui.query_task),
        Route("/query/cancel/{task_id}", ui.query_cancel, methods=["POST"]),
        Route("/runs", ui.runs),
        Route("/runs/live", run_actions.live_list),
        Route("/runs/{run_id:int}", ui.run_detail),
        Route("/runs/{run_id:int}/live", run_actions.live_detail),
        Route("/runs/{run_id:int}/stats", run_actions.stats),
        Route("/runs/{run_id:int}/command", run_actions.command, methods=["POST"]),
        Route("/runs/{run_id:int}/resume", run_actions.resume, methods=["POST"]),
        Route("/runs/{run_id:int}/files/{fname}", ui.run_file),
        Route("/runs/{run_id:int}/changes/{index:int}", ui.run_change_file),
        Route("/runs/{run_id:int}/output/{index:int}", ui.run_output_file),
        Route("/runs/{run_id:int}/review", ui.run_review),
        Route("/runs/{run_id:int}/trace/{fname}", ui.run_trace_file),
        *RevertPage(ui).routes(),
        *SsisImport(ui, designer).routes(),
        *ProjectsPage(ui, designer).routes(),
        *designer.routes(),
        *flows.routes(),
        *ScriptsPage(designer).routes(),
        *Debugger(ui).routes(),
        *QueryTools(ui, designer.ws).routes(),
        *Schedules(ui, designer).routes(),
        *McpPage(ui, designer).routes(),
        *cloud.routes(ui),
        Mount("/static", StaticFiles(directory=str(HERE / "static")), name="static"),
    ]
    app = Starlette(
        routes=page_deadline(routes),
        middleware=[
            Middleware(RequestTiming),
            Middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS + (allowed_hosts or [])),
            Middleware(WelcomeRedirect),
        ],
        exception_handlers={HTTPException: http_error},
    )
    errors.install(app)
    app.state.ui = ui
    app.state.designer = designer
    app.state.flows = flows
    app.state.run_actions = run_actions
    app.state.onboarding = onboarding
    app.state.connections = connections
    app.state.solutions = solutions
    return app


def _escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
