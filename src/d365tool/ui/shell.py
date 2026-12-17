"""App shell helpers: environment badges, navigation, the home dashboard and the help page."""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlparse

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from d365tool import __version__
from d365tool.config import ConfigError, Profile, ProfileKind, home_dir, load_profiles
from d365tool.store import formats, open_store

if TYPE_CHECKING:
    from d365tool.ui.app import UI
    from d365tool.ui.designer import Designer

ENV_TYPES = ("Production", "UAT", "Sandbox", "Developer", "Trial")
UI_STATE_FILE = "ui.json"
UI_STATE_FORMAT = 1

SECTIONS: list[tuple[str, str, str, str, str]] = [
    # (id, label, path, icon, group)
    ("home", "Home", "/", "home", ""),
    ("explorer", "Explorer", "/explorer", "table", "Data"),
    ("solutions", "Solutions", "/solutions", "package", "Data"),
    ("query", "SQL Query", "/query", "terminal", "Data"),
    ("fetch", "FetchXML Builder", "/fetch", "code", "Data"),
    ("jobs", "Jobs", "/jobs", "workflow", "Automate"),
    ("wizard", "New Load", "/wizard", "upload", "Automate"),
    ("runs", "Runs", "/runs", "history", "Automate"),
    ("schedules", "Schedules", "/schedules", "clock", "Automate"),
    ("mcp", "MCP", "/integrations/mcp", "plug", "Integrations"),
    ("mcplog", "MCP log", "/integrations/mcp/log", "list", "Integrations"),
    ("environments", "Environments", "/connections", "server", "bottom"),
    ("help", "Help", "/help", "help", "bottom"),
]
PROFILE_SECTIONS = {"explorer", "solutions", "query", "fetch", "jobs", "wizard", "runs", "home"}
SECTION_PREFIXES = [
    ("/explorer", "explorer"),
    ("/solutions", "solutions"),
    ("/query", "query"),
    ("/fetch", "fetch"),
    ("/jobs", "jobs"),
    ("/scripts", "jobs"),
    ("/wizard", "wizard"),
    ("/runs", "runs"),
    ("/schedules", "schedules"),
    ("/integrations/mcp/log", "mcplog"),
    ("/integrations/mcp", "mcp"),
    ("/connections", "environments"),
    ("/data-connections", "environments"),
    ("/welcome", "environments"),
    ("/help", "help"),
]
# Pages that need a GET-able landing page when the environment is switched after a POST.
GET_HOMES = {
    "explorer": "/explorer",
    "solutions": "/solutions",
    "query": "/query",
    "fetch": "/fetch",
    "jobs": "/jobs",
    "wizard": "/wizard",
    "runs": "/runs",
    "schedules": "/schedules",
    "mcp": "/integrations/mcp",
    "mcplog": "/integrations/mcp/log",
    "environments": "/connections",
    "help": "/help",
}

_state_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _state_path() -> Path:
    return home_dir() / UI_STATE_FILE


def _read_state() -> dict[str, Any]:
    path = _state_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    hit = _state_cache.get(str(path))
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    _state_cache[str(path)] = (mtime, data)
    return data


def stored_env_type(name: str) -> str | None:
    envs = _read_state().get("environments") or {}
    t = (envs.get(name) or {}).get("type") if isinstance(envs, dict) else None
    return t if t in ENV_TYPES else None


def set_env_type(name: str, value: str | None) -> None:
    """Remember an environment's type (Production, Sandbox, ...); empty clears it."""
    value = normalise_env_type(value)
    data = dict(_read_state())
    envs = dict(data.get("environments") or {})
    entry = dict(envs.get(name) or {})
    if value:
        entry["type"] = value
    else:
        entry.pop("type", None)
    if entry:
        envs[name] = entry
    else:
        envs.pop(name, None)
    data["environments"] = envs
    formats.require_writable(_state_path(), UI_STATE_FORMAT, "app settings file")
    _write_state(data)


