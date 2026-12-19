"""The job runner's side of revert: keep what a real run changes, so it can be undone.

Every real run keeps `revert-data.sqlite` in its run folder (`revert.data`):

- Dataverse destinations: right before each chunk is written, the current values of the
  records it updates, upserts and deletes are read (the columns the destination writes;
  every readable column for deletes). A record of an applied reviewed plan, or one checked
  with `write_if_unchanged`, already carries the values read for the review: those are
  kept instead of reading again. After each chunk the outcome of every row is added (for
  creates the id the record got);
- Finance & Operations / Business Central destinations: the records each chunk updates or
  deletes are read by key first; the outcomes follow the writes;
- local file destinations: the file a destination replaces is copied to `files-before/`
  first, and its hash after the run is kept (a file the run made is noted as new);
- what goes outside (emails, HTTP calls, uploads, database tables, file actions) is noted
  with where, what and when: it can't be recalled.

Capturing never stops a run: a destination whose values before writing couldn't be read is
marked incomplete (with a warning), and a revert lists its records as not revertible.

`RevertCapture` is a mixin of `JobRunner`: it uses the runner's state and helpers.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from d365tool.jobs.reviewed import REVIEWED_KEY
from d365tool.revert.data import RevertData
from d365tool.write.compare import (
    READ_CONCURRENCY,
    CurrentValues,
    is_compared,
    version_of,
)
from d365tool.write.engine import load_plan_data

# Attribute types a recreate can't send (or that the service fills itself).
NOT_SENT_TYPES = frozenset(
    {"Virtual", "EntityName", "PartyList", "CalendarRules", "ManagedProperty", "Uniqueidentifier"}
)


def readable_attrs(meta: Any) -> list[Any]:
    """Every attribute a full read of a record (to recreate it) asks for."""
    out = []
    for a in meta.attributes.values():
        if not a.is_valid_for_read or a.is_file or a.is_image:
            continue
        if a.attribute_type in NOT_SENT_TYPES and not a.is_primary_id:
            continue
        out.append(a)
    return out


class RevertCapture:
    """Mixin of `JobRunner` (see the module docstring)."""

    def _init_revert(self: Any) -> None:
        self._revert: RevertData | None = None
        self._revert_failed = False
        # Destination index -> its write mapping (for the reads before writing).
        self._revert_wm: dict[int, Any] = {}

    def _revert_store(self: Any) -> RevertData | None:
        """The run's revert data, opened on first use; None for dry runs."""
        if self.opts.dry_run or self._revert_failed or self.report is None:
            return None
        if self._revert is None:
            try:
                self._revert = RevertData(self.run_dir)
                self._revert.set_info(
                    format=1,
                    run_id=self.report.run_id,
                    kind="job",
                    job=self.job.job,
                    profile=self.profile_name,
                    url=self.profile.url or "",
                    local_only=self.local_only,
                    started_at=self.report.started_at,
                )
            except Exception as e:  # noqa: BLE001 - the run goes on; it can't be reverted
                self._revert_failed = True
                self._revert = None
                msg = f"revert: could not keep revert data ({type(e).__name__}: {e})"
                self.report.warnings.append(msg)
                self.log(f"warning: {msg}")
                return None
        return self._revert

    def _close_revert(self: Any) -> None:
        if self._revert is not None:
            self._revert.close()
            self._revert = None

    async def _capture_safely(self: Any, dr: Any, aw: Any) -> None:
        """Await a capture step; a failure is a warning (the run goes on)."""
        try:
            await aw
        except Exception as e:  # noqa: BLE001 - capturing never stops a run
            self._revert_warn(dr, f"could not keep revert data ({type(e).__name__}: {e})")
            self._log_error("keeping revert data", e, None)

    def _revert_warn(self: Any, dr: Any, msg: str) -> None:
        text = f"revert: {msg}"
        if text not in dr.warnings:
            dr.warnings.append(text)
        self.log(f"warning: {dr.label}: {text}")

    # Dataverse

    def _revert_meta(self: Any, d: Any, conn: Any) -> Any:
        meta = self.metadata.get_entity(d.entity) if self.metadata is not None else None
        if meta is None and conn.cache is not None:
            meta = conn.cache.provider().get_entity(d.entity)
        return meta

    async def _revert_before_chunk(
        self: Any, d: Any, dr: Any, conn: Any, n: int, plan_id: str
    ) -> None:
        """Keep the records of chunk `n` with their values right before it is written."""
        rd = self._revert_store()
        wm = self._revert_wm.get(dr.index)
        if rd is None or wm is None:
            return
        i = dr.index
        try:
            meta = self._revert_meta(d, conn)
        except Exception:  # noqa: BLE001 - noted below
            meta = None
        reader = self._current_reader(d, dr, conn, wm, progress=False) if meta else None
        if rd.target(i) is None:
            read = sorted(a.logical_name for a in reader.attrs) if reader is not None else []
            rd.add_target(
                i,
                label=dr.label,
                kind="dataverse",
                profile=conn.name,
                url=conn.profile.url or "",
                entity=d.entity,
                entity_set=meta.entity_set_name if meta else None,
                primary_id=meta.primary_id_attribute if meta else None,
                options={
                    "write": wm.spec.options.model_dump(mode="json"),
                    "plugins": bool(d.options.disable_plugins),
                    "workflows": bool(d.options.disable_workflows),
                    "auditing": bool(d.options.disable_auditing),
                    "job": self.job.job,
                    # The columns read before writing (a column not among them can't go back).
                    "read": read,
                },
                meta=meta.model_dump(mode="json") if meta else None,
            )
        if rd.has_chunk(i, n):
            return  # kept by an earlier attempt of this run
        data = load_plan_data(conn.store, plan_id)
        recs = data["records"]
        compared = [
            r
            for r in recs
            if is_compared(r)
            and str(r.get("op")) != "delete"
            and r.get(REVIEWED_KEY) is None
            and not r.get("if_none_match")
        ]
        deletes = [r for r in recs if str(r.get("op")) == "delete"]
        current: dict[int, Any] = {}
        full: dict[int, Any] = {}
        failed = meta is None
        if meta is not None and (compared or deletes):
            try:
                if compared and reader is not None:
                    current = await reader.read(compared)
                if deletes:
                    full = await self._full_reader(d, conn, wm, meta).read(deletes)
            except Exception as e:  # noqa: BLE001 - the run goes on; noted
                failed = True
                rd.mark_incomplete(i, f"the values before writing couldn't be read ({e})")
                self._revert_warn(
                    dr,
                    f"could not read the records' values before writing ({e}); this "
                    "destination can't be reverted",
                )
        elif meta is None:
            rd.mark_incomplete(i, "the table's metadata wasn't available")
            self._revert_warn(dr, "the table's metadata wasn't available; it can't be reverted")
        rows = []
        for r in recs:
            row = int(r["row"])
            op = str(r.get("op"))
            written = {k: v for k, v in r.items() if k != REVIEWED_KEY}
            before: Any = None
            found: bool | None = None
            if failed:
                pass
            elif op == "delete":
                before = full.get(row)
                found = before is not None if row in full else None
            elif r.get(REVIEWED_KEY) is not None:
                before, found = r[REVIEWED_KEY], True
            elif r.get("if_none_match"):
                found = False
            elif row in current:
                before = current[row]
                found = before is not None
            tag = version_of(before) or (r.get("etag") if r.get(REVIEWED_KEY) else None)
            if isinstance(before, dict):
                before = {k: v for k, v in before.items() if k != "@odata.etag"}
            rows.append(
                {
                    "row": row,
                    "op": op,
                    "record_id": r.get("record_id"),
                    "key_path": r.get("key_path"),
                    "written": written,
                    "before": before,
                    "found": found,
                    "etag_before": tag,
                }
            )
        rd.add_records(i, n, rows)

    def _full_reader(self: Any, d: Any, conn: Any, wm: Any, meta: Any) -> CurrentValues:
        """Reads every readable column of the records a destination deletes."""
        client = conn.client

        async def fetch(entity_set: str, xml: str) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            async for page in client.fetchxml(entity_set, xml):
                out.extend(page)
            return out

        match = wm.spec.match
        return CurrentValues(
            meta,
            readable_attrs(meta),
            fetch,
            key_attrs=list(match.alternate_key or []) if not match.fields else [],
            concurrency=READ_CONCURRENCY,
            versions=True,
        )

    async def _revert_after_chunk(self: Any, dr: Any, conn: Any, n: int, write_run_id: int) -> None:
        """Each row's outcome (and a created record's id) once chunk `n` is written."""
        rd = self._revert_store()
        if rd is None or rd.target(dr.index) is None:
            return
        ops = conn.store.write_ops(write_run_id)
        rd.set_results(
            dr.index,
            n,
            [(int(o["row_index"]), o["result"], o["record_id"], o["message"], None) for o in ops],
        )

    # Finance & Operations / Business Central

    def _revert_odata_target(
        self: Any, d: Any, dr: Any, oc: Any, entity: Any, *, supported: bool
    ) -> RevertData | None:
        rd = self._revert_store()
        if rd is None:
            return None
        if rd.target(dr.index) is None:
            rd.add_target(
                dr.index,
                label=dr.label,
                kind=d.type,
                profile=oc.name,
                url=oc.profile.url or "",
                entity=entity.name,
                entity_set=entity.name,
                primary_id=json.dumps(list(entity.keys)),
                options={"keys": list(d.keys or []), "job": self.job.job},
                meta=entity.model_dump(mode="json"),
            )
            if not supported:
                rd.mark_incomplete(
                    dr.index, "documents with lines (Business Central) can't be reverted"
                )
                self._revert_warn(dr, "documents with lines can't be reverted automatically")
        return rd

    async def _revert_odata_before(
        self: Any, client: Any, entity: Any, d: Any, rows: list[dict[str, Any]], company: Any
    ) -> list[dict[str, Any] | None]:
        """The full current record of each row (by its key), None when none exists or the
        row has no key (creates)."""
        import asyncio

        from d365tool.connectors.odataquery import format_value
        from d365tool.connectors.odatawrite import resolve_fields

        if d.action == "create":
            return [None] * len(rows)
        keys = list(resolve_fields(entity, d.keys).values()) if d.keys else list(entity.keys)
        fo = any(k.lower() == "dataareaid" for k in keys)
        low = {k.lower(): k for k in (rows[0] if rows else {})}

        def key_values(row: dict[str, Any]) -> list[Any] | None:
            out = []
            for k in keys:
                src = low.get(k.lower())
                v = row.get(src) if src is not None else None
                if v in (None, "") and k.lower() == "dataareaid":
                    v = company
                if v in (None, ""):
                    return None
                out.append(v)
            return out

        def norm(values: list[Any]) -> tuple[str, ...]:
            return tuple(str(v).lower() for v in values)

        wanted = [(n, kv) for n, r in enumerate(rows) if (kv := key_values(r)) is not None]
        found: dict[tuple[str, ...], dict[str, Any]] = {}
        path = await client.entity_path(entity.name)
        sem = asyncio.Semaphore(4)

        async def one(part: list[tuple[int, list[Any]]]) -> None:
            ors = []
            for _, kv in part:
                conds = [
                    f"{k} eq {format_value(entity.prop(k), v, client.kind)}"
                    for k, v in zip(keys, kv, strict=True)
                ]
                ors.append("(" + " and ".join(conds) + ")")
            params = {"$filter": " or ".join(ors)}
            if fo:
                params["cross-company"] = "true"
            async with sem:
                data = await client.get(path, params)
            for rec in data.get("value", []):
                found[norm([rec.get(k) for k in keys])] = rec

        step = 20
        parts = [wanted[s : s + step] for s in range(0, len(wanted), step)]
        await asyncio.gather(*(one(p) for p in parts))
        out: list[dict[str, Any] | None] = [None] * len(rows)
        for n, kv in wanted:
            out[n] = found.get(norm(kv))
        return out

    def _revert_odata_after(
        self: Any,
        rd: RevertData,
        dr: Any,
        entity: Any,
        chunk: int,
        base: int,
        before: list[dict[str, Any] | None] | None,
        results: list[Any],
        keep: list[int],
    ) -> None:
        """Keep the written rows of one chunk with what they were before."""
        from d365tool.connectors.odatawrite import key_text

        op_of = {"created": "create", "updated": "update", "deleted": "delete"}
        rows = []
        done = []
        for j, k in enumerate(keep):
            res = results[k] if k < len(results) else None
            if res is None or res.result not in op_of:
                continue
            values = {kk: v for kk, v in (res.values or {}).items() if kk != "__create__"}
            cur = before[j] if before is not None and j < len(before) else None
            keys = {kk: values[kk] for kk in entity.keys if kk in values}
            if cur is not None:
                keys = {kk: cur.get(kk) for kk in entity.keys if kk in cur} or keys
            if not keys and res.key:
                keys = _parse_key(res.key, entity.keys)
            if cur is not None:
                cur = {kk: v for kk, v in cur.items() if not kk.startswith("@odata.")} | (
                    {"@odata.etag": cur["@odata.etag"]} if cur.get("@odata.etag") else {}
                )
            rows.append(
                {
                    "row": base + k + 1,
                    "op": op_of[res.result],
                    "record_id": json.dumps(keys, default=str) if keys else None,
                    "key_path": key_text(keys) if keys else res.key,
                    "written": {"values": values},
                    "before": cur,
                    "found": cur is not None if before is not None else None,
                    "etag_before": (cur or {}).get("@odata.etag"),
                }
            )
            done.append((base + k + 1, res.result, None, res.error, None))
        if rows:
            rd.add_records(dr.index, chunk, rows)
            rd.set_results(dr.index, chunk, done)

    # files and what went outside

    def _revert_file_before(self: Any, d: Any, dr: Any) -> Path | None:
        """Keep the local file a file destination is about to replace; its path (None for
        a remote target, which is noted as sent instead)."""
        from d365tool.connectors.storage import is_remote

        if d.connection or is_remote(d.path):
            return None
        rd = self._revert_store()
        if rd is None:
            return None
        path = self.path(d.path)
        try:
            rd.file_before(dr.index, dr.label, path)
        except OSError as e:
            self._revert_warn(dr, f"could not keep the earlier version of {path} ({e})")
            return None
        return path

    def _revert_file_after(self: Any, dr: Any, path: Path | None, ok: bool) -> None:
        rd = self._revert
        if rd is None or path is None:
            return
        if ok:
            rd.file_after(dr.index, path)
        else:
            rd.drop_file(dr.index, path)

    def _revert_sent(
        self: Any, dr: Any, kind: str, target: str, what: str, count: int | None = None
    ) -> None:
        rd = self._revert_store()
        if rd is None:
            return
        rd.add_sent(dr.index if dr is not None else None, dr.label if dr else "", kind, target,
                    what, count)  # fmt: skip

    def _revert_outside(self: Any, d: Any, dr: Any) -> None:
        """A destination that sent rows outside: note it (it can't be recalled)."""
        from d365tool.connectors.storage import is_remote
        from d365tool.jobs.models import (
            DbDestination,
            EmailDestination,
            FileDestination,
            HttpDestination,
            SqlServerDestination,
        )

        if self.plan_only(d) or not dr.written:
            return
        n = dr.written
        if isinstance(d, EmailDestination):
            self._revert_sent(dr, "email", dr.target or "", f"{n} email{'s' * (n != 1)}", n)
        elif isinstance(d, HttpDestination):
            self._revert_sent(dr, "http", d.url, f"{d.method} of {n} row{'s' * (n != 1)}", n)
        elif isinstance(d, SqlServerDestination | DbDestination):
            self._revert_sent(dr, "database", d.table, f"{dr.action or 'write'} of {n} row(s)", n)
        elif isinstance(d, FileDestination) and (d.connection or is_remote(d.path)):
            self._revert_sent(dr, "upload", dr.target or d.path, f"file of {n} row(s)", n)

    def _revert_report(self: Any, rep: Any) -> None:
        """The report's `revert` field: whether the run can be reverted, and why not."""
        from d365tool.revert.status import status_of_folder

        try:
            rep.revert = status_of_folder(self.run_dir, dry_run=rep.dry_run, status=rep.status)
        except Exception as e:  # noqa: BLE001 - the report says it isn't available
            rep.revert = {"available": False, "reason": f"revert data unreadable: {e}",
                          "reverted_by": None}  # fmt: skip


def _parse_key(text: str, names: list[str]) -> dict[str, Any]:
    """Entity key values from `key_text` (`v` or `a=x;b=y`)."""
    if len(names) == 1 and "=" not in text:
        return {names[0]: text}
    out: dict[str, Any] = {}
    for part in text.split(";"):
        k, _, v = part.partition("=")
        if k:
            out[k] = v
    return out
