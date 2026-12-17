"""The job runner's side of destination guards (`jobs.guards`).

Dataverse destinations are checked after all their chunks are planned and before anything
is written: the current values come from the same reads a dry run makes for its review (a
real run reads them while planning, an applied dry run takes the values its dry run read).
Each chunk plan is then changed in place: rows held back move out of the records (kept
under `held` for the review, skipped with a GUARD_* code), clamped values are set in the
records, and every row a guard noted keeps its note (`guard_notes`), which the change file
and the review workbook show. A reviewed dry run's plans already carry all that; applying
it checks the guards again and refuses a destination whose rows would now fare otherwise.

Finance & Operations, Business Central, file and database destinations read their rows a
chunk at a time as they write, so their guards first go over every row once (`RowGuards`)
and the write then leaves out the held rows and writes the clamped values.

`GuardRun` is a mixin of `JobRunner`: it uses the runner's state and helpers.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from d365tool.jobs.guards import (
    GUARD_REVIEW,
    GUARD_SKIP,
    HELD,
    Effect,
    Evaluator,
    GuardError,
    GuardRow,
    destination_fields,
    guard_problems,
    summary_counts,
)
from d365tool.write.changes import record_values
from d365tool.write.compare import (
    CompareError,
    column_attrs,
    compare_values,
    is_compared,
    result_column,
)
from d365tool.write.engine import load_plan_data, retract_rows, save_plan_data
from d365tool.write.prepare import RowIssue

HELD_KEY = "held"
NOTES_KEY = "guard_notes"
ODATA_READ_ROWS = 20


def guard_notes(data: dict[str, Any]) -> dict[int, str]:
    """Input row -> what the guards said about it, from a chunk's plan data."""
    return {int(r): str(t) for r, t in data.get(NOTES_KEY) or []}


def held_rows(data: dict[str, Any]) -> set[int]:
    return {int(i["row"]) for i in data.get("skipped") or [] if _held_code(i.get("code"))}


def _held_code(code: Any) -> bool:
    return code in (GUARD_REVIEW, GUARD_SKIP)


@dataclass
class RowGuards:
    """The guards' verdict on a destination that writes as it reads (F&O, Business Central,
    files, databases): input row (0-based, in the order the rows are read) -> effect."""

    effects: dict[int, Effect] = field(default_factory=dict)
    stops: list[str] = field(default_factory=list)
    # Field -> the input column it is written from.
    columns: dict[str, str] = field(default_factory=dict)

    def note(self, index: int) -> str:
        e = self.effects.get(index)
        return e.text() if e is not None else ""

    def hold(self, index: int) -> str | None:
        e = self.effects.get(index)
        return e.hold if e is not None else None

    def clamp(self, index: int, row: dict[str, Any]) -> None:
        """Set a row's clamped values (in its input columns)."""
        e = self.effects.get(index)
        if e is None or not e.clamp or e.hold:
            return
        for f, v in e.clamp.items():
            col = self.columns.get(f.lower())
            if col is not None:
                row[col] = v

    @property
    def held(self) -> int:
        return sum(1 for e in self.effects.values() if e.hold)


