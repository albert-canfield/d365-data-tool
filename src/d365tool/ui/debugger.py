"""Debugging runs from the designers: the event feed the page polls, breakpoints, and the
data viewer over a job run's staging database (`job.sqlite` in its run folder).

Commands (pause / resume / step / stop) go through the Runs page's `/runs/{id}/command`.
Everything here reads the profile's store; the run itself may be in another thread or
process (`StoreRunControl`).
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from d365tool.config import ConfigError
from d365tool.store import open_store
from d365tool.ui.cloud import off_loop

if TYPE_CHECKING:
    from d365tool.ui.app import UI

VIEW_ROWS = 100
MAX_EVENTS = 500
NODE_RE = re.compile(r"^[\w:./\[\]-]{1,400}$")


def run_database(store: Any, run_id: int) -> Path | None:
    """The staging database of a job run (from its run control or run record)."""
    run = store.get_run(run_id)
    if run is None or run["kind"] != "job":
        return None
    detail: dict[str, Any] = {}
    ctl = store.control_get(run_id) if hasattr(store, "control_get") else None
    for raw in (run["detail"], ctl["detail"] if ctl else None):
        try:
            detail.update(json.loads(raw or "{}"))
        except ValueError:
            pass
    db = detail.get("database")
    if not db and detail.get("log_dir"):
        db = str(Path(detail["log_dir"]) / "job.sqlite")
    if not db:
        return None
    path = Path(db)
    if path.name != "job.sqlite" or not path.is_file():
        return None
    return path


def _ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
    con.execute("PRAGMA query_only = 1")
    return con


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def read_table(
    path: Path, table: str | None, page: int = 1, column: str | None = None, text: str = ""
) -> dict[str, Any]:
    """Rows of one table (VIEW_ROWS per page), optionally where `column` contains `text`."""
    con = _ro(path)
    try:
        tables = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        if not tables:
            return {"tables": [], "table": None, "columns": [], "rows": [], "total": 0}
        low = {t.lower(): t for t in tables}
        name = low.get((table or "").lower()) or (None if table else tables[0])
        if name is None:
            return {"tables": tables, "table": table, "missing": True, "columns": [],
                    "rows": [], "total": 0}  # fmt: skip
        cols = [c[1] for c in con.execute(f"PRAGMA table_info({_q(name)})")]
        where, params = "", []
        if column and column in cols and text:
            where = f" WHERE CAST({_q(column)} AS TEXT) LIKE ?"
            params.append(f"%{text}%")
        total = int(con.execute(f"SELECT count(*) FROM {_q(name)}{where}", params).fetchone()[0])
        page = max(1, page)
        cur = con.execute(
            f"SELECT * FROM {_q(name)}{where} LIMIT ? OFFSET ?",
            [*params, VIEW_ROWS, (page - 1) * VIEW_ROWS],
        )
        rows = [["" if v is None else v for v in r] for r in cur.fetchall()]
        return {
            "tables": tables,
            "table": name,
            "columns": cols,
            "rows": rows,
            "total": total,
            "page": page,
            "pages": max(1, -(-total // VIEW_ROWS)),
            "column": column if column in cols else "",
            "text": text,
        }
    finally:
        con.close()


def event_json(eid: int, ev: Any) -> dict[str, Any]:
    return {
        "id": eid,
        "kind": ev.kind,
        "node": ev.node,
        "rows": ev.rows,
        "total": ev.total,
        "message": ev.message,
        "ts": ev.ts,
        "data": ev.data,
    }


class Debugger:
    def __init__(self, ui: UI):
        self.ui = ui

    def routes(self) -> list[Route]:
        return [
            Route("/debug/events", self.events),
            Route("/debug/breakpoints", self.breakpoints, methods=["POST"]),
            Route("/debug/data", self.data),
        ]

    def _profile(self, request: Request) -> str:
        try:
            name, _ = self.ui.resolve(request.query_params.get("profile"))
        except ConfigError as e:
            raise HTTPException(400, str(e)) from e
        return name

    @staticmethod
    def _int(v: str | None, what: str) -> int:
        try:
            return int(v or "")
        except ValueError:
            raise HTTPException(400, f"{what}: expected a number") from None

    async def events(self, request: Request) -> Response:
        """New events of a run since `since` (an event id), its state, and whether it ended."""
        from d365tool.jobs.control import mark_interrupted, read_events

        name = self._profile(request)
        run_id = self._int(request.query_params.get("run"), "run")
        since = self._int(request.query_params.get("since") or "0", "since")

        def gather() -> tuple[Any, Any, Any]:
            with open_store(name) as store:
                if since == 0:
                    mark_interrupted(store)
                ctl = store.control_get(run_id)
                run = store.get_run(run_id)
                if run is None:
                    raise HTTPException(404, f"No run {run_id}")
                return ctl, run, read_events(store, run_id, since, MAX_EVENTS)

        ctl, run, items = await off_loop(gather)
        state = ctl["state"] if ctl else (run["status"] or "running")
        bps = json.loads(ctl["breakpoints"] or "[]") if ctl else []
        return JSONResponse(
            {
                "run": run_id,
                "kind": run["kind"],
                "state": state,
                "status": run["status"],
                "breakpoints": bps,
                "cursor": items[-1][0] if items else since,
                "more": len(items) >= MAX_EVENTS,
                "events": [event_json(i, e) for i, e in items],
            }
        )

    async def breakpoints(self, request: Request) -> Response:
        from d365tool.jobs.control import StoreRunControl

        form = await self.ui.check_csrf(request)
        name = self._profile(request)
        run_id = self._int(request.query_params.get("run"), "run")
        raw = str(form.get("nodes") or "")
        nodes = [n.strip() for n in re.split(r"[\n,]", raw) if n.strip()]
        bad = [n for n in nodes if not NODE_RE.match(n)]
        if bad:
            raise HTTPException(400, f"Bad node id {bad[0]!r}")

        def store_breakpoints() -> None:
            with open_store(name) as store:
                try:
                    StoreRunControl.attach(store, run_id).set_breakpoints(nodes)
                except KeyError as e:
                    raise HTTPException(404, str(e)) from e

        await off_loop(store_breakpoints)
        return JSONResponse({"run": run_id, "breakpoints": sorted(set(nodes))})

    async def data(self, request: Request) -> Response:
        """The data viewer: a table of a job run's staging database, read-only and paged."""
        qp = request.query_params
        name = self._profile(request)
        run_id = self._int(qp.get("run"), "run")
        page = max(1, self._int(qp.get("page") or "1", "page"))

        def database() -> Path | None:
            with open_store(name) as store:
                return run_database(store, run_id)

        path = await off_loop(database)
        ctx: dict[str, Any] = {"run_id": run_id, "profile": name, "label": qp.get("label", "")}
        if path is None:
            ctx["error"] = (
                f"Run {run_id} has no staging database (yet). Data appears once the run "
                "has read its first source."
            )
            return self.ui.render(request, "_dataview.html", v=None, **ctx)
        try:
            v = await off_loop(
                read_table, path, qp.get("table") or None, page, qp.get("col"), qp.get("q", "")
            )
        except sqlite3.Error as e:
            ctx["error"] = f"Can't read the staging database right now: {e}"
            return self.ui.render(request, "_dataview.html", v=None, **ctx)
        return self.ui.render(request, "_dataview.html", v=v, **ctx)
