"""Revert a run: the dry run of the revert, then (confirmed) the revert for real.

Both are runs of kind `revert` in run history (target `run N`), each with its own folder
next to the reverted run's (`report.json`, `revert-plan.json`, `revert-review.xlsx`,
`changes/`). The real revert writes exactly the plan of a revert dry run (made just before
when none is given), and is refused:

- without explicit confirmation;
- on a read-only environment (the dry run of the revert still works);
- when a profile now points at another environment than the run wrote to;
- when the run was already reverted (a run is reverted once; reverting a revert writes
  the run's values again, through this same flow);
- when the revert dry run is older than `MAX_AGE_HOURS`, belongs to another run or was
  already written.

Once a revert wrote anything, the reverted run (and a flow's job runs) say "reverted by
run N" in their run-history detail (`reverted_by`) and the revert says `reverts`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from d365tool.oscompat import atomic_write_text
from d365tool.revert import plan as plans
from d365tool.revert.apply import CHANGED_SINCE, apply_plan
from d365tool.revert.status import detail_of, job_folders, run_status
from d365tool.revert.workbook import WORKBOOK, write_change_files, write_workbook

MAX_AGE_HOURS = 24.0
REPORT = "report.json"


class RevertRefused(Exception):
    """The revert can't go ahead (the reason is shown)."""


def _norm_url(u: str | None) -> str:
    return (u or "").strip().rstrip("/").lower()


class Connections:
    """The environments a revert reads and writes, one client per profile, opened on
    first use. `profiles` / `client_factory` / `stores` / `odata_factory` replace the
    configured ones (tests, the app)."""

    def __init__(
        self,
        *,
        profiles: dict[str, Any] | None = None,
        client_factory: Callable[[Any], Any] | None = None,
        stores: dict[str, Any] | None = None,
        odata_factory: Callable[[Any], Any] | None = None,
        metadata: Any = None,
    ) -> None:
        self._profiles = {k.lower(): (k, v) for k, v in (profiles or {}).items()}
        self._factory = client_factory
        self._odata_factory = odata_factory
        self._stores = {k.lower(): v for k, v in (stores or {}).items()}
        self._owned_stores: list[Any] = []
        self._clients: dict[str, Any] = {}
        self._entered: list[Any] = []
        self._odata: dict[str, Any] = {}
        self.metadata = metadata

    def profile(self, name: str) -> tuple[str, Any]:
        key = name.lower()
        if key not in self._profiles:
            from d365tool.config import get_profile

            self._profiles[key] = get_profile(name)
        return self._profiles[key]

    def store(self, name: str) -> Any:
        key = name.lower()
        if key not in self._stores:
            from d365tool.store import open_store

            s = open_store(self.profile(name)[0])
            self._owned_stores.append(s)
            self._stores[key] = s
        return self._stores[key]

    async def client(self, name: str) -> Any:
        key = name.lower()
        if key not in self._clients:
            _, prof = self.profile(name)
            if self._factory is not None:
                c = self._factory(prof)
            else:
                from d365tool.auth import build_token_provider
                from d365tool.client import DataverseClient

                c = DataverseClient(prof, token_provider=build_token_provider(prof))
            if hasattr(c, "__aenter__"):
                got = await c.__aenter__()
                self._entered.append(c)
                c = got if got is not None else c
            self._clients[key] = c
        return self._clients[key]

    async def dataverse(self, name: str, metadata: Any = None) -> tuple[Any, Any]:
        """(client, entity set of a table) for reading `name`'s environment."""
        client = await self.client(name)
        meta = metadata or self.metadata
        cache = None

        async def set_of(logical: str) -> str | None:
            nonlocal cache
            if meta is not None:
                try:
                    return meta.get_entity(logical).entity_set_name
                except Exception:  # noqa: BLE001 - unknown table
                    return None
            try:
                if cache is None:
                    from d365tool.metadata.cache import MetadataCache

                    cache = MetadataCache(client, self.store(name))
                return (await cache.get(logical)).entity_set_name
            except Exception:  # noqa: BLE001 - unknown table: its lookups are noted
                return None

        return client, set_of

    async def dataverse_write(self, name: str) -> tuple[Any, Any, str, Any]:
        resolved, prof = self.profile(name)
        return await self.client(name), self.store(name), resolved, prof

    async def odata(self, name: str, write: bool = False) -> Any:
        key = name.lower()
        if key not in self._odata:
            _, prof = self.profile(name)
            if self._odata_factory is not None:
                self._odata[key] = self._odata_factory(prof)
            else:
                from d365tool.connectors.odata import open_client

                self._odata[key] = open_client(prof)
        return self._odata[key]

    async def aclose(self) -> None:
        for c in self._entered:
            try:
                await c.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001 - every client gets closed
                pass
        for c in self._odata.values():
            try:
                await c.aclose()
            except Exception:  # noqa: BLE001
                pass
        for s in self._owned_stores:
            s.close()
        self._entered, self._odata, self._owned_stores = [], {}, []


