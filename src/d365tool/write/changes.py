"""Change files: what a run would send (or sent) to Dataverse, F&O or Business Central.

Each destination's rows go to `<folder>/<job> - <destination>.csv` (a dry run's to
`<job> - <destination> (dry run).csv`):

- `action`: create, update, upsert, delete, ... (`none` for rows ignore_unchanged left out);
- `table`: the target table (entity);
- the match key column(s): the primary key (for creates a placeholder id, so chained
  destinations can refer to it) and alternate-key / match-field values;
- context columns (`review_columns`): input values shown for the reviewer, not written;
- every mapped column with the value that would be sent, after coercion: lookups as
  `entityset(id)`, choices as their value plus `<column>_label` when the input held a label;
- with the before values (`compare`, dry runs): a `<column> (was)` column before each mapped
  column with the record's current value (`write.compare`), and `changed`, the columns
  whose value differs (rows where none does are noted `unchanged`);
- `guard` (destinations with `guards`): what the guards found on the row (a rule it
  failed, a value clamped, why change rules weren't checked); rows a guard held back for
  review are listed with the note `held by guard`;
- `note`: placeholder id, unchanged, ...;
- a real run's file (`sent`) also has `result` (ok, failed, not_sent, skipped, unchanged,
  changed_since_review) and `error` for every row.

Rows that would not be sent (invalid, skipped) go to `<job> - <destination> - rejected.csv`
with the reason. Files are written whole (atomically); the change file has a header even
when nothing would change.
"""

from __future__ import annotations

import csv
import json
import re
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

from d365tool.oscompat import atomic_output, safe_name

PLACEHOLDER_PREFIX = "00000000-0000-0000-dddd-"
REJECTED_SUFFIX = " - rejected"
DRY_RUN_SUFFIX = " (dry run)"
# The folder in a run's log folder that keeps a copy of each of its change files.
CHANGES_DIR = "changes"
NOTE = "note"
CHANGED = "changed"
WAS = " (was)"
NAME_SUFFIX = "_name"
LABEL_SUFFIX = "_label"
# A context column (`review_columns`) whose name a written column already has.
INPUT = " (input)"
RESULT = "result"
ERROR = "error"
GUARD = "guard"
HELD = "held_by_guard"
HELD_NOTE = "held by guard"
# Outcomes of a sent row that are not a success; anything else written is `ok`.
NOT_OK = frozenset(
    {
        "failed",
        "not_sent",
        "skipped",
        "unchanged",
        "invalid",
        "error",
        "changed_since_review",
        HELD,
    }
)
_GUID = re.compile(r"\{?[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\}?")
_KEY_PART = re.compile(r"([A-Za-z_][\w.]*)=('(?:[^']|'')*'|[^,)]+)")


def change_paths(
    folder: Path, job: str, destination: str, taken: set[str], suffix: str = ""
) -> tuple[Path, Path]:
    """(change file, rejected file) for a destination; names unique within a run. `suffix`
    (e.g. DRY_RUN_SUFFIX) ends the name."""
    stem = f"{safe_name(job, default='job')} - {safe_name(destination, default='destination')}"
    base, n = stem, 2
    while (stem + suffix).lower() in taken:
        stem = f"{base} ({n})"
        n += 1
    stem += suffix
    taken.add(stem.lower())
    return folder / f"{stem}.csv", folder / f"{stem}{REJECTED_SUFFIX}.csv"


def sent_result(result: str) -> str:
    """A written row's outcome as a change file's `result`."""
    return result if result in NOT_OK else "ok"


def cell(v: Any) -> Any:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, dict | list):
        return json.dumps(v, default=str, ensure_ascii=False)
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, bytes):
        return f"<{len(v)} bytes>"
    return v


def is_placeholder(v: Any) -> bool:
    return isinstance(v, str) and PLACEHOLDER_PREFIX in v.lower()


class _Sheet:
    """Rows spooled to a temporary file while their columns are collected, then written
    as one CSV whose header holds every column seen."""

    def __init__(self, path: Path, head: list[str], tail: list[str]) -> None:
        self.path = path
        self.head = list(dict.fromkeys(head))
        self.tail = [c for c in tail if c not in self.head]
        self._cols: dict[str, None] = {}
        self._spool = tempfile.TemporaryFile("w+", encoding="utf-8")
        self.rows = 0

    def expect(self, cols: list[str]) -> None:
        for c in cols:
            if c not in self.head and c not in self.tail:
                self._cols.setdefault(c, None)

    def add(self, row: dict[str, Any]) -> None:
        self.expect(list(row))
        self._spool.write(json.dumps({k: cell(v) for k, v in row.items()}, default=str) + "\n")
        self.rows += 1

    def columns(self) -> list[str]:
        return [*self.head, *self._cols, *self.tail]

    def write(self) -> None:
        cols = self.columns()
        self._spool.seek(0)
        try:
            with atomic_output(self.path) as tmp:
                with tmp.open("w", encoding="utf-8", newline="") as fh:
                    w = csv.DictWriter(fh, fieldnames=cols, restval="", extrasaction="ignore")
                    w.writeheader()
                    for line in self._spool:
                        w.writerow(json.loads(line))
        finally:
            self._spool.close()

    def discard(self) -> None:
        self._spool.close()