def _write_state(data: dict[str, Any]) -> None:
    path = _state_path()
    if formats.is_newer(path, UI_STATE_FORMAT):
        return  # saved by a newer version: leave it as it is
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(formats.stamp(data, UI_STATE_FORMAT), indent=2), encoding="utf-8")
    _state_cache.pop(str(path), None)


def remember_env(name: str) -> None:
    """Remember the environment last chosen in the UI (the default when none is given)."""
    data = _read_state()
    if data.get("last_environment") != name:
        _write_state({**data, "last_environment": name})


def pick_default_env(profiles: dict[str, Profile]) -> str | None:
    """The environment pages use when none is chosen: the one last used, else `default` or the
    only one, else the first that isn't Production. Never Production unless it is all there is."""
    if not profiles:
        return None
    last = _read_state().get("last_environment")
    if isinstance(last, str) and last in profiles:
        return last
    if "default" in profiles:
        return "default"
    names = list(profiles)
    for n in names:
        if (stored_env_type(n) or guess_env_type(n, profiles[n])) != "Production":
            return n
    return names[0]


def normalise_env_type(value: Any) -> str | None:
    v = str(value or "").strip().lower()
    for t in ENV_TYPES:
        if v == t.lower():
            return t
    if v in ("default", "teams"):
        return "Developer"
    return None


def guess_env_type(name: str, prof: Profile) -> str | None:
    """A best guess from the BC environment name, the F&O host or words in the name/URL."""
    if prof.kind == ProfileKind.BC and prof.environment:
        env = prof.environment.lower()
        if "prod" in env and "preprod" not in env:
            return "Production"
        return "Sandbox"
    host = (urlparse(prof.url).hostname or "").lower()
    if prof.kind == ProfileKind.FO:
        if ".sandbox." in host:
            return "Sandbox"
        if host.endswith(".operations.dynamics.com"):
            return "Production"
    words = set(re.split(r"[^a-z0-9]+", f"{name} {host.split('.')[0]}".lower()))
    if words & {"trial"}:
        return "Trial"
    if words & {"uat", "test", "tst", "qa", "stage", "staging", "preprod", "sit"}:
        return "UAT"
    if words & {"sandbox", "sbx"}:
        return "Sandbox"
    if words & {"dev", "develop", "development", "devbox"}:
        return "Developer"
    if words & {"prod", "prd", "production", "live"}:
        return "Production"
    return None


def env_view(name: str, prof: Profile) -> dict[str, Any]:
    stored = stored_env_type(name)
    guessed = None if stored else guess_env_type(name, prof)
    if prof.kind == ProfileKind.BC:
        where = " · ".join(x for x in (prof.environment, prof.company) if x)
    else:
        where = urlparse(prof.url).hostname or prof.url
    return {
        "name": name,
        "kind": prof.kind.value,
        "kind_label": prof.kind_label,
        "where": where,
        "url": prof.url,
        "type": stored or guessed,
        "guessed": bool(guessed),
        "writes": prof.allow_writes,
        "from_env": prof.from_env,
        "run_as": prof.impersonate.label if prof.impersonate else None,
    }


def section_of(path: str) -> str:
    if path == "/":
        return "home"
    for prefix, sec in SECTION_PREFIXES:
        if path == prefix or path.startswith(prefix + "/") or path.startswith(prefix + "?"):
            return sec
    return ""


def switch_url(request: Request, name: str) -> str:
    """The current page for another environment (POST-only pages fall back to their section)."""
    path = request.url.path
    sec = section_of(path)
    keep: list[tuple[str, str]] = []
    if path.startswith("/runs/"):
        path = "/runs"
    elif path.startswith(("/welcome", "/data-connections", "/connections/")):
        path = "/connections"
    elif request.method != "GET" or request.headers.get("hx-request"):
        path = GET_HOMES.get(sec, "/")
    else:
        keep = [
            (k, v) for k, v in request.query_params.multi_items() if k not in ("profile", "panel")
        ]
    return path + "?" + urlencode([*keep, ("profile", name)])


