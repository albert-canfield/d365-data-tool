"""The job runner's side of applying a reviewed dry run, and of the change check.

A dry run keeps its reviewed plan (`jobs.reviewed.ReviewedWriter`); a run that applies it
starts from a copy of the dry run's staging database, skips the sources and steps the
destinations read (they ran in the dry run), imports each Dataverse destination's chunk
plans as they were reviewed and writes them with the change check. `write_if_unchanged`
gives a normal real run the same check, with versions read while planning. Rows refused
because their record changed go to a "changed since review" file in the run folder's
`changes/`.

`ReviewedRun` is a mixin of `JobRunner`: it uses the runner's state and helpers.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from d365tool.jobs import reviewed
from d365tool.write.changes import CHANGES_DIR, key_values, record_values
from d365tool.write.compare import (
    CompareError,
    column_attrs,
    compare_values,
    is_compared,
    result_column,
    shown,
    values_same,
)
from d365tool.write.engine import (
    WritePlan,
    deterministic_id,
    import_plan,
    load_plan_data,
    pack_plan_data,
    save_plan_data,
    unpack_plan_data,
)
from d365tool.write.executor import CHANGED

if TYPE_CHECKING:
    from d365tool.write.engine import RunResult
    from d365tool.write.payloads import Record

# Statuses of an earlier run's destination that a retry doesn't repeat.
DONE_STATUSES = ("ok", "planned")


class ReviewedRun:
    """Mixin of `JobRunner` (see the module docstring)."""

    def _init_review(self: Any) -> None:
        self._apply: reviewed.ApplyCheck | None = None
        self._review_out: reviewed.ReviewedWriter | None = None
        # Destination node id -> the change check's re-read of refused records.
        self._rechecks: dict[str, Any] = {}
        # Nodes a run that applies a dry run takes from it (sources and steps).
        self._reviewed_nodes: set[str] | None = None
        self._retried: dict[str, Any] | None = None

    @property
    def _applying(self: Any) -> bool:
        return self._apply is not None

    # checks and run setup

    def _check_apply(self: Any) -> None:
        """Check a run that applies a dry run (or retries or resumes such a run) before it
        starts; refused with JobRefused."""
        from d365tool.jobs.runner import JobRefused

        o = self.opts
        dry_id, retry, resuming = o.apply_dry_run, o.retry_failed, None
        if self.resume_from is not None:
            was, of = reviewed.applied_from(self.store, self.resume_from)
            if was is None:
                if dry_id is not None or retry is not None:
                    raise JobRefused(f"run {self.resume_from} didn't apply a dry run")
                return
            dry_id, retry, resuming = was, of, self.resume_from
        elif retry is not None:
            was, _ = reviewed.applied_from(self.store, retry)
            if was is None:
                raise JobRefused(
                    f"run {retry} didn't apply a dry run; --retry-failed continues a run that "
                    "applied one (--apply-dry-run)"
                )
            if dry_id is not None and dry_id != was:
                raise JobRefused(f"run {retry} applied dry run {was}, not {dry_id}")
            dry_id = was
        if dry_id is None:
            return
        if o.dry_run:
            raise JobRefused("a dry run can't apply a dry run")
        if self.local_only:
            raise JobRefused("a local-only run writes no environment; it can't apply a dry run")
        max_age = o.apply_max_age if o.apply_max_age is not None else self.job.apply_max_age
        try:
            self._apply = reviewed.check(
                self.store,
                dry_id,
                self.job,
                self._vars0,
                self.profile_name,
                self.profile,
                max_age_hours=max_age,
                retry_of=retry,
                resuming=resuming,
            )
        except reviewed.ApplyRefused as e:
            raise JobRefused(str(e)) from None
        if resuming is None and not self._apply.reviewed.database.is_file():
            raise JobRefused(f"dry run {dry_id}: its staging database is gone; do a new dry run")
        self.opts = replace(self.opts, apply_dry_run=dry_id, retry_failed=retry)
        if retry is not None:
            self._retried = _report_of(self.store, retry)

    def _apply_detail(self: Any) -> dict[str, Any]:
        """Run-history detail of a run that applied a dry run."""
        if self._apply is None:
            return {}
        out: dict[str, Any] = {"applied_from": self._apply.reviewed.run_id}
        if self._apply.retry_of is not None:
            out["retry_of"] = self._apply.retry_of
        rep = self.report
        if rep is not None and rep.changed_since_review:
            out[CHANGED] = rep.changed_since_review
        return out

    def _start_review(self: Any, run_id: int, db_path: Path) -> None:
        """A run applying a dry run starts from a copy of its staging database and is
        recorded against it; a dry run starts its reviewed plan."""
        if self._apply is not None:
            rv = self._apply.reviewed
            if self.resume_from is None:
                _copy_database(rv.database, db_path)
                kind = "retry" if self._apply.retry_of is not None else "apply"
                reviewed.add_run(self.store, rv.run_id, run_id, kind, self._apply.retry_of)
        elif self.opts.dry_run and not self.local_only:
            try:
                self._review_out = reviewed.ReviewedWriter(self.run_dir)
            except (OSError, sqlite3.Error) as e:
                self.log(f"warning: could not keep the reviewed plan: {e}")

    def _apply_vars(self: Any) -> None:
        """Vars the dry run's steps set (row counts), as the destinations saw them."""
        if self._apply is None:
            return
        rv = self._apply.reviewed
        self.vars.update(rv.info.get("vars") or {})
        what = (
            f"writing again the rows run {self._apply.retry_of} didn't write, from"
            if self._apply.retry_of is not None
            else "applying"
        )
        self.log(
            f"{what} the reviewed plan of dry run {rv.run_id}: the sources are not read "
            "again, and each record is written only if unchanged since the review"
        )

    def _from_review(self: Any, node: str, order: list[str]) -> bool:
        """A run applying a dry run takes every source and step the destinations read from
        the dry run (its staging database); True when `node` is one of them."""
        if self._apply is None or node.startswith("dest["):
            return False
        if self._reviewed_nodes is None:
            deps = self.job._deps()
            after: set[str] = set()
            for n in order:
                if n.startswith("dest[") or deps.get(n, set()) & after:
                    after.add(n)
            self._reviewed_nodes = {n for n in order if n not in after}
        if node not in self._reviewed_nodes:
            return False
        rv = self._apply.reviewed
        rep = self.report
        if node in self._sources_low:
            name = self._sources_low[node]
            got = (rv.info.get("sources") or {}).get(name)
            if isinstance(got, dict):
                rep.sources[name] = {**got, "from_dry_run": rv.run_id}
        else:
            name = self._steps_low[node].name
            if name in (rv.info.get("steps") or {}):
                rep.steps[name] = rv.info["steps"][name]
        nid = self._node_id(node)
        rep.skipped_nodes.append(nid)
        self._ev("node_skipped", nid, message=f"as reviewed in dry run {rv.run_id}")
        self.log(f"{nid}: as reviewed in dry run {rv.run_id} (not read again)")
        return True

    def _done_in_retried(self: Any, i: int) -> bool:
        """A retry doesn't repeat a non-Dataverse destination the retried run completed."""
        from d365tool.jobs.models import DataverseDestination
        from d365tool.jobs.runner import DestinationReport

        if self._retried is None or isinstance(self.job.destinations[i], DataverseDestination):
            return False
        prev = next(
            (x for x in self._retried.get("destinations") or [] if x.get("index") == i), None
        )
        if prev is None or prev.get("status") not in DONE_STATUSES:
            return False
        dr = DestinationReport.model_validate(prev)
        note = f"done in run {self._apply.retry_of}; not repeated"
        dr.warnings = [note]
        self.report.destinations.append(dr)
        d = self.job.destinations[i]
        if d.name:
            self._copy_output(d, self._resolve_table(d.from_))
        nid = self._node_id(f"dest[{i}]")
        self._ev("node_skipped", nid, message=note)
        self.log(f"{dr.label}: {note}")
        self._dest_done(f"dest[{i}]", dr, 0)
        return True

    def _post_done_before(self: Any) -> bool:
        """A retry doesn't repeat the file actions the retried run did."""
        if self._retried is None or not self._retried.get("post"):
            return False
        self.log(f"file actions: done in run {self._apply.retry_of}; not repeated")
        return True

    # Dataverse destinations

    def _reviewed_plans(
        self: Any, i: int, d: Any, dr: Any, conn: Any, nid: str
    ) -> list[dict[str, Any]]:
        """The chunk plans a run applying a dry run writes: the dry run's as reviewed, or
        for a retry the rows the retried run didn't write. Stored as new plans."""
        from d365tool.jobs.runner import JOB_PLAN_TTL, DestinationReport

        assert self._apply is not None
        rv = self._apply.reviewed
        info = rv.dests.get(i)
        if info is None:
            self._fail(dr, f"dry run {rv.run_id} has no reviewed plan for it", stop=True)
        if str(info["profile"]).lower() != conn.name.lower() or (info["url"] or "") != (
            conn.profile.url or ""
        ):
            self._fail(
                dr,
                f"dry run {rv.run_id} planned it for profile '{info['profile']}' "
                f"({info['url']}); it now writes to '{conn.name}' ({conn.profile.url})",
                stop=True,
            )
        saved = DestinationReport.model_validate(info["report"])
        if saved.placeholder_rows:
            self._fail(
                dr,
                f"{saved.placeholder_rows} of its rows use the ids of records an earlier "
                "destination creates, which the dry run only had placeholders for; this "
                "reviewed plan can't be applied as it is: run the job instead",
                stop=True,
            )
        if not info["versions_ok"]:
            why = " (the job says compare: false)" if not self.job.compare else ""
            self._fail(
                dr,
                f"dry run {rv.run_id} couldn't read the current version of every record it "
                f"changes{why}, so changes since the review can't be detected; do a new dry "
                "run",
                stop=True,
            )
        chunks = rv.chunks(i)
        retry_of = self._apply.retry_of
        prev = None
        if retry_of is not None:
            entry = reviewed.entry_of(self.store, rv.run_id, retry_of) or {}
            prev = (entry.get("plans") or {}).get(str(i))
            if prev is not None and len(prev) != len(chunks):
                self._fail(dr, f"run {retry_of}'s plans don't match the dry run's", stop=True)
        seed = f"{self.report.run_id}:{nid}" if d.options.deterministic_ids else None
        plans: list[dict[str, Any]] = []
        for n, (meta, plan_json, blob) in enumerate(chunks):
            if prev is not None:
                plan, data = self._retry_chunk(conn, prev[n], retry_of, dr)
            else:
                plan = WritePlan.model_validate_json(plan_json)
                data = unpack_plan_data(blob)
                if seed is not None:
                    for rec in data["records"]:
                        if rec["op"] == "create" and not rec.get("record_id"):
                            if not rec.get("request"):
                                rec["record_id"] = deterministic_id(
                                    seed, int(meta["offset"]) + int(rec["row"])
                                )
                                rec["client_id"] = True
            new = import_plan(conn.store, plan, data, ttl_seconds=JOB_PLAN_TTL)
            plans.append(
                {
                    "plan_id": new.id,
                    "rows": meta["rows"],
                    "offset": meta["offset"],
                    "total": new.total,
                    "invalid": new.invalid_count,
                    "unchanged": new.unchanged_count,
                    "skipped": new.skipped_count - new.unchanged_count,
                }
            )
        reviewed.set_plans(
            self.store, rv.run_id, self.report.run_id, i, [p["plan_id"] for p in plans]
        )
        if prev is None:
            for f in (
                "counts",
                "invalid",
                "unchanged",
                "skipped",
                "first_invalid",
                "samples",
                "warnings",
                "null_keys",
                "value_stats",
                "guards",
                "held_by_guard",
                "guard_clamped",
            ):
                setattr(dr, f, getattr(saved, f))
        else:
            dr.counts = {}
            for p in plans:
                plan = load_plan_data(conn.store, p["plan_id"])
                for rec in plan["records"]:
                    dr.counts[rec["op"]] = dr.counts.get(rec["op"], 0) + 1
            dr.skipped = sum(p["skipped"] for p in plans)
            dr.unchanged = sum(p["unchanged"] for p in plans)
        dr.plan_id = plans[0]["plan_id"] if plans else None
        dr.chunks = len(plans)
        what = f"rows run {retry_of} didn't write" if prev is not None else "plan"
        self.log(
            f"{dr.label}: the reviewed {what} of dry run {rv.run_id}: "
            + (", ".join(f"{k} {v}" for k, v in dr.counts.items() if v) or "nothing to write")
        )
        return plans

    def _retry_chunk(
        self: Any, conn: Any, plan_id: str, retry_of: int, dr: Any
    ) -> tuple[WritePlan, dict[str, Any]]:
        """A chunk of a retry: the records of the retried run's chunk plan that failed or
        weren't sent, with their versions; every other row is skipped."""
        row = conn.store.get_plan(plan_id)
        if row is None:
            self._fail(dr, f"run {retry_of}'s plan {plan_id} is gone", stop=True)
        plan = WritePlan.model_validate_json(row["plan_json"])
        data = unpack_plan_data(row["records"])
        wr = row["executed_run_id"]
        ops = {int(o["row_index"]): o["result"] for o in conn.store.write_ops(wr)} if wr else {}
        keep = [r for r in data["records"] if ops.get(int(r["row"])) in (None, "failed")]
        again = {int(r["row"]) for r in keep}
        skipped = []
        for k in range(1, len(data["rows"]) + 1):
            if k in again:
                continue
            res = ops.get(k)
            why = f"{res} in run {retry_of}" if res else f"not written in run {retry_of}"
            skipped.append(
                {"row": k, "code": reviewed.NOT_RETRIED, "message": why, "match_key": ""}
            )
        return plan, {**data, "records": keep, "invalid": [], "skipped": skipped}

    async def _stamp_versions(
        self: Any,
        d: Any,
        dr: Any,
        conn: Any,
        wm: Any,
        plans: list[dict[str, Any]],
        input_cols: list[str],
    ) -> None:
        """`write_if_unchanged`: read the version of every record the plans change and keep
        it with the record, so it is written only if unchanged since."""
        if d.action == "create":
            return
        reader = self._current_reader(d, dr, conn, wm, progress=False)
        missing = False
        for ch in plans:
            data = load_plan_data(conn.store, ch["plan_id"])
            if not any(is_compared(r) for r in data["records"]):
                continue
            try:
                current = await reader.read(data["records"])
            except CompareError as e:
                self._outputs(d, input_cols, [], [])
                self._fail(
                    dr,
                    f"write_if_unchanged: could not read the records' versions ({e}); nothing "
                    "written here",
                    stop=True,
                )
            if not reviewed.stamp(data["records"], current):
                missing = True
            save_plan_data(conn.store, ch["plan_id"], data)
        if missing:
            dr.warnings.append(
                "write_if_unchanged: some records had no version to check; they are written "
                "without the change check"
            )
        self.log(
            f"{dr.label}: write_if_unchanged: read the version of each record it changes "
            f"({reader.requests} request{'s' * (reader.requests != 1)})"
        )

    def _register_recheck(self: Any, d: Any, dr: Any, conn: Any, wm: Any, nid: str) -> None:
        """The change check's second look: a refused record that already holds the planned
        values was written by an earlier attempt (`executor.Recheck`)."""
        if not (self._applying or self.job.write_if_unchanged) or d.action == "create":
            return
        meta = self.metadata.get_entity(d.entity) if self.metadata is not None else None
        if meta is None and conn.cache is not None:
            meta = conn.cache.provider().get_entity(d.entity)
        if meta is None:
            return
        reader = self._current_reader(d, dr, conn, wm, progress=False)
        cols = column_attrs(meta)

        async def recheck(recs: list[Record]) -> set[int]:
            dicts = [r.model_dump(mode="json") for r in recs]
            now = await reader.read(dicts)
            done: set[int] = set()
            for r in dicts:
                cur = now.get(int(r["row"]))
                if r["op"] == "delete" or cur is None:
                    continue
                _, changed = compare_values(cols, record_values(r), cur, {})
                if not changed:
                    done.add(int(r["row"]))
            return done

        self._rechecks[nid] = recheck

    async def _changed_rows(
        self: Any,
        d: Any,
        dr: Any,
        conn: Any,
        wm: Any,
        plans: list[dict[str, Any]],
        results: dict[int, RunResult],
        tallies: dict[str, int],
    ) -> None:
        """Count the rows the change check refused and list them, with the values the
        review saw, the current ones and the new ones, in `changes/<job> - <destination> -
        changed since review.csv`."""
        n = tallies.get(CHANGED, 0)
        dr.changed_since_review = n
        if not n:
            return
        self._failed_rows += n
        if dr.status == "ok":
            dr.status = "completed_with_errors"
        try:
            path = await self._changed_file(d, dr, conn, wm, plans, results)
        except Exception as e:  # noqa: BLE001 - the run's outcome doesn't depend on it
            self.log(f"warning: {dr.label}: could not write the changed-since-review file: {e}")
            self._log_error("writing the changed-since-review file", e, None)
            path = None
        since = "the review" if self._applying else "it was read"
        msg = f"{n} row{'s' * (n != 1)} not written: the record changed since {since}"
        if path is not None:
            dr.changed_file = str(path)
            msg += f"; see {path}"
        dr.warnings.append(msg)
        self.log(f"{dr.label}: {msg}")

    async def _changed_file(
        self: Any,
        d: Any,
        dr: Any,
        conn: Any,
        wm: Any,
        plans: list[dict[str, Any]],
        results: dict[int, RunResult],
    ) -> Path:
        meta = self.metadata.get_entity(d.entity) if self.metadata is not None else None
        if meta is None and conn.cache is not None:
            meta = conn.cache.provider().get_entity(d.entity)
        assert meta is not None
        cols = column_attrs(meta)
        sets = await self._lookup_sets(meta, list(wm.spec.columns.values()), conn)
        reader = self._current_reader(d, dr, conn, wm, progress=False)
        pk = meta.primary_id_attribute.lower()
        match = wm.spec.match
        alt = [k.lower() for k in (match.alternate_key or []) if k.lower() != pk]
        path = reviewed.changed_path(self.run_dir / CHANGES_DIR, self.job.job, dr.label)
        path.parent.mkdir(parents=True, exist_ok=True)
        out = reviewed.ChangedFile(path, d.entity, [pk, *alt])
        try:
            for n, ch in enumerate(plans):
                res = results.get(n)
                if res is None or not res.counts.get(CHANGED):
                    continue
                refused = {
                    int(o["row_index"]): o
                    for o in conn.store.write_ops(res.run_id)
                    if o["result"] == CHANGED
                }
                data = load_plan_data(conn.store, ch["plan_id"])
                recs = [r for r in data["records"] if int(r["row"]) in refused]
                try:
                    now = await reader.read(recs)
                except CompareError as e:
                    self.log(f"warning: {dr.label}: could not read the changed records: {e}")
                    now = {}
                for r in recs:
                    row = int(r["row"])
                    cur = now.get(row)
                    was = r.get(reviewed.REVIEWED_KEY)
                    shown_cols: list[tuple[str, Any, Any, Any]] = []
                    changed: list[str] = []
                    for col, new in record_values(r).items():
                        a = cols.get(col.lower())
                        if a is None:
                            shown_cols.append((col, None, None, new))
                            continue
                        before = was.get(result_column(a)) if was else None
                        after = cur.get(result_column(a)) if cur else None
                        shown_cols.append(
                            (
                                a.logical_name,
                                shown(a, was, sets) if was else None,
                                shown(a, cur, sets) if cur else None,
                                new,
                            )
                        )
                        if (was is None) != (cur is None) or not values_same(a, before, after):
                            changed.append(a.logical_name)
                    keys: dict[str, Any] = {pk: r.get("record_id") or (cur or {}).get(pk)}
                    kv = key_values(r.get("key_path"))
                    for k in alt:
                        keys[k] = kv.get(k)
                    msg = str(refused[row].get("message") or "")
                    reason = msg.split(": ", 1)[1] if ": " in msg else msg
                    out.add(str(r["op"]), keys, shown_cols, changed, reason)
        except BaseException:
            out.discard()
            raise
        out.close()
        return path

    # the dry run's reviewed plan

    def _review_chunk(
        self: Any,
        dest: int,
        n: int,
        ch: dict[str, Any],
        conn: Any,
        data: dict[str, Any],
        current: dict[int, Any] | None,
    ) -> None:
        """Keep a planned chunk in the dry run's reviewed plan, each record with the
        version it had when its current values were read."""
        w = self._review_out
        if w is None:
            return
        row = conn.store.get_plan(ch["plan_id"])
        if row is None:
            return
        records = [dict(r) for r in data["records"]]
        ok = reviewed.stamp(records, current)
        meta = {k: ch[k] for k in ("rows", "offset", "total", "invalid", "unchanged", "skipped")}
        try:
            w.add_chunk(
                dest, n, meta, row["plan_json"], pack_plan_data({**data, "records": records}), ok
            )
        except sqlite3.Error as e:
            self.log(f"warning: could not keep the reviewed plan: {e}")
            self._drop_review()

    def _review_dest(self: Any, i: int, dr: Any, conn: Any) -> None:
        if self._review_out is None:
            return
        try:
            self._review_out.dest_done(i, conn.name, conn.profile.url or None, dr.model_dump_json())
        except sqlite3.Error as e:
            self.log(f"warning: could not keep the reviewed plan: {e}")
            self._drop_review()

    def _finish_review(self: Any, rep: Any) -> None:
        """A dry run that planned and found no errors finishes its reviewed plan (only then
        can it be applied)."""
        w, self._review_out = self._review_out, None
        if w is None:
            return
        if rep.status != "planned" or rep.errors:
            w.close()
            return
        info = {
            "complete": True,
            "run_id": rep.run_id,
            "job": self.job.job,
            "job_hash": reviewed.job_hash(self.job, self._vars0),
            "inputs": reviewed.input_files(self.job, self.base_dir),
            "profile": self.profile_name,
            "url": self.profile.url or "",
            "finished_at": rep.finished_at,
            "writes": sum(sum(d.counts.values()) for d in rep.destinations) + len(rep.post),
            "environment_errors": rep.environment_errors,
            "vars": self.vars,
            "sources": rep.sources,
            "steps": rep.steps,
            "compare": self.job.compare,
            # Destinations a guard with on_fail: stop failed on (a real run stops there).
            "guard_stops": [d.label for d in rep.destinations if d.guard_stop],
            # Destinations with numbers their column can't keep (precision: stop).
            "precision_stops": [d.label for d in rep.destinations if d.precision_stop],
        }
        try:
            w.finish(json.loads(json.dumps(info, default=str)))
        except sqlite3.Error as e:
            self.log(f"warning: could not keep the reviewed plan: {e}")
            w.close()

    def _drop_review(self: Any) -> None:
        w, self._review_out = self._review_out, None
        if w is not None:
            w.close()


def _copy_database(src: Path, dst: Path) -> None:
    """A consistent copy of a staging database (SQLite's backup)."""
    dst.unlink(missing_ok=True)
    a = sqlite3.connect(str(src))
    try:
        b = sqlite3.connect(str(dst))
        try:
            a.backup(b)
        finally:
            b.close()
    finally:
        a.close()


def _report_of(store: Any, run_id: int) -> dict[str, Any] | None:
    """The report.json of a run in the store."""
    run = store.get_run(run_id)
    if run is None:
        return None
    try:
        detail = json.loads(run.get("detail") or "{}")
        path = Path(detail.get("log_dir") or "") / "report.json"
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None
