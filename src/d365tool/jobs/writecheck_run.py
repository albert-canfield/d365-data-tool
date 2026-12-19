"""The job runner's checks around a Dataverse destination's writes.

Before writing (dry and real runs, after the guards, before anything is sent): every
number a chunk plan would send is checked against the decimal places its column keeps in
the environment (`write.precision`); `options.precision` says whether the destination stops
(the default), writes the values as they are, or rounds them first.

After a real run writes (`options.verify_writes`, on by default): the written columns of
every record written are read back, in batches and only with reads, and compared with what
was sent (`write.readback`); the records stored differently are counted ("verified N,
differ M"), listed in `verify/<destination>.csv` in the run folder and in the review
workbook. A read-back that fails is a warning.

`WriteChecks` is a mixin of `JobRunner`: it uses the runner's state and helpers.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from d365tool.metadata.models import EntityMeta, UnknownEntityError
from d365tool.oscompat import safe_name
from d365tool.write.changes import cell, record_values
from d365tool.write.compare import READ_CONCURRENCY, CompareError, CurrentValues, column_attrs
from d365tool.write.engine import load_plan_data, save_plan_data
from d365tool.write.precision import (
    DECIMAL_TYPES,
    PRECISION_KEY,
    Finding,
    OrgPrecision,
    apply,
    field_decimals,
    needs_org,
    read_org_precision,
    round_message,
    scan,
    stop_message,
    stored_values,
    tally,
    warn_message,
)
from d365tool.write.readback import HEAD, compared, differences

VERIFY_DIR = "verify"
# Records read back per request (the URL budget may make it fewer).
READ_BACK_CHUNK = 250
VERIFIED_RESULTS = frozenset({"created", "updated", "upserted"})
SHOW_DIFFERENCES = 20


def stored_differently(n: int) -> str:
    return f"{n:,} record{'' if n == 1 else 's'} stored differently than sent"


class WriteChecks:
    """Mixin of `JobRunner` (see the module docstring)."""

    def _init_write_checks(self: Any) -> None:
        # Profile -> the organization's pricing / currency decimal precision.
        self._org_precision: dict[str, OrgPrecision] = {}

    async def _number_meta(self: Any, d: Any, conn: Any) -> EntityMeta | None:
        """The destination table's metadata with its number columns' precision."""
        try:
            if self.metadata is not None:
                return self.metadata.get_entity(d.entity)
            if conn.cache is None:
                return None
            return await conn.cache.with_numbers(d.entity)
        except UnknownEntityError:
            return None

    async def _fresh_numbers(self: Any, d: Any, dr: Any, conn: Any) -> EntityMeta | None:
        """`_number_meta`, read before planning too, so the range checks of the planning
        use it; None (and a warning) when it can't be read."""
        try:
            return await self._number_meta(d, conn)
        except Exception as e:  # noqa: BLE001 - not known: nothing is checked
            msg = f"can't read the number columns' precision ({e}); their values aren't checked"
            if msg not in dr.warnings:
                # Logged with the destination's other warnings.
                dr.warnings.append(msg)
            return None

    async def _org_of(self: Any, conn: Any) -> OrgPrecision:
        key = conn.name.lower()
        if key not in self._org_precision:
            self._org_precision[key] = await read_org_precision(conn.client)
        return self._org_precision[key]

    async def _precision_check(
        self: Any,
        d: Any,
        dr: Any,
        conn: Any,
        wm: Any,
        plans: list[dict[str, Any]],
        input_cols: list[str],
        dry: bool,
    ) -> None:
        """Check the planned numbers against their columns' decimal places; a real run in
        `precision: stop` mode fails here, before anything is written."""
        if not plans:
            return
        meta = await self._fresh_numbers(d, dr, conn)
        if meta is None:
            return
        mode = d.options.precision
        decimals: dict[str, int] = {}
        seen: set[str] = set()
        unknown: list[str] = []
        findings: dict[str, Finding] = {}
        for ch in plans:
            data = load_plan_data(conn.store, ch["plan_id"])
            for k in {k.lower() for r in data["records"] for k in r.get("body") or {}} - seen:
                seen.add(k)
                a = meta.attribute(k)
                if a is None or a.attribute_type not in DECIMAL_TYPES:
                    continue
                n = field_decimals(a, await self._org_of(conn) if needs_org(a) else None)
                if n is None:
                    unknown.append(a.logical_name)
                else:
                    decimals[a.logical_name.lower()] = n
            found = scan(data["records"], decimals)
            if found:
                apply(data, found, mode)
                save_plan_data(conn.store, ch["plan_id"], data)
            planned = {int(r["row"]) for r in data["records"]}
            kept = [
                e[:4]
                for e in data.get(PRECISION_KEY) or []
                if int(e[0]) in planned and str(e[1]).lower() in decimals
            ]
            tally(findings, kept, decimals)
        if unknown:
            self.log(
                f"{dr.label}: decimal places not known for {', '.join(sorted(unknown))}; "
                "their values aren't checked"
            )
        if not findings:
            return
        dr.precision = [f.as_dict() for f in findings.values()]
        dr.precision_mode = mode
        if mode != "stop":
            for f in findings.values():
                msg = warn_message(f) if mode == "warn" else round_message(f)
                if msg not in dr.warnings:
                    dr.warnings.append(msg)
            return
        dr.precision_stop = True
        msg = stop_message(list(findings.values()))
        if dry:
            # Logged with the destination's other warnings.
            dr.warnings.append("a real run would stop: " + msg)
            return
        await self._dv_outputs_changes(d, dr, conn, wm, plans, input_cols, {})
        self._fail(dr, msg, stop=True)

    def _back_reader(
        self: Any, meta: EntityMeta, attrs: list[Any], wm: Any, conn: Any
    ) -> CurrentValues:
        client = conn.client

        async def fetch(entity_set: str, xml: str) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            async for page in client.fetchxml(entity_set, xml):
                out.extend(page)
            return out

        match = wm.spec.match
        concurrency = conn.profile.pacing.max_parallel if conn.profile.pacing else None
        return CurrentValues(
            meta,
            attrs,
            fetch,
            key_attrs=list(match.alternate_key or []) if not match.fields else [],
            chunk=READ_BACK_CHUNK,
            concurrency=min(READ_CONCURRENCY, concurrency or READ_CONCURRENCY),
        )

    async def _read_back(
        self: Any,
        d: Any,
        dr: Any,
        conn: Any,
        wm: Any,
        plans: list[dict[str, Any]],
        results: dict[int, Any],
    ) -> None:
        """Read back the records written and compare them with what was sent; never
        writes, and a read that fails is a warning."""
        meta = await self._entity(d.entity, conn)
        if meta is None:
            return
        columns = column_attrs(meta)
        verified = differ = missing = 0
        examples: list[dict[str, Any]] = []
        path = self.run_dir / VERIFY_DIR / f"{safe_name(dr.label, default='destination')}.csv"
        fh = None
        writer: Any = None
        error: str | None = None
        requests = 0
        try:
            for n in sorted(results):
                ops = [
                    o
                    for o in conn.store.write_ops(results[n].run_id)
                    if o["result"] in VERIFIED_RESULTS
                ]
                if not ops:
                    continue
                ch = plans[n]
                data = load_plan_data(conn.store, ch["plan_id"])
                by_row = {int(r["row"]): r for r in data["records"]}
                allowed = stored_values(data)
                recs: list[dict[str, Any]] = []
                sent: dict[int, dict[str, Any]] = {}
                for o in ops:
                    row = int(o["row_index"])
                    rec = by_row.get(row)
                    if rec is None or rec.get("request"):
                        continue
                    values = {
                        c: v
                        for c, v in record_values(rec).items()
                        if compared(columns.get(c.lower()))
                    }
                    if not values:
                        continue
                    sent[row] = values
                    recs.append(
                        {
                            "op": "update",
                            "row": row,
                            "record_id": o["record_id"] or rec.get("record_id"),
                            "key_path": rec.get("key_path"),
                        }
                    )
                if not recs:
                    continue
                names = {columns[c.lower()].logical_name for v in sent.values() for c in v}
                attrs = [a for x in sorted(names) if (a := meta.attribute(x)) is not None]
                reader = self._back_reader(meta, attrs, wm, conn)
                got = await reader.read(recs)
                requests += reader.requests
                sets = await self._lookup_sets(meta, sorted(names), conn)
                for rec in recs:
                    row = int(rec["row"])
                    cur = got.get(row)
                    if cur is None:
                        missing += 1
                        continue
                    expected = {c: s for c, (_, s, m) in allowed.get(row, {}).items()}
                    diffs = differences(columns, sent[row], cur, expected=expected, sets=sets)
                    if not diffs:
                        verified += 1
                        continue
                    differ += 1
                    rid = cur.get(meta.primary_id_attribute.lower()) or rec["record_id"]
                    if writer is None:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        fh = path.open("w", encoding="utf-8", newline="")
                        writer = csv.writer(fh)
                        writer.writerow(HEAD)
                    for col, was_sent, stored in diffs:
                        line = [int(ch["offset"]) + row, rid, col, was_sent, stored]
                        writer.writerow([cell(v) for v in line])
                        if len(examples) < SHOW_DIFFERENCES:
                            examples.append(dict(zip(HEAD, line, strict=True)))
        except (CompareError, OSError) as e:
            error = str(e)
        except Exception as e:  # noqa: BLE001 - reading back never fails the run
            error = f"{type(e).__name__}: {e}"
            self._log_error("reading back the written records", e, None)
        finally:
            if fh is not None:
                fh.close()
        dr.read_back = {
            "verified": verified,
            "differ": differ,
            "not_found": missing,
            "error": error,
            "file": str(path) if writer is not None else None,
            "examples": examples,
        }
        self._read_back_report(dr, requests)

    def _read_back_report(self: Any, dr: Any, requests: int) -> None:
        rb = dr.read_back
        line = f"read back: verified {rb['verified']:,}, differ {rb['differ']:,}"
        if rb["not_found"]:
            line += f", not found {rb['not_found']:,}"
        self.log(f"{dr.label}: {line} ({requests} read request{'s' * (requests != 1)})")
        nid = self._node_id(f"dest[{dr.index}]")
        assert self.report is not None
        if rb["error"]:
            msg = f"could not read back the written records ({rb['error']}); not verified"
            dr.warnings.append(msg)
            self.log(f"warning: {dr.label}: {msg}")
            self._ev("warning", nid, message=msg)
        if rb["differ"]:
            ex = rb["examples"][0]
            msg = (
                f"{stored_differently(rb['differ'])} (for example {ex['column']}: sent "
                f"{cell(ex['sent'])}, stored {cell(ex['stored'])}); see {rb['file']}"
            )
            dr.warnings.append(msg)
            self.report.warnings.append(f"{dr.label}: {stored_differently(rb['differ'])}")
            self.log(f"warning: {dr.label}: {msg}")
            self._ev("warning", nid, message=msg, data=rb)
        if rb["not_found"]:
            msg = f"{rb['not_found']:,} written records not found when read back"
            dr.warnings.append(msg)
            self.log(f"warning: {dr.label}: {msg}")
            self._ev("warning", nid, message=msg)


def verify_file_rows(path: str | Path | None, limit: int) -> list[list[str]]:
    """The rows of a destination's read-back differences file (`HEAD` columns)."""
    if not path or not Path(path).is_file():
        return []
    out: list[list[str]] = []
    with Path(path).open(encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        next(reader, None)
        for r in reader:
            if len(out) >= limit:
                break
            out.append(r)
    return out