class GuardRun:
    """Mixin of `JobRunner` (see the module docstring)."""

    def _init_guards(self: Any) -> None:
        # (destination, chunk) -> current values the guards read in a dry run, reused by
        # its change file and review instead of reading them again.
        self._guard_current: dict[tuple[int, int], Any] = {}
        # Destination -> the guards' verdict on a file or database destination's rows.
        self._row_guards: dict[int, RowGuards | None] = {}

    def _guard_config(self: Any, d: Any, dr: Any, cols: list[str]) -> str | None:
        """Check a destination's guards before using them: warnings are reported; returns
        the errors (the destination fails, nothing is written)."""
        if not getattr(d, "guards", None):
            return None
        problems = guard_problems(d, cols, self.vars)
        for level, msg in problems:
            if level == "warning" and f"guards: {msg}" not in dr.warnings:
                dr.warnings.append(f"guards: {msg}")
                self.log(f"warning: {dr.label}: guards: {msg}")
        errors = [m for level, m in problems if level == "error"]
        return "guards: " + "; ".join(errors) if errors else None

    def _guard_done(
        self: Any, d: Any, dr: Any, ev: Evaluator, held: int, keep: bool = False
    ) -> str | None:
        """Report what the guards found; returns why a real run stops, if it does. `keep`:
        an applied dry run keeps the dry run's guard results (its rows were held then)."""
        if not keep or not dr.guards:
            dr.guards = ev.summary()
            dr.guard_clamped = ev.clamped_rows
        dr.held_by_guard = held
        for w in ev.warnings:
            msg = f"guards: {w}"
            if msg not in dr.warnings:
                dr.warnings.append(msg)
        counts = summary_counts(dr.guards)
        self.log(
            f"{dr.label}: guards: {counts['failed']} failed, {counts['clamped']} clamped, "
            f"{held} held, {counts['warned']} warned"
        )
        if not ev.stops:
            return None
        why = "guards stop the run: " + "; ".join(ev.stops[:5])
        if len(ev.stops) > 5:
            why += f" (and {len(ev.stops) - 5} more)"
        if self.plan_only(d):
            msg = "a real run would stop: " + why
            dr.warnings.append(msg)
            self.log(f"warning: {dr.label}: {msg}")
            dr.guard_stop = True
            return None
        dr.guard_stop = True
        return why

    # Dataverse

    async def _guard_stop(
        self: Any,
        d: Any,
        dr: Any,
        conn: Any,
        wm: Any,
        plans: list[dict[str, Any]],
        input_cols: list[str],
        dry: bool,
    ) -> None:
        """Check the guards on the planned chunks; a real run they stop fails here, before
        anything is written (its outputs and change file show the rows)."""
        if not d.guards:
            return
        why = await self._guard_dv(dr.index, d, dr, conn, wm, plans)
        if why is None:
            return
        if dry:
            self._fail(dr, why, stop=False)
            return
        await self._dv_outputs_changes(d, dr, conn, wm, plans, input_cols, {})
        self._fail(dr, why, stop=True)

    async def _guard_dv(
        self: Any,
        i: int,
        d: Any,
        dr: Any,
        conn: Any,
        wm: Any,
        plans: list[dict[str, Any]],
    ) -> str | None:
        """Check a Dataverse destination's guards on its chunk plans and apply them to the
        plans; returns why a real run stops (None: it goes on)."""
        if not d.guards:
            return None
        verify = bool(self._applying)
        fields, _, _ = destination_fields(d)
        ev = Evaluator(d.guards, fields or [], vars=self.vars, verify=verify)
        meta = self.metadata.get_entity(d.entity) if self.metadata is not None else None
        if meta is None and conn.cache is not None:
            try:
                meta = conn.cache.provider().get_entity(d.entity)
            except Exception:  # noqa: BLE001 - without metadata, change rules aren't checked
                meta = None
        attrs = column_attrs(meta) if meta is not None else {}
        need_was = ev.needs_was and d.action != "create"
        reader = None
        why_not = "no current value read"
        if need_was and not verify:
            if meta is None:
                why_not = "the table's metadata isn't available"
            else:
                try:
                    reader = self._current_reader(d, dr, conn, wm, progress=False)
                except Exception as e:  # noqa: BLE001 - reported; change rules are not checked
                    why_not = f"current values can't be read: {e}"
        dry = self.plan_only(d)
        held = 0
        try:
            for n, ch in enumerate(plans):
                data = load_plan_data(conn.store, ch["plan_id"])
                recs = data["records"]
                current = None
                if verify:
                    current = {int(r["row"]): r.get("reviewed") for r in recs if is_compared(r)}
                elif reader is not None and any(is_compared(r) for r in recs):
                    try:
                        current = await reader.read(recs)
                    except CompareError as e:
                        reader = None
                        why_not = f"current values can't be read: {e}"
                        msg = f"guards: {why_not}; change rules not checked"
                        dr.warnings.append(msg)
                        self.log(f"warning: {dr.label}: {msg}")
                    if current is not None and dry and self.job.compare:
                        self._guard_current[(i, n)] = current
                rows = []
                for rec in recs:
                    row = int(rec["row"])
                    new = {k.lower(): v for k, v in record_values(rec).items()}
                    was = None
                    no_was = None
                    changed = None
                    if rec.get("op") == "create":
                        no_was = "new record"
                    elif current is not None and row in current:
                        cur = current[row]
                        if cur is None:
                            no_was = "new record" if rec.get("op") == "upsert" else "not found"
                        else:
                            was = {
                                f: cur.get(result_column(a))
                                for f in ev.fields
                                if (a := attrs.get(f)) is not None
                            }
                            _, diff = compare_values(attrs, record_values(rec), cur, {})
                            changed = bool(diff)
                    else:
                        no_was = why_not
                    rows.append(
                        GuardRow(
                            (n, row),
                            new,
                            was,
                            data["rows"][row - 1] if row - 1 < len(data["rows"]) else {},
                            changed=changed,
                            no_was=no_was,
                            ref=f"row {int(ch['offset']) + row}",
                        )
                    )
                effects = ev.rows(rows)
                ev.add_unchanged(int(ch.get("unchanged") or 0))
                if verify:
                    # Rows the reviewed dry run held back are skipped with a guard code.
                    gone = len(held_rows(data))
                    ch["held"] = gone
                    ch["skipped"] = max(0, int(ch.get("skipped") or 0) - gone)
                    held += gone
                held += self._guard_apply(conn, dr, ch, data, effects, verify)
            late = ev.finish()
            by_chunk: dict[int, dict[Any, Effect]] = {}
            for key, e in late.items():
                by_chunk.setdefault(key[0], {})[key] = e
            for n, effects in by_chunk.items():
                ch = plans[n]
                data = load_plan_data(conn.store, ch["plan_id"])
                held += self._guard_apply(conn, dr, ch, data, effects, verify)
        except GuardError as e:
            ev.close()
            return f"guards: {e}"
        ev.close()
        return self._guard_done(d, dr, ev, held, keep=verify)

    def _guard_apply(
        self: Any,
        conn: Any,
        dr: Any,
        ch: dict[str, Any],
        data: dict[str, Any],
        effects: dict[Any, Effect],
        verify: bool,
    ) -> int:
        """Apply the effects on one chunk's plan: notes, clamped values, held rows. Returns
        the rows held back."""
        if not effects:
            return 0
        notes = guard_notes(data)
        holds: dict[int, Effect] = {}
        by_row = {int(r["row"]): r for r in data["records"]}
        for (_, row), e in effects.items():
            text = e.text()
            if text:
                notes[row] = "; ".join(dict.fromkeys(x for x in (notes.get(row), text) if x))
            if verify:
                continue
            if e.hold:
                holds[row] = e
            elif e.clamp and row in by_row:
                body = by_row[row].get("body") or {}
                low = {k.lower(): k for k in body}
                for f, v in e.clamp.items():
                    k = low.get(f.lower())
                    if k is not None:
                        body[k] = v
        data[NOTES_KEY] = sorted([r, t] for r, t in notes.items())
        save_plan_data(conn.store, ch["plan_id"], data)
        if not holds:
            return 0
        issues = [
            RowIssue(
                row=row,
                code=GUARD_REVIEW if e.hold == "review" else GUARD_SKIP,
                message=e.text() or "held by a guard",
                match_key=str((by_row.get(row) or {}).get("match_key") or ""),
                record_id=(by_row.get(row) or {}).get("record_id"),
            )
            for row, e in sorted(holds.items())
        ]
        keep = {row for row, e in holds.items() if e.hold == "review"}
        dropped = retract_rows(conn.store, ch["plan_id"], issues, keep_as=HELD_KEY, keep_rows=keep)
        gone = sum(dropped.values())
        ch["total"] = int(ch["total"]) - gone
        ch["held"] = int(ch.get("held") or 0) + gone
        for op, k in dropped.items():
            dr.counts[op] = dr.counts.get(op, 0) - k
            if dr.counts[op] <= 0:
                del dr.counts[op]
        return gone

    # destinations that write as they read

    async def _guard_rows(
        self: Any,
        d: Any,
        dr: Any,
        table: str,
        columns: dict[str, str],
        read_was: Callable[[list[dict[str, Any]]], Any] | None = None,
    ) -> tuple[RowGuards | None, str | None]:
        """Check the guards of a destination that writes as it reads, over all its rows
        first. `columns`: field -> input column; `read_was`: async, a chunk's rows -> each
        row's current values (field -> value, None when there is no record). Returns the
        verdict and why a real run stops."""
        if not getattr(d, "guards", None):
            return None, None
        names = self._columns(table)
        fields = list(columns)
        ev = Evaluator(d.guards, fields, vars=self.vars, has_was=read_was is not None)
        low = {f.lower(): c for f, c in columns.items()}
        out = RowGuards(columns=low)
        creates = getattr(d, "action", None) == "create"
        why_not = "no current value (file or database destination)"
        if read_was is not None:
            why_not = "new record" if creates else "no current value read"
        base = 0
        try:
            for got in self._rows_of(table, d.when, names):
                rows = [dict(zip(names, r, strict=True)) for r in got]
                current: list[Any] | None = None
                if read_was is not None and not creates and ev.needs_was:
                    try:
                        current = await read_was(rows)
                    except Exception as e:  # noqa: BLE001 - reported; change rules not checked
                        read_was = None
                        why_not = f"current values can't be read: {e}"
                        msg = f"guards: {why_not}; change rules not checked"
                        dr.warnings.append(msg)
                        self.log(f"warning: {dr.label}: {msg}")
                grows = []
                for k, r in enumerate(rows):
                    was = None
                    no_was: str | None = why_not
                    if current is not None:
                        was = current[k]
                        no_was = None if was is not None else "new record or not found"
                    grows.append(
                        GuardRow(
                            base + k,
                            {f: r.get(c) for f, c in low.items()},
                            was,
                            r,
                            no_was=no_was,
                            ref=f"row {base + k + 1}",
                        )
                    )
                out.effects.update(ev.rows(grows))
                base += len(rows)
            for key, e in ev.finish().items():
                if key in out.effects:
                    out.effects[key].merge(e)
                else:
                    out.effects[key] = e
        except GuardError as e:
            ev.close()
            return None, f"guards: {e}"
        ev.close()
        stop = self._guard_done(d, dr, ev, out.held)
        out.stops = list(ev.stops)
        return out, stop

    async def _write_guards(self: Any, d: Any, dr: Any, table: str, cols: list[str]) -> None:
        """A file or database destination's guards, over its rows before it writes (new
        values only: it has no current values)."""
        self._row_guards.pop(dr.index, None)
        if not getattr(d, "guards", None):
            return
        err = self._guard_config(d, dr, cols)
        g = None
        if err is None:
            header, sources = self._header(d, dr, cols)
            g, err = await self._guard_rows(d, dr, table, dict(zip(header, sources, strict=True)))
        if err:
            if self.plan_only(d):
                self._fail(dr, err, stop=False)
                return
            self._copy_output(d, table)
            self._fail(dr, err, stop=True)
        self._row_guards[dr.index] = g

    def _guarded_tuples(
        self: Any,
        g: RowGuards | None,
        header: list[str],
        batches: Iterator[list[tuple[Any, ...]]],
    ) -> Iterator[list[tuple[Any, ...]]]:
        """Batches of output tuples (in `header` order) without the held rows and with the
        clamped values."""
        if g is None or not g.effects:
            yield from batches
            return
        pos = {h.lower(): k for k, h in enumerate(header)}
        base = 0
        for rows in batches:
            out = []
            for k, r in enumerate(rows):
                e = g.effects.get(base + k)
                if e is None:
                    out.append(r)
                    continue
                if e.hold:
                    continue
                if e.clamp:
                    vals = list(r)
                    for f, v in e.clamp.items():
                        at = pos.get(f.lower())
                        if at is not None:
                            vals[at] = v
                    r = tuple(vals)
                out.append(r)
            base += len(rows)
            if out:
                yield out

    # Finance & Operations / Business Central current values

    def _odata_was(
        self: Any, client: Any, entity: Any, d: Any, mapping: dict[str, str], company: Any
    ) -> Callable[[list[dict[str, Any]]], Any]:
        """Reads the current values of a chunk's records (field -> value, None when there is
        no record): `$filter` on the key fields, a few rows per request."""
        from d365tool.connectors.odataquery import format_value
        from d365tool.connectors.odatawrite import resolve_fields

        keys = list(resolve_fields(entity, d.keys).values()) if d.keys else list(entity.keys)
        props = {f: p for f in mapping if (p := entity.prop(f)) is not None}
        select = list(dict.fromkeys([*keys, *(p.name for p in props.values())]))
        source = {}
        for f, c in mapping.items():
            p = entity.prop(f)
            if p is not None:
                source[p.name.lower()] = c
        fo = any(k.lower() == "dataareaid" for k in keys)

        def key_values(row: dict[str, Any]) -> list[Any] | None:
            out = []
            for k in keys:
                v = row.get(source[k.lower()]) if k.lower() in source else None
                if v in (None, "") and k.lower() == "dataareaid":
                    v = company
                if v in (None, ""):
                    return None
                out.append(v)
            return out

        def norm(values: list[Any]) -> tuple[str, ...]:
            return tuple(str(v).lower() for v in values)

        async def read(rows: list[dict[str, Any]]) -> list[dict[str, Any] | None]:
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
                params = {"$filter": " or ".join(ors), "$select": ",".join(select)}
                if fo:
                    params["cross-company"] = "true"
                async with sem:
                    data = await client.get(path, params)
                for rec in data.get("value", []):
                    found[norm([rec.get(k) for k in keys])] = rec

            parts = [
                wanted[s : s + ODATA_READ_ROWS] for s in range(0, len(wanted), ODATA_READ_ROWS)
            ]
            await asyncio.gather(*(one(p) for p in parts))
            out: list[dict[str, Any] | None] = [None] * len(rows)
            for n, kv in wanted:
                rec = found.get(norm(kv))
                if rec is not None:
                    out[n] = {f.lower(): rec.get(p.name) for f, p in props.items()}
            return out

        return read


def held_result(g: RowGuards, index: int, values: dict[str, Any] | None) -> Any:
    """The result of a row a guard held back (F&O / Business Central)."""
    from d365tool.connectors.odatawrite import RowResult

    return RowResult(HELD, error=g.note(index) or "held by a guard", values=values)