def nav_href(sec_path: str, sec: str, profile: str | None) -> str:
    if profile and sec in PROFILE_SECTIONS:
        return sec_path + "?" + urlencode({"profile": profile})
    return sec_path


def palette_data(current: str | None, switch_urls: dict[str, str]) -> dict[str, Any]:
    """Static entries for the command palette (jobs and tables are fetched when it opens)."""

    def href(path: str, **q: str) -> str:
        if current:
            q = {**q, "profile": current}
        return path + ("?" + urlencode(q) if q else "")

    pages = [
        {"label": label, "href": nav_href(path, sid, current), "icon": icon, "hint": group or ""}
        for sid, label, path, icon, group in SECTIONS
    ]
    for p in pages:
        if p["hint"] == "bottom":
            p["hint"] = ""
    actions = [
        ("New load from a file", href("/wizard"), "upload", "load csv excel import wizard"),
        ("New job", href("/jobs", new="1"), "plus", "create job yaml"),
        ("Import SSIS project", href("/jobs", **{"import": "ssis"}), "package", "dtsx dtproj"),
        ("New SQL query", href("/query"), "terminal", "select sql"),
        ("Build FetchXML", href("/fetch"), "code", "fetch xml query builder"),
        ("Add environment", "/welcome", "plus", "connection sign in"),
        ("Manage environments", "/connections", "server", "connections profiles writes"),
        ("Keyboard shortcuts", "#shortcuts", "keyboard", "keys help"),
        ("Theme: light", "#theme-light", "sun", "appearance"),
        ("Theme: dark", "#theme-dark", "moon", "appearance"),
        ("Theme: match the system", "#theme-system", "monitor", "appearance auto"),
        ("Collapse or expand the sidebar", "#toggle-nav", "sidebar", "navigation"),
    ]
    envs = [
        {"label": f"Switch to {n}", "href": u, "icon": "server", "hint": "Environment"}
        for n, u in switch_urls.items()
        if n != current
    ]
    return {
        "profile": current,
        "pages": pages,
        "actions": [
            {"label": a, "href": h, "icon": i, "keywords": k, "hint": "Action"}
            for a, h, i, k in actions
        ]
        + envs,
    }


def ago(ts: float | None) -> str:
    if not ts:
        return ""
    d = time.time() - float(ts)
    if d < 45:
        return "just now"
    if d < 3600:
        return f"{max(1, round(d / 60))} min ago"
    if d < 86400:
        h = round(d / 3600)
        return f"{h} hour{'s' if h != 1 else ''} ago"
    if d < 7 * 86400:
        n = round(d / 86400)
        return "yesterday" if n == 1 else f"{n} days ago"
    return datetime.fromtimestamp(float(ts)).strftime("%d %b %Y")


def greeting(now: datetime | None = None) -> str:
    h = (now or datetime.now()).hour
    if h < 5 or h >= 18:
        return "Good evening"
    if h < 12:
        return "Good morning"
    return "Good afternoon"


STATUS_CLASS = {
    "ok": "ok",
    "planned": "ok",
    "failed": "bad",
    "interrupted": "bad",
    "completed_with_errors": "bad",
    "error": "bad",
    "refused": "bad",
}