class ChangeFile:
    """The change file and rejected file of one destination."""

    def __init__(
        self,
        path: Path,
        rejected: Path,
        *,
        table: str,
        keys: list[str],
        columns: list[str],
        input_columns: list[str],
        sent: bool = False,
        compared: bool = False,
        context: list[str] | None = None,
        guarded: bool = False,
    ) -> None:
        self.table = table
        self.sent = sent
        self.guarded = guarded
        self.keys = list(dict.fromkeys(keys))
        # Input columns shown for context after the key (`review_columns`), not written:
        # (header, input column); a name the change file already uses gets " (input)".
        low_in = {c.lower(): c for c in input_columns}
        taken = {c.lower() for c in ["action", "table", *self.keys, *columns]}
        self.context: list[tuple[str, str]] = []
        for c in dict.fromkeys(context or []):
            head = c if c.lower() not in taken else f"{c}{INPUT}"
            taken.add(head.lower())
            self.context.append((head, low_in.get(c.lower(), c)))
        tail = [CHANGED] if compared else []
        tail += [GUARD] if guarded else []
        tail += [NOTE, RESULT, ERROR] if sent else [NOTE]
        head = ["action", "table", *self.keys, *(h for h, _ in self.context)]
        self.changes = _Sheet(path, head, tail)
        self.changes.expect([c for c in columns if c not in self.keys])
        self.rejected = _Sheet(rejected, ["action", "table", "row"], ["code", "reason"])
        self.rejected.expect([c for c in input_columns if c not in ("code", "reason")])

    def change(
        self,
        action: str,
        values: dict[str, Any],
        notes: list[str],
        result: str | None = None,
        error: Any = None,
        source: dict[str, Any] | None = None,
        guard: str | None = None,
    ) -> None:
        """`source`: the input row, for the context columns; `guard`: the guards' note."""
        notes = list(notes)
        if "placeholder id" not in notes and any(is_placeholder(v) for v in values.values()):
            notes.append("uses placeholder id")
        row = {"action": action, "table": self.table, **values}
        if source is not None:
            for head, col in self.context:
                row[head] = source.get(col)
        if self.guarded:
            row[GUARD] = guard or ""
        row[NOTE] = "; ".join(dict.fromkeys(n for n in notes if n))
        if self.sent:
            row[RESULT] = result
            row[ERROR] = error
        self.changes.add(row)

    def reject(self, action: str, row_no: int, row: dict[str, Any], code: Any, reason: Any) -> None:
        out = {"action": action, "table": self.table, "row": row_no}
        out.update({k: v for k, v in row.items() if k not in out})
        out["code"] = code
        out["reason"] = reason
        self.rejected.add(out)

    def close(self) -> tuple[int, int]:
        """Write the change file (a header only when nothing would change) and, when rows
        were rejected, the rejected file (an earlier run's is removed when none were);
        returns (change rows, rejected rows)."""
        try:
            self.changes.write()
        finally:
            if self.rejected.rows:
                self.rejected.write()
            else:
                self.rejected.discard()
                self.rejected.path.unlink(missing_ok=True)
        return self.changes.rows, self.rejected.rows

    def discard(self) -> None:
        self.changes.discard()
        self.rejected.discard()


def key_values(key_path: str | None) -> dict[str, str]:
    """Alternate-key values of an address such as `contacts(emailaddress1='a@b.c')`."""
    if not key_path or "(" not in key_path:
        return {}
    inner = key_path.split("(", 1)[1].rsplit(")", 1)[0]
    out = {}
    for name, raw in _KEY_PART.findall(inner):
        v = raw.strip()
        if v.startswith("'") and v.endswith("'"):
            v = v[1:-1].replace("''", "'")
        out[name.lower()] = v
    return out


def _bind(v: Any) -> Any:
    return v.lstrip("/") if isinstance(v, str) else v


