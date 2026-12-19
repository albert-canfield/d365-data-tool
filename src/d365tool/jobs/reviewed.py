"""Apply exactly what a dry run reviewed, with a change check.

Every dry run of a job keeps its reviewed plan in its run folder (`reviewed-plan.sqlite`):
each Dataverse destination's chunk plans as planned (the records it would send), every
record it would update, upsert or delete stamped with the version it had when the dry run
read its current values (`@odata.etag`; an upsert of a record that didn't exist is marked
to stay a create), with those values, plus the job's hash, the profile and environment,
the job vars after the steps, and when the dry run finished.

A real run that applies the dry run (`RunOptions.apply_dry_run`, `d365 run JOB
--apply-dry-run N`) doesn't read the sources or run the steps before the destinations: it
starts from a copy of the dry run's staging database and writes exactly the planned
records, each update, upsert of an existing record and delete with `If-Match: <version>`
(`If-None-Match: *` for an upsert that creates). A record changed since the review is
refused (412) and counted `changed_since_review`, never sent again automatically; the
run writes those rows to a "changed since review" file with the reviewed, current and new
values. Other destinations (files, databases, HTTP, email) and file actions are produced
from the dry run's staged tables, as the dry run previewed them.

It is refused unless the dry run planned, finished without errors (and without a guard
that stops a real run), is of the same job
(`job_hash`: the job's definition and vars), ran on the same profile and environment, is
at most `max_age` hours old (default 24, `apply_max_age` in the job) and was not applied
before. The runs that applied it are kept in the store's `kv` (`applied:<dry run>`, in
order); only the last can be continued: resumed (`--resume`), or its failed and unsent
rows written again with their original versions (`--retry-failed`).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from d365tool.write.changes import _Sheet
from d365tool.write.compare import COMPARED_OPS, version_of

if TYPE_CHECKING:
    from d365tool.config import Profile
    from d365tool.jobs.models import Job
    from d365tool.store import Store

REVIEWED_FILE = "reviewed-plan.sqlite"
DEFAULT_MAX_AGE_HOURS = 24.0
KV_PREFIX = "applied:"
CHANGED = "changed_since_review"
CHANGED_SUFFIX = " - changed since review"
# The current values a reviewed record had (kept in the plan's record, not sent).
REVIEWED_KEY = "reviewed"
# Rows a retry doesn't write again (they were written, or can't be).
NOT_RETRIED = "NOT_RETRIED"
FINISHED = ("ok", "completed_with_errors", "failed")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS info (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dests (
    dest INTEGER PRIMARY KEY,
    profile TEXT NOT NULL,
    url TEXT,
    versions_ok INTEGER NOT NULL,
    report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
    dest INTEGER NOT NULL,
    chunk INTEGER NOT NULL,
    meta TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY (dest, chunk)
);
"""


class ApplyRefused(Exception):
    """The reviewed plan can't be applied (the reason is the message)."""


