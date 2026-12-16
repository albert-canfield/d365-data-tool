"""Integrations > MCP: switches (app, environment, tool group), client snippets, a test,
pending write approvals; and the MCP log (every call, filterable, CSV, retention)."""

from __future__ import annotations

import csv
import getpass
import io
import json
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from d365tool.config import (
    MCP_GROUPS,
    MCP_HTTP_PORT,
    ConfigError,
    McpEnvironment,
    McpSettings,
    load_mcp_settings,
    load_profiles,
    save_mcp_settings,
)
from d365tool.mcp import access, catalog, http, snippets
from d365tool.mcp import writes as mcp_writes
from d365tool.store import open_mcp_store
from d365tool.ui.cloud import off_loop

if TYPE_CHECKING:
    from d365tool.ui.app import UI
    from d365tool.ui.designer import Designer

LOG_PAGE = 100
CSV_MAX = 50_000
OUTCOMES = ("ok", "error", "refused", "waiting")
GROUP_TOOLS = {
    g: sorted(t for t, grp in access.TOOL_GROUPS.items() if grp == g and t not in access.NOT_TOOLS)
    for g in MCP_GROUPS
}
CSV_COLUMNS = [
    "id",
    "time",
    "client",
    "environment",
    "tool",
    "outcome",
    "rows_returned",
    "result_size",
    "duration_ms",
    "arguments",
    "error",
]