def record_values(rec: dict[str, Any]) -> dict[str, Any]:
    """Column -> value a planned Dataverse record would send (annotations left out)."""
    out: dict[str, Any] = {}

    def take(body: dict[str, Any]) -> None:
        for k, v in body.items():
            if k.startswith("@"):
                continue
            if k.endswith("@odata.bind"):
                out[k[: -len("@odata.bind")]] = _bind(v)
            elif "@" not in k:
                out[k] = v

    take(rec.get("body") or {})
    for k, v in (rec.get("state") or {}).items():
        out[k] = v
    for f in rec.get("files") or []:
        out[f.get("attribute")] = f.get("name")
    req = rec.get("request") or None
    if req and isinstance(req.get("body"), dict):
        take(req["body"])
    return out


class DataverseChanges(ChangeFile):
    """Change rows of a Dataverse destination, added a planned chunk at a time.

    `compare` (column -> attribute, see `write.compare.column_attrs`) adds each mapped
    column's current value (`<column> (was)`) and `changed`; `add` then takes the chunk's
    current values. `sets` names the entity set of a lookup's target table."""

    def __init__(
        self,
        path: Path,
        rejected: Path,
        *,
        entity: str,
        primary_id: str,
        match_keys: list[str],
        mapping: dict[str, str],
        input_columns: list[str],
        choices: set[str] | None = None,
        sent: bool = False,
        compare: dict[str, Any] | None = None,
        sets: dict[str, str] | None = None,
        primary_name: str | None = None,
        context: list[str] | None = None,
        guarded: bool = False,
    ) -> None:
        self.primary_id = primary_id.lower()
        # Choice (option set, two-option) attributes: their input may be a label.
        self.choices = {c.lower() for c in choices or ()}
        self.match_keys = [k.lower() for k in match_keys if k.lower() != self.primary_id]
        # attribute -> input column it is read from
        self.sources = {a.split(":", 1)[0].lower(): c for c, a in mapping.items()}
        mapped = [a for a in self.sources if a != self.primary_id]
        self.compare = compare
        self.sets = sets or {}
        self.fields = [a for a in mapped if a not in self.match_keys]
        name = (primary_name or "").lower()
        self.primary_name = name if name and name not in (self.primary_id, *mapped) else None
        # Rows compared with the current record: some column differs / none does.
        self.changed_rows = 0
        self.unchanged_rows = 0
        columns = mapped
        if compare is not None:
            columns = [c for a in mapped for c in ((a + WAS, a) if a in self.fields else (a,))]
        super().__init__(
            path,
            rejected,
            table=entity,
            keys=[self.primary_id, *self.match_keys],
            columns=columns,
            input_columns=input_columns,
            sent=sent,
            compared=compare is not None,
            context=context,
            guarded=guarded,
        )

    def _source(self, row: dict[str, Any], attr: str) -> Any:
        col = self.sources.get(attr)
        if col is None:
            low = {k.lower(): k for k in row}
            col = low.get(attr)
        return row.get(col) if col is not None else None

    def _column(self, key: str) -> str:
        """A planned value's column: with `compare`, a lookup bound through a navigation
        property goes under its attribute's name."""
        if self.compare is None:
            return key
        a = self.compare.get(key.lower())
        return a.logical_name if a is not None else key

    def add(
        self,
        rows: list[dict[str, Any]],
        outcome: list[tuple[str, Any, Any, Any, Any]],
        records: list[dict[str, Any]],
        current: dict[int, Any] | None = None,
        guards: dict[int, str] | None = None,
        stored: dict[int, dict[str, tuple[Any, Any, str]]] | None = None,
    ) -> None:
        """`current`: input row -> the record's current values (None: not found), for the
        rows that were looked up; `guards`: input row -> the guards' note; `stored`: input
        row -> column -> (value given, value Dynamics stores, precision mode) for numbers
        with more decimals than their column keeps (`write.precision`): the stored value is
        shown, with a note. `records` also holds the records of rows a guard held back for
        review."""
        from d365tool.write.precision import note as precision_note

        by_row: dict[int, dict[str, Any]] = {}
        for rec in records:
            by_row.setdefault(int(rec["row"]), rec)
        guards = guards or {}
        stored = stored or {}
        for k, (res, rid, _, code, msg) in enumerate(outcome):
            row = rows[k] if k < len(rows) else {}
            rec = by_row.get(k + 1)
            guard = guards.get(k + 1)
            if res == HELD and rec is None:
                # Held back silently (on_fail: skip): counted, not listed.
                continue
            if res == "unchanged":
                if self.compare is not None:
                    self.unchanged_rows += 1
                self.change("none", {self.primary_id: rid}, ["unchanged"], "unchanged", source=row)
                continue
            if res in ("invalid", "skipped", "error", "failed") and not (self.sent and rec):
                self.reject(res, k + 1, row, code, msg)
                continue
            if rec is None:
                continue
            action = str(rec.get("op") or res.removeprefix("would_"))
            values = {self._column(c): v for c, v in record_values(rec).items()}
            keys = key_values(rec.get("key_path"))
            out: dict[str, Any] = {self.primary_id: rid}
            values.pop(self.primary_id, None)
            for mk in self.match_keys:
                if mk in values:
                    out[mk] = values.pop(mk)
                elif mk in keys:
                    out[mk] = keys[mk]
                else:
                    out[mk] = self._source(row, mk)
            notes = []
            for col, (given, kept, mode) in (stored.get(k + 1) or {}).items():
                key = self._column(col)
                if key in values:
                    values[key] = kept
                    notes.append(precision_note(key, given, kept, mode))
            if self.compare is not None:
                notes += self._compare(action, k + 1, values, out, current)
                cur = current.get(k + 1) if current is not None else None
                if cur and is_placeholder(rid) and cur.get(self.primary_id):
                    # Found by its alternate key: the record's own id, not a placeholder.
                    rid = out[self.primary_id] = cur[self.primary_id]
            for attr, v in values.items():
                out[attr] = v
                low = attr.lower()
                raw = self._source(row, low)
                if low in self.choices:
                    if isinstance(raw, str) and raw.strip() and not _is_number(raw):
                        out[f"{attr}{LABEL_SUFFIX}"] = raw
                elif self.compare is not None and isinstance(raw, str) and raw.strip():
                    a = self.compare.get(low)
                    if a is not None and a.is_lookup and not _GUID.fullmatch(raw.strip()):
                        out[f"{attr}{NAME_SUFFIX}"] = raw
            if is_placeholder(rid) and not rec.get("record_id"):
                notes.insert(0, "placeholder id")
            if rec.get("also_ids"):
                notes.append("also " + ", ".join(rec["also_ids"]))
            if res == HELD:
                notes.insert(0, HELD_NOTE)
            if not self.sent:
                self.change(action, out, notes, source=row, guard=guard)
                continue
            error = None if res == HELD else f"{code}: {msg}" if code and msg else msg or code
            self.change(action, out, notes, sent_result(res), error, source=row, guard=guard)

    def _compare(
        self,
        action: str,
        row: int,
        values: dict[str, Any],
        out: dict[str, Any],
        current: dict[int, Any] | None,
    ) -> list[str]:
        """Fill the `(was)` columns and `changed` of one row; returns its notes."""
        from d365tool.write.compare import compare_values

        assert self.compare is not None
        looked = current is not None and row in current
        cur = current.get(row) if current is not None else None
        delete = action == "delete"
        extra = [*self.fields, *([self.primary_name] if self.primary_name else [])]
        if self.primary_name and delete:
            self.changes.expect([self.primary_name + WAS])
        notes: list[str] = []
        if looked:
            was, changed = compare_values(
                self.compare, values, cur, self.sets, delete=delete, extra=extra if delete else []
            )
            for col, v in was.items():
                out[col + WAS] = v
            if cur is None:
                notes.append("new record" if action == "upsert" else "record not found")
        else:
            changed = [c for c, v in values.items() if v not in (None, "")]
        out[CHANGED] = ", ".join(changed)
        if looked and cur is not None and not changed:
            self.unchanged_rows += 1
            notes.append("unchanged")
        else:
            self.changed_rows += 1
        return notes