def job_hash(job: Job, vars: dict[str, Any]) -> str:
    """The job's definition and vars: a reviewed plan is applied only to the same."""
    body = job.model_dump(mode="json", by_alias=True)
    text = json.dumps({"job": body, "vars": vars}, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def input_files(job: Job, base_dir: Path) -> dict[str, str]:
    """The local files the job reads (source files, script files) with their content hash,
    leaving out files a job in the same folder writes (a flow makes those itself): a
    reviewed plan is applied only while these are unchanged, so a price list edited after
    the review needs a new dry run."""
    from d365tool.jobs.io import load_job

    produced: set[Path] = set()
    for y in sorted(base_dir.glob("*.y*ml")):
        try:
            other = load_job(y)
        except Exception:
            continue
        for d in other.destinations:
            path = getattr(d, "path", None)
            if isinstance(path, str) and path:
                full = (base_dir / path).resolve()
                produced |= {full, full.with_name(f"{full.stem} (dry run){full.suffix}")}
    names = [getattr(s, "path", None) for s in job.sources.values()]
    names += [getattr(s.script, "file", None) for s in job.steps if s.script is not None]
    out: dict[str, str] = {}
    for name in names:
        if not isinstance(name, str) or not name or "{" in name:
            continue
        full = (base_dir / name).resolve()
        digest = file_hash(full) if full not in produced else None
        if digest:
            out[str(full)] = digest
    return out


def stamp(records: list[dict[str, Any]], current: dict[int, Any] | None) -> bool:
    """Give each planned update, upsert and delete the version its record had when read
    (`current`: input row -> the record's current values, None when not found), and send it
    through `$batch` so it carries `If-Match`. Returns False when a record that needs one
    got none (the values couldn't be read)."""
    ok = True
    for rec in records:
        if str(rec.get("op")) not in COMPARED_OPS or rec.get("request") or rec.get("also_ids"):
            continue
        row = int(rec["row"])
        if current is None or row not in current:
            if rec.get("record_id") or rec.get("key_path"):
                ok = False
            continue
        cur = current[row]
        if cur is None:
            if rec["op"] == "upsert":
                rec["if_none_match"] = True
                rec["batch_only"] = True
            continue
        tag = version_of(cur)
        if not tag:
            ok = False
            continue
        rec["etag"] = tag
        rec["batch_only"] = True
        rec[REVIEWED_KEY] = {k: v for k, v in cur.items() if not k.startswith("@odata.")}
    return ok


class ReviewedWriter:
    """The reviewed plan a dry run keeps in its run folder."""

    def __init__(self, folder: Path) -> None:
        self.path = folder / REVIEWED_FILE
        self.path.unlink(missing_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.executescript(_SCHEMA)
        # Destinations whose records couldn't all be given a version.
        self.missing: set[int] = set()

    def add_chunk(
        self,
        dest: int,
        chunk: int,
        meta: dict[str, Any],
        plan_json: str,
        data: bytes,
        versions_ok: bool,
    ) -> None:
        if not versions_ok:
            self.missing.add(dest)
        self.db.execute(
            "INSERT OR REPLACE INTO chunks VALUES (?,?,?,?,?)",
            (dest, chunk, json.dumps(meta), plan_json, data),
        )
        self.db.commit()

    def dest_done(self, dest: int, profile: str, url: str | None, report: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO dests VALUES (?,?,?,?,?)",
            (dest, profile, url, 0 if dest in self.missing else 1, report),
        )
        self.db.commit()

    def finish(self, info: dict[str, Any]) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO info VALUES (?,?)",
            [(k, json.dumps(v, default=str)) for k, v in info.items()],
        )
        self.db.commit()
        self.close()

    def close(self) -> None:
        try:
            self.db.close()
        except sqlite3.Error:
            pass


@dataclass
class Reviewed:
    """A dry run's reviewed plan, as an applying run reads it."""

    run_id: int
    folder: Path
    info: dict[str, Any]
    dests: dict[int, dict[str, Any]] = field(default_factory=dict)

    @property
    def path(self) -> Path:
        return self.folder / REVIEWED_FILE

    @property
    def database(self) -> Path:
        return self.folder / "job.sqlite"

    def chunks(self, dest: int) -> list[tuple[dict[str, Any], str, bytes]]:
        """(meta, plan JSON, packed records) of each chunk of a destination, in order."""
        db = sqlite3.connect(self.path)
        try:
            cur = db.execute(
                "SELECT meta, plan_json, data FROM chunks WHERE dest=? ORDER BY chunk", (dest,)
            )
            return [(json.loads(m), p, bytes(d)) for m, p, d in cur.fetchall()]
        finally:
            db.close()


def read_reviewed(run_id: int, folder: Path) -> Reviewed:
    path = folder / REVIEWED_FILE
    if not path.is_file():
        raise ApplyRefused(
            f"dry run {run_id} has no reviewed plan (its run folder is gone, or an earlier "
            "version of the app made it); do a new dry run"
        )
    db = sqlite3.connect(path)
    try:
        info = {k: json.loads(v) for k, v in db.execute("SELECT key, value FROM info")}
        dests = {
            int(r[0]): {
                "profile": r[1],
                "url": r[2],
                "versions_ok": bool(r[3]),
                "report": json.loads(r[4]),
            }
            for r in db.execute("SELECT dest, profile, url, versions_ok, report FROM dests")
        }
    except sqlite3.Error as e:
        raise ApplyRefused(f"dry run {run_id}: its reviewed plan can't be read ({e})") from None
    finally:
        db.close()
    if not info.get("complete"):
        raise ApplyRefused(f"dry run {run_id} did not finish; do a new dry run")
    return Reviewed(run_id, folder, info, dests)


def _detail(store: Store, run: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    ctl = store.control_get(int(run["id"]))
    for raw in (ctl["detail"] if ctl else None, run.get("detail")):
        try:
            got = json.loads(raw or "{}")
        except ValueError:
            continue
        if isinstance(got, dict):
            out.update(got)
    return out


def chain(store: Store, dry_run_id: int) -> list[dict[str, Any]]:
    """The runs that applied a dry run, in order: `{"run", "kind" (apply / retry), "of"
    (the run a retry continued), "plans" (destination index -> plan ids)}`."""
    raw = store.kv_get(f"{KV_PREFIX}{dry_run_id}")
    try:
        got = json.loads(raw) if raw else []
    except ValueError:
        return []
    return got if isinstance(got, list) else []


def _save_chain(store: Store, dry_run_id: int, entries: list[dict[str, Any]]) -> None:
    store.kv_set(f"{KV_PREFIX}{dry_run_id}", json.dumps(entries))


def add_run(store: Store, dry_run_id: int, run_id: int, kind: str, of: int | None) -> None:
    entries = [e for e in chain(store, dry_run_id) if e.get("run") != run_id]
    entry: dict[str, Any] = {"run": run_id, "kind": kind, "at": time.time(), "plans": {}}
    if of is not None:
        entry["of"] = of
    _save_chain(store, dry_run_id, [*entries, entry])


def set_plans(store: Store, dry_run_id: int, run_id: int, dest: int, plans: list[str]) -> None:
    entries = chain(store, dry_run_id)
    for e in entries:
        if e.get("run") == run_id:
            e.setdefault("plans", {})[str(dest)] = plans
    _save_chain(store, dry_run_id, entries)


def entry_of(store: Store, dry_run_id: int, run_id: int) -> dict[str, Any] | None:
    return next((e for e in chain(store, dry_run_id) if e.get("run") == run_id), None)


def applied_runs(store: Store, dry_run_id: int) -> list[int]:
    return [int(e["run"]) for e in chain(store, dry_run_id) if e.get("run") is not None]


@dataclass
class ApplyCheck:
    """What a run that applies (or retries, or resumes) a reviewed plan was checked
    against."""

    reviewed: Reviewed
    # The run whose failed rows a retry writes again.
    retry_of: int | None = None


def check(
    store: Store,
    dry_run_id: int,
    job: Job,
    vars: dict[str, Any],
    profile_name: str,
    profile: Profile,
    *,
    max_age_hours: float,
    retry_of: int | None = None,
    resuming: int | None = None,
    now: float | None = None,
) -> ApplyCheck:
    """The reviewed plan of `dry_run_id`, if this run may apply it (else `ApplyRefused`).

    `retry_of`: the applying run whose failed rows this run writes again (it must be the
    last run of the dry run). `resuming`: the applying run being continued."""
    now = time.time() if now is None else now
    run = store.get_run(dry_run_id)
    if run is None or run["kind"] != "job":
        raise ApplyRefused(
            f"no job run {dry_run_id} on profile '{profile_name}' (a dry run is applied on "
            "the profile it ran on)"
        )
    if run["target"] != job.job:
        raise ApplyRefused(f"run {dry_run_id} is of job '{run['target']}', not '{job.job}'")
    detail = _detail(store, run)
    if not detail.get("dry_run"):
        raise ApplyRefused(f"run {dry_run_id} is not a dry run")
    if detail.get("local_only") or job.local_only:
        raise ApplyRefused("a local-only job writes no environment; there is nothing to apply")
    if run["status"] != "planned":
        raise ApplyRefused(
            f"dry run {dry_run_id} did not finish successfully ({run['status']}); fix it and "
            "do a new dry run"
        )
    if detail.get("errors"):
        raise ApplyRefused(f"dry run {dry_run_id} found errors: {detail['errors'][0]}")
    folder = detail.get("log_dir")
    if not folder:
        raise ApplyRefused(f"dry run {dry_run_id} has no run folder")
    rv = read_reviewed(dry_run_id, Path(folder))
    info = rv.info
    if info.get("job_hash") != job_hash(job, vars):
        raise ApplyRefused(
            f"the job (or its vars) changed since dry run {dry_run_id}; do a new dry run "
            "and review it"
        )
    if "inputs" not in info:
        raise ApplyRefused(
            f"dry run {dry_run_id} was made by an earlier version of the app, which didn't "
            "record its input files; do a new dry run and review it"
        )
    for path, digest in info["inputs"].items():
        if file_hash(Path(path)) != digest:
            raise ApplyRefused(
                f"{Path(path).name} changed since dry run {dry_run_id}; do a new dry run and "
                "review it"
            )
    if str(info.get("profile", "")).lower() != profile_name.lower():
        raise ApplyRefused(
            f"dry run {dry_run_id} ran on profile '{info.get('profile')}', not '{profile_name}'"
        )
    if (info.get("url") or "") != (profile.url or ""):
        raise ApplyRefused(
            f"profile '{profile_name}' now points at {profile.url or 'no environment'}; dry "
            f"run {dry_run_id} read {info.get('url')}"
        )
    if info.get("environment_errors"):
        raise ApplyRefused(
            f"dry run {dry_run_id} found environment mismatches: {info['environment_errors'][0]}"
        )
    if info.get("guard_stops"):
        raise ApplyRefused(
            f"in dry run {dry_run_id} a guard with on_fail: stop failed on "
            f"{', '.join(info['guard_stops'])}; fix the data and do a new dry run"
        )
    if info.get("precision_stops"):
        raise ApplyRefused(
            f"in dry run {dry_run_id} numbers with more decimals than their column keeps "
            f"stop {', '.join(info['precision_stops'])}; round them (or set options "
            "precision) and do a new dry run"
        )
    if not info.get("writes"):
        raise ApplyRefused(f"dry run {dry_run_id} planned no writes; there is nothing to apply")
    entries = chain(store, dry_run_id)
    last = int(entries[-1]["run"]) if entries else None
    if resuming is not None:
        if last != resuming:
            raise ApplyRefused(
                f"run {resuming} can't be resumed: run {last} continued it"
                if last is not None
                else f"run {resuming} didn't apply dry run {dry_run_id}"
            )
        return ApplyCheck(rv, retry_of)
    if retry_of is not None:
        if last != retry_of:
            raise ApplyRefused(
                f"run {retry_of} didn't apply dry run {dry_run_id}"
                if last is None or retry_of not in applied_runs(store, dry_run_id)
                else f"run {retry_of} was already continued by run {last}; retry that one"
            )
        prev = store.get_run(retry_of)
        status = prev["status"] if prev else "missing"
        if status not in FINISHED:
            raise ApplyRefused(
                f"run {retry_of} is {status}; resume it (--resume {retry_of}) instead"
            )
        return ApplyCheck(rv, retry_of)
    if last is not None:
        raise ApplyRefused(
            f"dry run {dry_run_id} was already applied in run {last}; to write the rows that "
            f"failed or weren't sent, use --retry-failed {last}"
        )
    age = now - float(info.get("finished_at") or 0)
    if age > max_age_hours * 3600:
        raise ApplyRefused(
            f"dry run {dry_run_id} is {age / 3600:.1f} hours old; a reviewed plan is applied "
            f"within {max_age_hours:g} hours (apply_max_age); do a new dry run"
        )
    return ApplyCheck(rv)


def applied_from(store: Store, run_id: int) -> tuple[int | None, int | None]:
    """(dry run applied, run retried) of a run, from its run detail."""
    run = store.get_run(run_id)
    if run is None:
        return None, None
    detail = _detail(store, run)
    dry = detail.get("applied_from")
    of = detail.get("retry_of")
    return (int(dry) if dry is not None else None, int(of) if of is not None else None)


def can_apply(store: Store, run: dict[str, Any], max_age_hours: float) -> str | None:
    """Why a run can't be applied (None: it can), without the job at hand: the checks the
    app makes before offering "Run this reviewed plan for real"."""
    detail = _detail(store, run)
    if run["kind"] != "job" or not detail.get("dry_run"):
        return "not a dry run"
    if detail.get("local_only"):
        return "a local-only run writes no environment"
    if run["status"] != "planned" or detail.get("errors"):
        return "the dry run didn't finish successfully"
    try:
        rv = read_reviewed(int(run["id"]), Path(detail.get("log_dir") or ""))
    except ApplyRefused as e:
        return str(e)
    if not rv.info.get("writes"):
        return "the dry run planned no writes"
    if rv.info.get("environment_errors"):
        return "the dry run found environment mismatches"
    if rv.info.get("guard_stops"):
        return "a guard with on_fail: stop failed in the dry run"
    if rv.info.get("precision_stops"):
        return "numbers with more decimals than their column keeps stop the dry run"
    runs = applied_runs(store, int(run["id"]))
    if runs:
        return f"already applied in run {runs[-1]}"
    age = time.time() - float(rv.info.get("finished_at") or 0)
    if age > max_age_hours * 3600:
        return f"the dry run is {age / 3600:.1f} hours old (more than {max_age_hours:g})"
    return None


def file_hash(path: Path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def flow_tasks(
    store: Store,
    flow_run_id: int,
    flow_name: str,
    path: Path,
    *,
    env: str | None,
    max_age_hours: float,
    resuming: int | None = None,
    now: float | None = None,
) -> dict[str, int]:
    """Task path -> the job dry run it made, of a flow dry run a flow run applies (else
    `ApplyRefused`): the same flow file, unchanged, in the same environment, not too old and
    not applied before. Each job task's own reviewed plan is checked when it runs."""
    run = store.get_run(flow_run_id)
    if run is None or run["kind"] != "flow":
        raise ApplyRefused(f"no flow run {flow_run_id} in this profile's store")
    if run["target"] != flow_name:
        raise ApplyRefused(f"run {flow_run_id} is of flow '{run['target']}', not '{flow_name}'")
    detail = _detail(store, run)
    if not detail.get("dry_run") or detail.get("local_only"):
        raise ApplyRefused(f"flow run {flow_run_id} is not a dry run")
    if run["status"] != "planned":
        raise ApplyRefused(
            f"flow dry run {flow_run_id} did not finish successfully ({run['status']})"
        )
    if not detail.get("file_hash") or detail.get("file_hash") != file_hash(path):
        raise ApplyRefused(
            f"the flow file changed since dry run {flow_run_id} (or an earlier version of the "
            "app made it); do a new dry run"
        )
    if (detail.get("env") or None) != (env or None):
        raise ApplyRefused(
            f"flow dry run {flow_run_id} ran in environment '{detail.get('env') or '-'}', not "
            f"'{env or '-'}'"
        )
    runs = applied_runs(store, flow_run_id)
    if resuming is not None:
        if not runs or runs[-1] != resuming:
            raise ApplyRefused(f"run {resuming} didn't apply flow dry run {flow_run_id}")
    else:
        if runs:
            raise ApplyRefused(f"flow dry run {flow_run_id} was already applied in run {runs[-1]}")
        now = time.time() if now is None else now
        age = now - float(run["finished_at"] or 0)
        if age > max_age_hours * 3600:
            raise ApplyRefused(
                f"flow dry run {flow_run_id} is {age / 3600:.1f} hours old; a reviewed plan is "
                f"applied within {max_age_hours:g} hours; do a new dry run"
            )
    try:
        report = json.loads(
            (Path(detail.get("log_dir") or "") / "report.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        raise ApplyRefused(f"flow dry run {flow_run_id}: its report is gone") from None
    out: dict[str, int] = {}
    for p, t in (report.get("tasks") or {}).items():
        runs_of = t.get("job_runs") if isinstance(t, dict) else None
        if runs_of:
            out[p] = int(runs_of[-1])
    return out


def nothing_reviewed(store: Store, dry_run_id: int) -> bool:
    """Whether a finished dry run planned no writes at all (applying it does nothing)."""
    run = store.get_run(dry_run_id)
    if run is None or run["status"] != "planned":
        return False
    try:
        rv = read_reviewed(dry_run_id, Path(_detail(store, run).get("log_dir") or ""))
    except ApplyRefused:
        return False
    return not rv.info.get("writes")


def run_vars(job: Job, given: dict[str, Any]) -> dict[str, Any]:
    """The vars a run of `job` starts with (as `JobRunner` makes them)."""
    from d365tool.jobs.runner import _sql_value

    return {k: _sql_value(v) for k, v in {**job.vars, **given}.items()}


def precheck(
    store: Store,
    job: Job,
    profile_name: str,
    profile: Profile,
    *,
    dry_run_id: int | None = None,
    retry_of: int | None = None,
    max_age_hours: float | None = None,
    vars: dict[str, Any] | None = None,
) -> ApplyCheck:
    """`check` as the command line and the app make it before asking to go ahead (the run
    checks again). `retry_of` alone names the dry run through the run it continues."""
    if retry_of is not None:
        was, _ = applied_from(store, retry_of)
        if was is None:
            raise ApplyRefused(
                f"run {retry_of} didn't apply a dry run; --retry-failed continues a run that "
                "applied one (--apply-dry-run)"
            )
        if dry_run_id is not None and dry_run_id != was:
            raise ApplyRefused(f"run {retry_of} applied dry run {was}, not {dry_run_id}")
        dry_run_id = was
    if dry_run_id is None:
        raise ApplyRefused("no dry run to apply")
    return check(
        store,
        dry_run_id,
        job,
        run_vars(job, vars or {}),
        profile_name,
        profile,
        max_age_hours=job.apply_max_age if max_age_hours is None else max_age_hours,
        retry_of=retry_of,
    )


def dry_report(rv: Reviewed) -> dict[str, Any] | None:
    """The reviewed dry run's report.json."""
    try:
        got = json.loads((rv.folder / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def changed_path(folder: Path, job: str, label: str) -> Path:
    from d365tool.oscompat import safe_name

    stem = f"{safe_name(job, default='job')} - {safe_name(label, default='destination')}"
    return folder / f"{stem}{CHANGED_SUFFIX}.csv"


class ChangedFile:
    """The rows a change check refused: what the review saw, what the record holds now and
    what would have been written, column by column."""

    def __init__(self, path: Path, table: str, keys: list[str]) -> None:
        self.table = table
        self.sheet = _Sheet(path, ["action", "table", *keys], ["changed since review", "reason"])

    @property
    def rows(self) -> int:
        return self.sheet.rows

    def add(
        self,
        action: str,
        keys: dict[str, Any],
        columns: list[tuple[str, Any, Any, Any]],
        changed: list[str],
        reason: str,
    ) -> None:
        """`columns`: (column, reviewed value, current value, new value)."""
        row: dict[str, Any] = {"action": action, "table": self.table, **keys}
        for col, was, now, new in columns:
            row[f"{col} (reviewed)"] = was
            row[f"{col} (now)"] = now
            row[f"{col} (new)"] = new
        row["changed since review"] = ", ".join(changed)
        row["reason"] = reason
        self.sheet.add(row)

    def close(self) -> None:
        self.sheet.write()

    def discard(self) -> None:
        self.sheet.discard()