def _redirect(request: Request, url: str) -> Response:
    if request.headers.get("hx-request"):
        return Response("", headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return "app user"


def _on(v: Any) -> bool:
    return str(v or "").lower() in ("on", "1", "true", "yes")


def _day_start(v: str | None) -> float | None:
    try:
        return datetime.strptime(v or "", "%Y-%m-%d").timestamp()
    except ValueError:
        return None


class McpPage:
    def __init__(self, ui: UI, designer: Designer | None = None) -> None:
        self.ui = ui
        self.designer = designer

    def routes(self) -> list[Route]:
        return [
            Route("/integrations/mcp", self.page),
            Route("/integrations/mcp/active", self.set_active, methods=["POST"]),
            Route("/integrations/mcp/settings", self.save_settings, methods=["POST"]),
            Route("/integrations/mcp/env/{name}", self.set_env, methods=["POST"]),
            Route("/integrations/mcp/env/{name}/writes/confirm", self.writes_confirm),
            Route("/integrations/mcp/server-name", self.set_server_name, methods=["POST"]),
            Route("/integrations/mcp/http", self.set_http, methods=["POST"]),
            Route("/integrations/mcp/http/token", self.make_token, methods=["POST"]),
            Route("/integrations/mcp/snippets", self.snippet_view),
            Route("/integrations/mcp/test", self.test, methods=["POST"]),
            Route("/integrations/mcp/plans/{plan_id}/confirm", self.plan_confirm),
            Route("/integrations/mcp/plans/{plan_id}/approve", self.approve, methods=["POST"]),
            Route("/integrations/mcp/plans/{plan_id}/reject", self.reject, methods=["POST"]),
            Route("/integrations/mcp/log", self.log),
            Route("/integrations/mcp/log/rows", self.log_rows),
            Route("/integrations/mcp/log/export.csv", self.log_csv),
            Route("/integrations/mcp/log/settings", self.log_settings, methods=["POST"]),
            Route("/integrations/mcp/log/{call_id:int}", self.log_detail),
        ]

    # settings

    def _settings(self) -> tuple[McpSettings, str | None]:
        try:
            return load_mcp_settings(), None
        except ConfigError as e:
            return McpSettings(), str(e)

    def _profiles(self) -> dict[str, Any]:
        try:
            return load_profiles()
        except ConfigError:
            return {}

    def _jobs_dir(self) -> str | None:
        return str(self.designer.ws.root) if self.designer is not None else None

    def _env_rows(self, s: McpSettings) -> list[dict[str, Any]]:
        rows = []
        for n, p in self._profiles().items():
            e = s.env(n)
            rows.append({"name": n, "p": p, "env": e, "view": self._view(n, p)})
        return rows

    @staticmethod
    def _view(n: str, p: Any) -> dict[str, Any]:
        from d365tool.ui.shell import env_view

        return env_view(n, p)

    async def page(self, request: Request) -> Response:
        s, error = self._settings()
        envs = self._env_rows(s)
        names = [r["name"] for r in envs]
        current = request.query_params.get("env")
        snip_profile = current if current in names else ""
        install = snippets.detect_install()
        return self.ui.render(
            request,
            "mcp.html",
            error=error,
            s=s,
            envs=envs,
            open_count=sum(1 for r in envs if r["env"].enabled),
            groups=[
                (g, access.GROUP_LABELS[g], access.GROUP_DESCRIPTIONS[g], GROUP_TOOLS[g])
                for g in MCP_GROUPS
            ],
            pending=mcp_writes.pending_plans(),
            installs=snippets.INSTALLS,
            install=install,
            snip_profile=snip_profile,
            snips=self._snips(install, snip_profile, s),
            resources=catalog.RESOURCES,
            prompts=catalog.PROMPTS,
            tips=catalog.TIPS,
            has_token=http.has_token(),
            http_port=MCP_HTTP_PORT,
            calls_today=self._calls_since(time.time() - 86400),
        )

    def _calls_since(self, ts: float) -> int:
        try:
            with open_mcp_store() as store:
                return store.count_mcp_audit({"since": ts})
        except Exception:
            return 0

    def _snips(self, install: str, profile: str | None, s: McpSettings) -> list[dict[str, Any]]:
        return snippets.snippets(
            install,
            profile or None,
            name=s.server_name,
            jobs=self._jobs_dir(),
            http_port=MCP_HTTP_PORT if s.http_access else None,
        )

    async def set_server_name(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        s, _ = self._settings()
        try:
            new = McpSettings.model_validate(
                {**s.model_dump(), "server_name": str(form.get("server_name") or "").strip()}
            )
        except ValueError:
            return self.ui.error(
                request, "Server name may only contain letters, digits, '-' and '_'."
            )
        self._save(new)
        return _redirect(request, "/integrations/mcp")

    async def set_http(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        s, _ = self._settings()
        self._save(s.model_copy(update={"http_access": _on(form.get("state"))}))
        return _redirect(request, "/integrations/mcp")

    async def make_token(self, request: Request) -> Response:
        """Generate or rotate the bearer token; the new value is shown once."""
        await self.ui.check_csrf(request)
        rotated = http.has_token()
        try:
            token = http.new_token()
        except Exception as e:
            return self.ui.error(request, f"The token could not be saved in the keyring: {e}")
        return self.ui.render(request, "_mcp_token.html", token=token, rotated=rotated)

    def _save(self, s: McpSettings) -> None:
        save_mcp_settings(s)

    async def set_active(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        s, _ = self._settings()
        self._save(s.model_copy(update={"active": _on(form.get("state"))}))
        return _redirect(request, "/integrations/mcp")

    async def save_settings(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        s, _ = self._settings()
        try:
            new = McpSettings.model_validate(
                {
                    **s.model_dump(),
                    "require_approval": _on(form.get("require_approval")),
                    "plan_ttl_minutes": int(
                        str(form.get("plan_ttl_minutes") or s.plan_ttl_minutes)
                    ),
                    "plan_row_cap": int(str(form.get("plan_row_cap") or s.plan_row_cap)),
                }
            )
        except ValueError as e:
            return self.ui.error(request, f"Not saved: {e}")
        self._save(new)
        return _redirect(request, "/integrations/mcp")

    def _env(self, request: Request) -> tuple[str, Any, McpSettings]:
        name = request.path_params["name"]
        profiles = self._profiles()
        if name not in profiles:
            raise HTTPException(404, f"No environment '{name}'")
        s, _ = self._settings()
        return name, profiles[name], s

    async def set_env(self, request: Request) -> Response:
        """Turn an environment's MCP access, or one of its tool groups, on or off."""
        form = await self.ui.check_csrf(request)
        name, prof, s = self._env(request)
        what = str(form.get("what") or "enabled")
        turn_on = _on(form.get("state"))
        env = s.env(name).model_copy(deep=True)
        if what == "enabled":
            env.enabled = turn_on
        elif what in MCP_GROUPS:
            if what == "writes" and turn_on:
                if not prof.allow_writes:
                    return self.ui.error(
                        request,
                        f"{name} is read-only. Allow writes on the Environments page first.",
                    )
                if str(form.get("confirm_name", "")).strip() != name:
                    return self.ui.render(
                        request,
                        "_mcp_writes_confirm.html",
                        name=name,
                        approval=s.require_approval,
                        error="The name you typed doesn't match. The Writes tools stay off.",
                    )
            setattr(env.groups, what, turn_on)
        else:
            raise HTTPException(400, "Unknown switch")
        envs: dict[str, McpEnvironment] = dict(s.environments)
        envs[name] = env
        self._save(s.model_copy(update={"environments": envs}))
        return _redirect(request, "/integrations/mcp")

    async def writes_confirm(self, request: Request) -> Response:
        name, prof, s = self._env(request)
        if not prof.allow_writes:
            return self.ui.error(
                request, f"{name} is read-only. Allow writes on the Environments page first."
            )
        return self.ui.render(
            request, "_mcp_writes_confirm.html", name=name, approval=s.require_approval, error=None
        )

    async def snippet_view(self, request: Request) -> Response:
        install = request.query_params.get("install") or snippets.detect_install()
        if install not in snippets.INSTALL_IDS:
            raise HTTPException(400, "Unknown install type")
        profile = request.query_params.get("env") or ""
        if profile and profile not in self._profiles():
            raise HTTPException(404, "No such environment")
        s, _ = self._settings()
        return self.ui.render(
            request,
            "_mcp_snippets.html",
            snips=self._snips(install, profile, s),
            install=install,
            snip_profile=profile,
        )

    async def test(self, request: Request) -> Response:
        """Start the server in this process and list the tools a client would see."""
        await self.ui.check_csrf(request)
        from mcp.client import Client
        from mcp_types import Implementation

        from d365tool.mcp.server import ServerContext, build_server

        s, error = self._settings()
        jobs = self.designer.ws.root if self.designer is not None else None
        ctx = ServerContext(client_factory=self.ui.client_factory, jobs_dir=jobs)
        result: dict[str, Any] = {
            "active": s.active,
            "error": error,
            "tools": [],
            "envs": [],
            "resources": 0,
            "prompts": 0,
        }
        started = time.perf_counter()
        try:
            server = build_server(ctx)
            info = Implementation(name="D365 Data Tools test", version="1")
            async with Client(server, client_info=info) as c:
                tools = (await c.list_tools()).tools
                result["tools"] = [
                    {
                        "name": t.name,
                        "group": access.group_of(t.name),
                        "doc": (t.description or "").strip().split("\n")[0],
                    }
                    for t in tools
                ]
                result["resources"] = len((await c.list_resources()).resources) + len(
                    (await c.list_resource_templates()).resource_templates
                )
                result["prompts"] = len((await c.list_prompts()).prompts)
                if s.active:
                    res = await c.call_tool("list_profiles", {})
                    if not res.is_error and res.structured_content is not None:
                        result["envs"] = [
                            e["name"] for e in res.structured_content.get("result", [])
                        ]
        except Exception as e:
            result["error"] = f"{type(e).__name__}: {e}"
        result["ms"] = int((time.perf_counter() - started) * 1000)
        return self.ui.render(request, "_mcp_test.html", r=result)

    # approvals

    def _plan(self, plan_id: str) -> dict[str, Any]:
        with open_mcp_store() as store:
            p = store.get_mcp_plan(plan_id)
        if p is None:
            raise HTTPException(404, "No such plan")
        return p

    async def plan_confirm(self, request: Request) -> Response:
        p = self._plan(request.path_params["plan_id"])
        do = request.query_params.get("do", "approve")
        if do not in ("approve", "reject"):
            raise HTTPException(400, "Unknown action")
        return self.ui.render(request, "_mcp_plan_confirm.html", p=p, do=do)

    async def approve(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        plan_id = request.path_params["plan_id"]
        self._plan(plan_id)
        try:
            out = await mcp_writes.approve(plan_id, self.ui.client_factory, _user())
        except Exception as e:
            from d365tool.mcp.server import friendly_error

            return self.ui.render(
                request, "_mcp_plan_done.html", ok=False, message=friendly_error(e)
            )
        res = out.get("result") or {}
        msg = (
            f"Approved. {res.get('written', 0)} records written, {res.get('failed', 0)} failed "
            f"(run {out.get('run_id')})."
        )
        return self.ui.render(
            request, "_mcp_plan_done.html", ok=out["status"] == "executed", message=msg
        )

    async def reject(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        plan_id = request.path_params["plan_id"]
        self._plan(plan_id)
        try:
            mcp_writes.reject(plan_id, _user())
        except mcp_writes.PlanError as e:
            return self.ui.render(request, "_mcp_plan_done.html", ok=False, message=str(e))
        return self.ui.render(
            request, "_mcp_plan_done.html", ok=True, message="Rejected. Nothing was written."
        )

    # log

    def _filters(self, q: Any) -> dict[str, Any]:
        f: dict[str, Any] = {}
        for k, col in (("env", "profile"), ("tool", "tool"), ("outcome", "outcome")):
            v = (q.get(k) or "").strip()
            if v:
                f[col] = v
        since = _day_start(q.get("from"))
        until = _day_start(q.get("to"))
        if since is not None:
            f["since"] = since
        if until is not None:
            f["until"] = until + 86400
        text = (q.get("q") or "").strip()
        if text:
            f["text"] = text[:200]
        return f

    @staticmethod
    def _row(r: dict[str, Any]) -> dict[str, Any]:
        args = r.get("args_json") or "{}"
        try:
            parsed = json.loads(args)
            short = ", ".join(
                f"{k}={v if not isinstance(v, (dict, list)) else json.dumps(v)}"
                for k, v in parsed.items()
                if v not in (None, "", [], {})
            )
        except ValueError:
            parsed, short = args, args
        return {**r, "args": parsed, "args_short": short[:160]}

    def _log_ctx(self, request: Request) -> dict[str, Any]:
        q = request.query_params
        f = self._filters(q)
        try:
            page = max(1, int(q.get("page") or 1))
        except ValueError:
            page = 1
        with open_mcp_store() as store:
            rows = store.query_mcp_audit(f, LOG_PAGE, (page - 1) * LOG_PAGE)
            total = store.count_mcp_audit(f)
            values = {c: store.mcp_audit_values(c) for c in ("profile", "tool")}
        keep = [(k, v) for k, v in q.multi_items() if k != "page" and v]
        return {
            "rows": [self._row(r) for r in rows],
            "total": total,
            "page": page,
            "pages": max(1, -(-total // LOG_PAGE)),
            "q": {k: q.get(k, "") for k in ("env", "tool", "outcome", "from", "to", "q")},
            "query": urlencode(keep),
            "env_values": sorted(set(values["profile"]) | set(self._profiles())),
            "tool_values": sorted(set(values["tool"]) | set(access.TOOL_GROUPS)),
            "outcomes": OUTCOMES,
            "filtered": bool(f),
        }

    def _prune(self, s: McpSettings) -> int:
        with open_mcp_store() as store:
            return store.prune_mcp_audit(time.time() - s.retention_days * 86400)

    async def log(self, request: Request) -> Response:
        s, error = self._settings()
        pruned = await off_loop(self._prune, s)
        ctx = await off_loop(self._log_ctx, request)
        return self.ui.render(request, "mcp_log.html", s=s, error=error, pruned=pruned, **ctx)

    async def log_rows(self, request: Request) -> Response:
        ctx = await off_loop(self._log_ctx, request)
        return self.ui.render(request, "_mcp_log_rows.html", **ctx)

    async def log_detail(self, request: Request) -> Response:
        def get() -> dict[str, Any] | None:
            with open_mcp_store() as store:
                return store.get_mcp_call(request.path_params["call_id"])

        r = await off_loop(get)
        if r is None:
            raise HTTPException(404, "No such call")
        row = self._row(r)
        row["args_pretty"] = (
            json.dumps(row["args"], indent=2, default=str)
            if not isinstance(row["args"], str)
            else row["args"]
        )
        return self.ui.render(request, "_mcp_log_detail.html", r=row)

    async def log_csv(self, request: Request) -> Response:
        f = self._filters(request.query_params)

        def query() -> list[dict[str, Any]]:
            with open_mcp_store() as store:
                return store.query_mcp_audit(f, CSV_MAX, 0)

        rows = await off_loop(query)
        buf = io.StringIO(newline="")
        w = csv.writer(buf)
        w.writerow(CSV_COLUMNS)
        for r in rows:
            w.writerow(
                [
                    r["id"],
                    datetime.fromtimestamp(r["ts"]).isoformat(timespec="seconds"),
                    r.get("client") or "",
                    r.get("profile") or "",
                    r["tool"],
                    r["outcome"],
                    "" if r.get("rows_returned") is None else r["rows_returned"],
                    "" if r.get("result_size") is None else r["result_size"],
                    "" if r.get("duration_ms") is None else r["duration_ms"],
                    r["args_json"],
                    r.get("error") or "",
                ]
            )
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        return Response(
            buf.getvalue().encode("utf-8-sig"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="mcp-log-{stamp}.csv"'},
        )

    async def log_settings(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        s, _ = self._settings()
        try:
            new = s.model_copy(
                update={
                    "retention_days": McpSettings.model_validate(
                        {"retention_days": int(str(form.get("retention_days") or ""))}
                    ).retention_days
                }
            )
        except ValueError:
            return self.ui.error(request, "Retention must be a number of days from 1 to 3650.")
        self._save(new)
        await off_loop(self._prune, new)
        return _redirect(request, "/integrations/mcp/log")