def _folder_for(run: dict[str, Any], rev_id: int, home: Path | None = None) -> Path:
    detail = detail_of(run)
    base = Path(detail["log_dir"]).parent if detail.get("log_dir") else (home or Path("logs"))
    folder = base / str(rev_id)
    if folder.exists():
        folder = base / f"{rev_id}-revert"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _check(store: Any, run_id: int) -> dict[str, Any]:
    run = store.get_run(run_id)
    if run is None:
        raise RevertRefused(f"no run {run_id}")
    st = run_status(store, run)
    if not st["available"]:
        raise RevertRefused(f"run {run_id} can't be reverted: {st['reason']}")
    return run


def _logger(folder: Path, on_event: Callable[[str], None] | None) -> Callable[[str], None]:
    path = folder / "revert.log"

    def log(msg: str) -> None:
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
        if on_event is not None:
            on_event(msg)

    return log


def _write_report(folder: Path, report: dict[str, Any]) -> None:
    atomic_write_text(folder / REPORT, json.dumps(report, default=str, indent=1))


def read_report(folder: Path | str | None) -> dict[str, Any] | None:
    if not folder:
        return None
    try:
        data = json.loads((Path(folder) / REPORT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("kind") == "revert" else None


def _base_report(
    run: dict[str, Any], rev_id: int, folder: Path, profile: str, dry: bool
) -> dict[str, Any]:
    return {
        "kind": "revert",
        "run_id": rev_id,
        "reverts": int(run["id"]),
        "reverted_kind": run["kind"],
        "name": run.get("target") or "",
        "profile": profile,
        "dry_run": dry,
        "status": "running",
        "started_at": time.time(),
        "finished_at": None,
        "log_dir": str(folder),
        "errors": [],
        "warnings": [],
    }


def _summary(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "totals": plans.totals(plan),
        "lines": plans.lines(plan),
        "skipped": [
            {
                **{k: s[k] for k in ("label", "entity", "profile", "url")},
                **x,
                "source_run": s.get("source_run"),
            }  # fmt: skip
            for s in plan["steps"]
            for x in s["skipped"]
        ],
        "files": plan["files"],
        "files_skipped": plan["files_skipped"],
        "sent": plan["sent"],
        "environments": sorted(
            {(s["profile"], s.get("url") or "") for s in plan["steps"] if s["actions"]}
        ),
    }


async def revert_dry_run(
    store: Any,
    profile_name: str,
    run_id: int,
    *,
    conns: Connections,
    on_event: Callable[[str], None] | None = None,
    on_start: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Plan the revert of `run_id` (nothing is written) and record it as a revert dry run;
    returns its report."""
    run = _check(store, run_id)
    sources = job_folders(store, run)
    rev_id = store.start_run("revert", f"run {run_id}")
    if on_start is not None:
        on_start(rev_id)
    folder = _folder_for(run, rev_id)
    log = _logger(folder, on_event)
    detail: dict[str, Any] = {
        "log_dir": str(folder),
        "dry_run": True,
        "reverts": run_id,
        "profile": profile_name,
    }
    store.set_run_detail(rev_id, json.dumps(detail))
    report = _base_report(run, rev_id, folder, profile_name, True)
    log(f"dry run of the revert of run {run_id} ({run['kind']} {run.get('target') or ''})")
    try:
        plan = await plans.build_plan(run, sources, conns=conns, log=log)
        plans.save(plan, folder)
        report.update(_summary(plan))
        report["warnings"] += plan["warnings"]
        report["review_file"] = str(folder / WORKBOOK)
        write_workbook(plan, folder / WORKBOOK, dry_run=True, revert_run=rev_id)
        report["change_files"] = write_change_files(plan, folder, None)
        report["status"] = "planned"
        report["has_work"] = plans.has_work(plan)
    except Exception as e:
        report["status"] = "failed"
        report["errors"].append(f"{type(e).__name__}: {e}")
        log(f"error: {type(e).__name__}: {e}")
    report["finished_at"] = time.time()
    _write_report(folder, report)
    t = report.get("totals") or {}
    store.finish_run(
        rev_id,
        report["status"],
        rows_read=sum(t.get(k, 0) for k in ("restore", "delete", "recreate", "skipped")),
        detail=json.dumps(
            {
                **detail,
                "totals": t,
                "errors": report["errors"][:5],
                **({"review": report["review_file"]} if report.get("review_file") else {}),
            }
        ),
    )
    log(f"finished: {report['status']}")
    if report["status"] == "failed" and on_event is None:
        raise RevertRefused("; ".join(report["errors"]))
    return report


def check_writes(plan: dict[str, Any], conns: Connections) -> None:
    """Refuse a real revert on a read-only environment or one a profile no longer points
    at."""
    for s in plan["steps"]:
        if not s["actions"]:
            continue
        name, prof = conns.profile(s["profile"])
        if not getattr(prof, "allow_writes", False):
            raise RevertRefused(
                f"{name} is read-only, so the revert can't be written; nothing was written. "
                "The revert dry run shows what it would do."
            )
        if s.get("url") and _norm_url(getattr(prof, "url", "")) != _norm_url(s["url"]):
            raise RevertRefused(
                f"profile {name} now points at {prof.url}, not {s['url']} (where the run "
                "wrote); nothing was written"
            )


def plan_of(store: Any, run_id: int, plan_run: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """The revert dry run `plan_run` of run `run_id` and its plan, checked."""
    pr = store.get_run(plan_run)
    d = detail_of(pr) if pr else {}
    if pr is None or pr["kind"] != "revert" or not d.get("dry_run"):
        raise RevertRefused(f"run {plan_run} isn't a dry run of a revert")
    if d.get("reverts") != run_id:
        raise RevertRefused(f"revert dry run {plan_run} is of run {d.get('reverts')}, not {run_id}")
    if pr["status"] != "planned":
        raise RevertRefused(f"revert dry run {plan_run} didn't finish ({pr['status']})")
    if d.get("applied_in") is not None:
        raise RevertRefused(
            f"revert dry run {plan_run} was already written in run {d['applied_in']}"
        )
    age = (time.time() - float(pr["started_at"])) / 3600
    if age > MAX_AGE_HOURS:
        raise RevertRefused(
            f"revert dry run {plan_run} is {age:.0f} hours old; do a new dry run of the revert"
        )
    return pr, plans.load(d["log_dir"])


def _set_detail(store: Any, run_id: int, **values: Any) -> None:
    run = store.get_run(run_id)
    if run is None:
        return
    d = detail_of(run)
    d.update(values)
    store.set_run_detail(run_id, json.dumps(d))


def _mark_reverted(store: Any, run: dict[str, Any], rev_id: int) -> None:
    """The run (and a flow's job runs in this store) say "reverted by run N"."""
    _set_detail(store, int(run["id"]), reverted_by=rev_id)
    folder = detail_of(run).get("log_dir")
    _report_mark(folder, rev_id)
    if run["kind"] == "flow":
        for job_id, f in job_folders(store, run):
            other = store.get_run(int(job_id)) if job_id is not None else None
            if other is not None and detail_of(other).get("log_dir") == str(f):
                _set_detail(store, int(job_id), reverted_by=rev_id)
                _report_mark(str(f), rev_id)


def _report_mark(folder: str | None, rev_id: int) -> None:
    """The run's report.json says it was reverted (its `revert` field)."""
    if not folder:
        return
    p = Path(folder) / REPORT
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    data["revert"] = {
        "available": False,
        "reason": f"already reverted by run {rev_id}",
        "reverted_by": rev_id,
    }
    try:
        atomic_write_text(p, json.dumps(data, default=str, indent=2))
    except OSError:
        pass


async def revert_for_real(
    store: Any,
    profile_name: str,
    run_id: int,
    *,
    conns: Connections,
    confirmed: bool,
    plan_run: int | None = None,
    on_event: Callable[[str], None] | None = None,
    on_start: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Write the revert of `run_id` (the plan of revert dry run `plan_run`, else of one made
    now); returns the revert's report."""
    if not confirmed:
        raise RevertRefused("a revert writes for real; it needs explicit confirmation")
    run = _check(store, run_id)
    if plan_run is None:
        dry = await revert_dry_run(store, profile_name, run_id, conns=conns)
        if dry["status"] != "planned":
            raise RevertRefused("the dry run of the revert failed: " + "; ".join(dry["errors"]))
        plan_run = int(dry["run_id"])
    _, plan = plan_of(store, run_id, plan_run)
    if not plans.has_work(plan):
        raise RevertRefused(
            "nothing to revert: every record and file is left alone (see the revert dry run)"
        )
    check_writes(plan, conns)
    rev_id = store.start_run("revert", f"run {run_id}")
    if on_start is not None:
        on_start(rev_id)
    folder = _folder_for(run, rev_id)
    log = _logger(folder, on_event)
    detail: dict[str, Any] = {
        "log_dir": str(folder),
        "dry_run": False,
        "reverts": run_id,
        "plan_run": plan_run,
        "profile": profile_name,
    }
    store.set_run_detail(rev_id, json.dumps(detail))
    _set_detail(store, plan_run, applied_in=rev_id)
    report = _base_report(run, rev_id, folder, profile_name, False)
    report["plan_run"] = plan_run
    report.update(_summary(plan))
    plans.save(plan, folder)
    log(f"revert of run {run_id} ({run['kind']} {run.get('target') or ''}), plan {plan_run}")
    result = await apply_plan(plan, conns=conns, folder=folder, run_id=rev_id, log=log)
    report["errors"] += result["errors"]
    done = {"ok": 0, CHANGED_SINCE: 0, "failed": 0, "not sent": 0}
    by_op = {"restore": 0, "delete": 0, "recreate": 0}
    for s in result["steps"]:
        for r in s["results"]:
            done[r["result"]] = done.get(r["result"], 0) + 1
            if r["result"] == "ok":
                by_op[r["op"]] += 1
    files_ok = sum(1 for f in result["files"] if f["result"] == "ok")
    files_bad = sum(1 for f in result["files"] if f["result"] != "ok")
    report["results"] = {
        "restored": by_op["restore"],
        "deleted": by_op["delete"],
        "recreated": by_op["recreate"],
        "changed_since_run": done.get(CHANGED_SINCE, 0),
        "failed": done.get("failed", 0),
        "not_sent": done.get("not sent", 0),
        "files_done": files_ok,
        "files_not_done": files_bad,
    }
    report["step_results"] = result["steps"]
    report["file_results"] = result["files"]
    written = done["ok"] + files_ok
    bad = done.get("failed", 0) + done.get(CHANGED_SINCE, 0) + done.get("not sent", 0) + files_bad
    if report["errors"] and not written:
        report["status"] = "failed"
    elif bad or report["errors"]:
        report["status"] = "completed_with_errors"
    else:
        report["status"] = "ok"
    try:
        write_workbook(plan, folder / WORKBOOK, dry_run=False, revert_run=rev_id, result=result)
        report["review_file"] = str(folder / WORKBOOK)
        report["change_files"] = write_change_files(plan, folder, result["steps"])
    except Exception as e:  # noqa: BLE001 - the revert's outcome doesn't depend on it
        report["warnings"].append(f"could not write the revert workbook: {e}")
    report["finished_at"] = time.time()
    if written:
        report["revert"] = {"available": True, "reason": None, "reverted_by": None}
    _write_report(folder, report)
    store.finish_run(
        rev_id,
        report["status"],
        rows_read=sum(len(s["actions"]) for s in plan["steps"]),
        rows_written=written,
        rows_failed=bad,
        detail=json.dumps(
            {
                **detail,
                "results": report["results"],
                "errors": report["errors"][:5],
                **({"review": report["review_file"]} if report.get("review_file") else {}),
                **({"revert_data": str(folder / "revert-data.sqlite")} if written else {}),
            }
        ),
    )
    if written:
        _mark_reverted(store, run, rev_id)
    log(f"finished: {report['status']}; " + json.dumps(report["results"]))
    return report