class Shell:
    """Home dashboard, help page and the small JSON feeds the command palette reads."""

    def __init__(self, ui: UI, designer: Designer) -> None:
        self.ui = ui
        self.designer = designer

    def routes(self) -> list[Route]:
        return [
            Route("/", self.home),
            Route("/help", self.help),
            Route("/help/search.json", self.help_search),
            Route("/help/{page}", self.help),
            Route("/api/nav/jobs", self.nav_jobs),
        ]

    def recent_jobs(self, limit: int = 6, entries: list[Any] | None = None) -> list[dict[str, Any]]:
        ws = self.designer.ws
        out: list[dict[str, Any]] = []
        for e in ws.all_jobs() if entries is None else entries:
            if e.error or ws.is_draft(e.ref):
                continue
            try:
                mtime = ws.resolve(e.ref).stat().st_mtime
            except (OSError, ValueError):
                continue
            out.append({"entry": e, "mtime": mtime})
        out.sort(key=lambda x: x["mtime"], reverse=True)
        names = {x["entry"].profile for x in out[:limit] if x["entry"].profile}
        last = self.designer.last_runs(names)
        for x in out[:limit]:
            e = x["entry"]
            x["run"] = last.get((e.profile or "", e.name))
        return out[:limit]

    async def home(self, request: Request) -> Response:
        try:
            profiles = load_profiles()
        except ConfigError as e:
            return self.ui.render(request, "home.html", error=str(e), env=None)
        try:
            name, prof = self.ui.resolve(request.query_params.get("profile"))
        except ConfigError as e:
            return self.ui.render(request, "home.html", error=str(e), env=None)
        from d365tool.ui.onboarding_profiles import last_test

        def gather() -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
            with open_store(name) as store:
                runs = store.list_runs(8)
            entries = self.designer.ws.all_jobs()
            return runs, self.recent_jobs(entries=entries), len(entries)

        runs, jobs, job_count = await asyncio.to_thread(gather)
        test = None if prof.from_env else last_test(name)
        signed_in = None
        if test and test.get("ok"):
            m = re.match(r"Connected as (.+)$", str(test.get("message") or ""))
            signed_in = m.group(1) if m else None
        tasks = sorted(
            (t for t in list(self.designer.tasks._tasks.values()) if not t.done),
            key=lambda t: t.started,
        )
        return self.ui.render(
            request,
            "home.html",
            error=None,
            profile=name,
            env=env_view(name, prof),
            test=test,
            signed_in=signed_in,
            jobs=jobs,
            job_count=job_count,
            runs=runs,
            tasks=tasks,
            greeting=greeting(),
            env_count=len(profiles),
        )

    async def help(self, request: Request) -> Response:
        from starlette.exceptions import HTTPException

        from d365tool.ui import guide
        from d365tool.ui.querytools import load_help

        slug = request.path_params.get("page", "overview")
        page = guide.get_page(slug)
        if page is None:
            raise HTTPException(404, f"No help page '{slug}'")
        try:
            name, _ = self.ui.resolve(request.query_params.get("profile"))
        except ConfigError:
            name = None
        ctx: dict[str, Any] = {}
        if page.special == "reference":
            from d365tool.config import data_dir

            ctx = {
                "sheets": [
                    ("sql", "SQL", load_help("sql")),
                    ("fetchxml", "FetchXML", load_help("fetchxml")),
                ],
                "version": __version__,
                "home": str(home_dir()),
                "data": str(data_dir()),
                "jobs_root": str(self.designer.ws.root),
            }
        pages = guide.load_guide()
        i = pages.index(page)
        return self.ui.render(
            request,
            "help.html",
            profile=name,
            page=page,
            pages=pages,
            prev_page=pages[i - 1] if i > 0 else None,
            next_page=pages[i + 1] if i + 1 < len(pages) else None,
            **ctx,
        )

    async def help_search(self, request: Request) -> Response:
        from d365tool.ui import guide

        return JSONResponse({"entries": guide.search_index()})

    async def nav_jobs(self, request: Request) -> Response:
        ws = self.designer.ws
        entries = await asyncio.to_thread(ws.all_jobs)
        jobs = [
            {"ref": e.ref, "name": e.name, "description": e.description or "", "profile": e.profile}
            for e in entries
            if not e.error and not ws.is_draft(e.ref)
        ]
        return JSONResponse({"jobs": jobs})