class ODataChanges(ChangeFile):
    """Change rows of a Finance & Operations / Business Central destination. A real run's
    (`sent`) rows carry the destination's `action`."""

    def __init__(self, *args: Any, action: str = "", **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.action = action

    def add(
        self,
        rows: list[dict[str, Any]],
        results: list[Any],
        guards: list[str] | None = None,
    ) -> None:
        """`guards`: each row's guard note."""
        for k, (row, res) in enumerate(zip(rows, results, strict=True)):
            values = dict(getattr(res, "values", None) or {})
            values.pop("__create__", None)
            guard = guards[k] if guards is not None and k < len(guards) else None
            if res.result == HELD:
                # Held back for review (listed) or silently (on_fail: skip, no values).
                if values:
                    self.change(
                        self.action,
                        values,
                        [HELD_NOTE],
                        HELD if self.sent else None,
                        source=row,
                        guard=guard,
                    )
                continue
            if res.result.startswith("would_") and not self.sent:
                self.change(res.result.removeprefix("would_"), values, [], source=row, guard=guard)
            elif res.result == "invalid" or (res.result == "failed" and not values):
                self.reject(res.result, k + 1, row, None, res.error)
            elif self.sent and values:
                notes = [f"key {res.key}"] if res.result == "created" and res.key else []
                result = "not_sent" if res.result.startswith("would_") else res.result
                self.change(
                    self.action,
                    values,
                    notes,
                    sent_result(result),
                    res.error,
                    source=row,
                    guard=guard,
                )


def _is_number(s: str) -> bool:
    try:
        float(s.strip())
    except ValueError:
        return False
    return True
