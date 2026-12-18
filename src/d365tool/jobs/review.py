"""The review workbook: one Excel file showing what a run would change (or changed).

Built from a run's change files (`write.changes`), streamed row by row (openpyxl write-only
mode), so it costs little memory however many rows there are:

- **Summary**: the run, job (or flow), environment and profile, dry or real, when it
  started, then one line per destination (job and destination, table, sheet, planned
  counts by action, changed / unchanged / rejected rows, change files), then "Rows not
  used": per source, the rows read and how many reached an output (`jobs.rowusage`);
- **one sheet per destination**, named after its table: `action`, the key column(s), its
  context columns (`review_columns`), then for every column `<column> (was)` and
  `<column> (will be)` side by side, then `changed`, `guards` (what the destination's
  guards found on the row, when it has guards) and `note` (a real run's also `result` and
  `error`). A value that changes is shaded.
  Past `MAX_SHEET_ROWS` rows a destination continues on `<table> (2)` and so on;
- **Guards**, when a destination has guards (`jobs.guards`): one line per rule, with the
  rows it checked, passed, failed, clamped and held back, and examples;
- **Rejected**: the rows that would not be sent, with the reason, when there are any.

`review.json` next to the workbook keeps the summary and the first rows of each sheet for
the app's preview.
"""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from d365tool.oscompat import atomic_output, atomic_write_text
from d365tool.write.changes import (
    CHANGED,
    CHANGES_DIR,
    ERROR,
    GUARD,
    LABEL_SUFFIX,
    NAME_SUFFIX,
    NOTE,
    RESULT,
    WAS,
)

REVIEW_FILE = "review.xlsx"
PREVIEW_FILE = "review.json"
# Data rows per sheet (Excel's limit, less the header row).
MAX_SHEET_ROWS = 1_048_575
PREVIEW_ROWS = 10
# Rows read to size the columns.
WIDTH_ROWS = 50
MAX_WIDTH = 60
SHEET_NAME_MAX = 31
CHANGED_FILL = "FFF2CC"
WILL_BE = " (will be)"
GUARDS_HEAD = "guards"
_TAIL = (CHANGED, GUARD, NOTE, RESULT, ERROR)
GUARD_SHEET_HEAD = [
    "Destination",
    "Table",
    "Guard",
    "Field",
    "Rule",
    "On fail",
    "Rows checked",
    "Passed",
    "Failed",
    "Clamped",
    "Held",
    "Not checked",
    "Value",
    "Examples",
]
_BAD_NAME = re.compile(r"[\[\]:*?/\\]")


@dataclass
class Part:
    """One destination's change files and counts."""

    destination: str
    table: str
    job: str = ""
    task: str = ""
    action: str = ""
    change_file: Path | None = None
    rejected_file: Path | None = None
    keys: list[str] = field(default_factory=list)
    # Context columns (`review_columns`): input values shown after the key.
    context: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    rows: int = 0
    rejected: int = 0
    compared: bool = False
    changed: int = 0
    unchanged: int = 0
    compare_seconds: float | None = None
    sheets: list[str] = field(default_factory=list)
    # Guard results (`DestinationReport.guards`), rows held back and clamped.
    guards: list[dict[str, Any]] = field(default_factory=list)
    held: int = 0
    clamped: int = 0
    guard_stop: bool = False


@dataclass
class Run:
    """What the Summary sheet says about the run."""

    run_id: Any
    name: str
    kind: str = "job"  # job / flow
    profile: str = ""
    environment_url: str = ""
    dry_run: bool = True
    dry_reason: str | None = None
    local_only: bool = False
    started_at: float | None = None
    # Why a real run would be refused (`envguard`): shown first on the Summary sheet.
    environment_errors: list[str] = field(default_factory=list)
    # Per source, the rows that reached no output (`JobReport.row_usage`); a flow's source
    # names start with their task.
    row_usage: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Sources that read a dry-run copy an earlier task of the flow dry run made
    # (`JobReport.dry_run_inputs` notes; a flow's start with their task).
    dry_run_inputs: list[str] = field(default_factory=list)

    @property
    def mode(self) -> str:
        if self.dry_run and self.dry_reason == "read_only":
            return "Dry run (environment is read-only): nothing was written"
        if self.dry_run:
            return "Dry run: nothing was written"
        if self.local_only:
            return "Local files only: nothing was written to the environment"
        return "Real run"


def _kept(log_dir: str | None, name: str | None) -> Path | None:
    """A change file as a run's report names it: its copy in the run folder, else itself."""
    if not name:
        return None
    if log_dir:
        kept = Path(log_dir) / CHANGES_DIR / Path(name).name
        if kept.is_file():
            return kept
    p = Path(name)
    return p if p.is_file() else None


def parts_of(report: dict[str, Any], task: str = "") -> list[Part]:
    """The destinations of a job report (`report.json`) that wrote a change file."""
    out = []
    log_dir = report.get("log_dir")
    for d in report.get("destinations") or []:
        if not d.get("change_file"):
            continue
        out.append(
            Part(
                destination=str(d.get("label") or d.get("target") or ""),
                table=str(d.get("target") or d.get("label") or "table"),
                job=str(report.get("job") or ""),
                task=task,
                action=str(d.get("action") or ""),
                change_file=_kept(log_dir, d.get("change_file")),
                rejected_file=_kept(log_dir, d.get("rejected_file")),
                keys=list(d.get("change_keys") or []),
                context=list(d.get("change_context") or []),
                counts={k: int(v) for k, v in (d.get("counts") or {}).items() if v},
                rows=int(d.get("change_rows") or 0),
                rejected=int(d.get("rejected_rows") or 0),
                compared=bool(d.get("compared")),
                changed=int(d.get("changed_rows") or 0),
                unchanged=int(d.get("unchanged_rows") or 0),
                compare_seconds=d.get("compare_seconds"),
                guards=list(d.get("guards") or []),
                held=int(d.get("held_by_guard") or 0),
                clamped=int(d.get("guard_clamped") or 0),
                guard_stop=bool(d.get("guard_stop")),
            )
        )
    return out


def run_of(report: dict[str, Any]) -> Run:
    return Run(
        run_id=report.get("run_id"),
        name=str(report.get("job") or ""),
        profile=str(report.get("profile") or ""),
        environment_url=str(report.get("environment_url") or ""),
        dry_run=bool(report.get("dry_run")),
        dry_reason=report.get("dry_reason"),
        local_only=bool(report.get("local_only")),
        started_at=report.get("started_at"),
        environment_errors=[str(x) for x in report.get("environment_errors") or []],
        row_usage=dict(report.get("row_usage") or {}),
        dry_run_inputs=_inputs(report),
    )


def _inputs(report: dict[str, Any], task: str = "") -> list[str]:
    where = f"task {task}: " if task else ""
    return [f"{where}{e.get('note')}" for e in report.get("dry_run_inputs") or [] if e.get("note")]


USAGE_HEAD = ["Source", "Rows read", "Reached an output", "Not used", "Note"]


def usage_rows(usage: dict[str, dict[str, Any]]) -> list[list[Any]]:
    """The "Rows not used" lines: one per source that reached a destination's input or
    was measured, flagged ones first."""
    out = []
    for name, e in usage.items():
        if e.get("note") == "no destination reads it":
            continue
        if e.get("flagged"):
            note = "Warning: check the steps that read it"
        elif e.get("expect_unused"):
            note = "expected (expect_unused)"
        else:
            note = e.get("note") or ""
        row = [name, e.get("read"), e.get("reached"), e.get("unused"), note]
        out.append((not e.get("flagged"), row))
    return [row for _, row in sorted(out, key=lambda x: x[0])]


class _Names:
    """Sheet names: unique (ignoring case), at most 31 characters, none Excel refuses."""

    def __init__(self) -> None:
        self.taken = {"summary", "rejected", "guards"}

    def make(self, base: str) -> str:
        base = _BAD_NAME.sub("_", base).strip("'").strip() or "Sheet"
        n = 1
        while True:
            suffix = "" if n == 1 else f" ({n})"
            name = base[: SHEET_NAME_MAX - len(suffix)].rstrip() + suffix
            if name.lower() not in self.taken:
                self.taken.add(name.lower())
                return name
            n += 1


def _counts(c: dict[str, int]) -> str:
    return ", ".join(f"{k} {v:,}" for k, v in c.items() if v)


def _when(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else ""


def _layout(
    header: list[str], keys: list[str], context: list[str] | None = None
) -> tuple[list[str], list[str], list[str]]:
    """(key and context columns, value columns, tail columns) of a change file."""
    cols = set(header)
    keys = [k for k in [*keys, *(context or [])] if k in cols]
    skip = {"action", "table", *keys, *_TAIL}
    extras = {
        c
        for c in header
        for suffix in (LABEL_SUFFIX, NAME_SUFFIX)
        if c.endswith(suffix) and c[: -len(suffix)] in cols
    }
    fields = [c for c in header if c not in skip and not c.endswith(WAS) and c not in extras]
    tail = [c for c in _TAIL if c in cols or c in (CHANGED, NOTE)]
    return keys, fields, tail


class _Book:
    def __init__(self, row_limit: int) -> None:
        from openpyxl import Workbook

        self.wb = Workbook(write_only=True)
        self.row_limit = max(1, row_limit)
        self.names = _Names()

    def sheet(self, name: str, header: list[str], widths: list[int]) -> Any:
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.styles import Font
        from openpyxl.utils import get_column_letter

        ws = self.wb.create_sheet(name)
        ws.freeze_panes = "A2"
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(i)].width = w
        cells = []
        for h in header:
            c = WriteOnlyCell(ws, value=h)
            c.font = Font(bold=True)
            cells.append(c)
        ws.append(cells)
        return ws

    @staticmethod
    def finish(ws: Any, columns: int, rows: int) -> None:
        from openpyxl.utils import get_column_letter

        ws.auto_filter.ref = f"A1:{get_column_letter(max(1, columns))}{rows + 1}"


def _width(values: list[Any]) -> int:
    longest = max((len(str(v)) for v in values if v not in (None, "")), default=0)
    return max(8, min(MAX_WIDTH, longest + 2))


def _cell_value(v: str) -> Any:
    return v if v != "" else None


class Review:
    """Writes the review workbook of one run (a job's, or a flow's of all its job runs)."""

    def __init__(self, run: Run, parts: list[Part], *, row_limit: int | None = None) -> None:
        self.run = run
        self.parts = parts
        self.row_limit = row_limit if row_limit is not None else MAX_SHEET_ROWS
        self.flow = run.kind == "flow"
        self.preview: dict[str, Any] = {}

    def write(self, path: Path) -> dict[str, Any]:
        """Write the workbook (atomically) and `review.json` beside it; returns the preview."""
        book = _Book(self.row_limit)
        for p in self.parts:
            first = p.table or p.destination
            p.sheets = [book.names.make(first)]
            extra = max(0, (max(p.rows, 1) - 1) // book.row_limit)
            p.sheets += [book.names.make(first) for _ in range(extra)]
        summary = self._summary(book)
        sheets = [self._part(book, p) for p in self.parts]
        guards = self._guards(book)
        rejected = self._rejected(book)
        with atomic_output(path) as tmp:
            book.wb.save(str(tmp))
        self.preview = {
            "file": path.name,
            "kind": self.run.kind,
            "mode": self.run.mode,
            "dry_run": self.run.dry_run,
            "dry_reason": self.run.dry_reason,
            "summary": summary,
            "sheets": sheets,
            "guards": guards,
            "rejected": rejected,
        }
        atomic_write_text(
            path.with_name(PREVIEW_FILE), json.dumps(self.preview, default=str, indent=1)
        )
        return self.preview

    def _summary(self, book: _Book) -> dict[str, Any]:
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.styles import Font

        r = self.run
        mismatch = [
            ("ENVIRONMENT MISMATCH", f"{m} (a real run is refused)") for m in r.environment_errors
        ]
        facts = [
            *mismatch,
            ("Run", r.run_id),
            ("Flow" if self.flow else "Job", r.name),
            ("Environment", r.environment_url),
            ("Profile", r.profile),
            ("Mode", r.mode),
            ("Started", _when(r.started_at)),
            *(("Dry-run input", x) for x in r.dry_run_inputs),
        ]
        head = ["Job"] if self.flow else []
        head += [
            "Destination",
            "Table",
            "Sheet",
            "Planned" if r.dry_run or r.local_only else "Done",
            "Changed",
            "Unchanged",
            "Rejected",
        ]
        guarded = any(p.guards for p in self.parts)
        if guarded:
            head += ["Guard failures", "Held by guards", "Clamped"]
        head += ["Change file", "Rejected file"]
        rows = []
        for p in self.parts:
            row: list[Any] = [p.job] if self.flow else []
            row += [
                p.destination,
                p.table,
                ", ".join(p.sheets),
                _counts(p.counts),
                p.changed if p.compared else None,
                p.unchanged if p.compared else None,
                p.rejected,
            ]
            if guarded:
                failures = sum(int(g.get("failed") or 0) for g in p.guards)
                row += [failures if p.guards else None, p.held if p.guards else None]
                row += [p.clamped if p.guards else None]
            row += [
                p.change_file.name if p.change_file else "",
                p.rejected_file.name if p.rejected_file else "",
            ]
            rows.append(row)
        widths = [_width([h, *(x[i] for x in rows)]) for i, h in enumerate(head)]
        widths[0] = max(widths[0], 14)
        widths[1] = max(widths[1], _width([str(v) for _, v in facts]))
        ws = book.wb.create_sheet("Summary")
        from openpyxl.utils import get_column_letter

        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(i)].width = w
        for k, v in facts:
            c = WriteOnlyCell(ws, value=k)
            c.font = Font(bold=True)
            if (k, v) in mismatch:
                c.font = Font(bold=True, color="C00000")
                cv = WriteOnlyCell(ws, value=v)
                cv.font = Font(bold=True, color="C00000")
                ws.append([c, cv])
                continue
            ws.append([c, v])
        ws.append([])
        cells = []
        for h in head:
            c = WriteOnlyCell(ws, value=h)
            c.font = Font(bold=True)
            cells.append(c)
        ws.append(cells)
        for row in rows:
            ws.append(row)
        stops = [p for p in self.parts if p.guard_stop]
        for p in stops:
            c = WriteOnlyCell(ws, value="GUARDS")
            c.font = Font(bold=True, color="C00000")
            what = "a real run stops here" if r.dry_run else "the run stopped here"
            ws.append([c, f"{p.destination}: a guard with on_fail stop failed: {what}"])
        usage = usage_rows(r.row_usage)
        if usage:
            ws.append([])
            title = WriteOnlyCell(ws, value="Rows not used")
            title.font = Font(bold=True)
            ws.append([title])
            cells = []
            for h in USAGE_HEAD:
                c = WriteOnlyCell(ws, value=h)
                c.font = Font(bold=True)
                cells.append(c)
            ws.append(cells)
            for row in usage:
                if r.row_usage.get(row[0], {}).get("flagged"):
                    marked = []
                    for v in row:
                        c = WriteOnlyCell(ws, value=v)
                        c.font = Font(bold=True, color="C00000")
                        marked.append(c)
                    ws.append(marked)
                else:
                    ws.append(row)
        return {
            "facts": [[k, v] for k, v in facts],
            "columns": head,
            "rows": rows,
            "unused": {
                "columns": USAGE_HEAD,
                "rows": usage,
                "flagged": [n for n, e in r.row_usage.items() if e.get("flagged")],
            },
        }

    def _part(self, book: _Book, p: Part) -> dict[str, Any]:
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.styles import PatternFill

        info: dict[str, Any] = {
            "name": p.sheets[0],
            "sheets": p.sheets,
            "job": p.job,
            "destination": p.destination,
            "table": p.table,
            "columns": [],
            "rows": [],
            "changed": [],
            "total": 0,
        }
        if p.change_file is None:
            ws = book.sheet(p.sheets[0], ["action"], [10])
            book.finish(ws, 1, 0)
            return info
        fill = PatternFill("solid", start_color=CHANGED_FILL, end_color=CHANGED_FILL)
        with p.change_file.open(encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, [])
            keys, fields, tail = _layout(header, p.keys, p.context)
            idx = {c: i for i, c in enumerate(header)}
            columns = ["action", *keys]
            for f in fields:
                columns += [f + WAS, f + WILL_BE]
            columns += [GUARDS_HEAD if c == GUARD else c for c in tail]
            info["columns"] = columns
            first: list[list[str]] = []
            for raw in reader:
                first.append(raw)
                if len(first) >= WIDTH_ROWS:
                    break

            def get(raw: list[str], col: str) -> str:
                i = idx.get(col)
                return raw[i] if i is not None and i < len(raw) else ""

            def convert(raw: list[str]) -> tuple[list[Any], set[int]]:
                changed = {c.strip() for c in get(raw, CHANGED).split(",") if c.strip()}
                out: list[Any] = [get(raw, "action"), *(get(raw, k) for k in keys)]
                marks: set[int] = set()
                for f in fields:
                    will = get(raw, f)
                    name = get(raw, f + LABEL_SUFFIX) or get(raw, f + NAME_SUFFIX)
                    if name and will:
                        will = f"{will} ({name})"
                    out.append(get(raw, f + WAS))
                    if f in changed:
                        marks.add(len(out))
                    out.append(will)
                out += [get(raw, c) for c in tail]
                return out, marks

            converted = [convert(r) for r in first]
            widths = [_width([c, *(row[i] for row, _ in converted)]) for i, c in enumerate(columns)]
            sheet_no = 0
            ws = book.sheet(p.sheets[0], columns, widths)
            in_sheet = 0
            total = 0

            def rows_iter():
                yield from converted
                for raw in reader:
                    yield convert(raw)

            for row, marks in rows_iter():
                if in_sheet >= book.row_limit:
                    book.finish(ws, len(columns), in_sheet)
                    sheet_no += 1
                    if sheet_no >= len(p.sheets):
                        p.sheets.append(book.names.make(p.table or p.destination))
                    ws = book.sheet(p.sheets[sheet_no], columns, widths)
                    in_sheet = 0
                cells: list[Any] = []
                for i, v in enumerate(row):
                    if i in marks:
                        c = WriteOnlyCell(ws, value=_cell_value(v))
                        c.fill = fill
                        cells.append(c)
                    else:
                        cells.append(_cell_value(v))
                ws.append(cells)
                if total < PREVIEW_ROWS:
                    info["rows"].append(row)
                    info["changed"].append(sorted(marks))
                in_sheet += 1
                total += 1
            book.finish(ws, len(columns), in_sheet)
        info["sheets"] = p.sheets
        info["total"] = total
        return info

    def _guards(self, book: _Book) -> dict[str, Any]:
        """The Guards sheet: one line per destination guard rule."""
        parts = [p for p in self.parts if p.guards]
        if not parts:
            return {}
        head = (["Job"] if self.flow else []) + GUARD_SHEET_HEAD
        lines: list[list[Any]] = []
        for p in parts:
            for g in p.guards:
                line: list[Any] = [p.job] if self.flow else []
                total = g.get("kind") == "total"
                line += [
                    p.destination,
                    p.table,
                    g.get("guard"),
                    g.get("field") or None,
                    g.get("rule"),
                    g.get("on_fail"),
                    g.get("checked"),
                    g.get("passed"),
                    g.get("failed"),
                    None if total else g.get("clamped"),
                    g.get("held"),
                    g.get("not_checked") or None,
                    g.get("value"),
                    "; ".join(g.get("examples") or []),
                ]
                lines.append(line)
        widths = [_width([h, *(x[i] for x in lines)]) for i, h in enumerate(head)]
        widths[-1] = max(widths[-1], 40)
        ws = book.sheet("Guards", head, widths)
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.styles import Font

        failed_at = head.index("Failed")
        for line in lines:
            if line[failed_at]:
                cells = []
                for i, v in enumerate(line):
                    c = WriteOnlyCell(ws, value=v)
                    if i == failed_at:
                        c.font = Font(bold=True, color="C00000")
                    cells.append(c)
                ws.append(cells)
            else:
                ws.append(line)
        book.finish(ws, len(head), len(lines))
        return {"columns": head, "rows": lines}

    def _rejected(self, book: _Book) -> int:
        parts = [p for p in self.parts if p.rejected_file is not None and p.rejected]
        if not parts:
            return 0
        head = ["Job"] if self.flow else []
        head += ["Destination", "Table", "Action", "Row", "Code", "Reason", "Input"]
        widths = [16 if h != "Input" and h != "Reason" else 50 for h in head]
        ws = book.sheet("Rejected", head, widths)
        rows = 0
        for p in parts:
            assert p.rejected_file is not None
            with p.rejected_file.open(encoding="utf-8", newline="") as fh:
                for r in csv.DictReader(fh):
                    if rows >= book.row_limit:
                        break
                    rest = {
                        k: v
                        for k, v in r.items()
                        if k not in ("action", "table", "row", "code", "reason") and v
                    }
                    line: list[Any] = [p.job] if self.flow else []
                    line += [
                        p.destination,
                        p.table,
                        r.get("action"),
                        r.get("row"),
                        r.get("code"),
                        r.get("reason"),
                        "; ".join(f"{k}={v}" for k, v in rest.items()),
                    ]
                    ws.append(line)
                    rows += 1
        book.finish(ws, len(head), rows)
        return rows


def review_name(name: str, dry_run: bool) -> str:
    """The copy's file name next to the change files."""
    from d365tool.oscompat import safe_name

    return f"{safe_name(name, default='job')} - review{' (dry run)' if dry_run else ''}.xlsx"


def write_job_review(report: dict[str, Any], path: Path, **kw: Any) -> dict[str, Any]:
    """The review workbook of a job run, from its report (`JobReport` as JSON)."""
    return Review(run_of(report), parts_of(report), **kw).write(path)


def write_flow_review(
    flow: dict[str, Any], jobs: list[tuple[str, dict[str, Any]]], path: Path, **kw: Any
) -> dict[str, Any]:
    """One workbook for a flow run: every job task's destinations (task path, job report)."""
    parts: list[Part] = []
    env = ""
    profiles: list[str] = []
    mismatch: list[str] = []
    usage: dict[str, dict[str, Any]] = {}
    inputs: list[str] = []
    for task, rep in jobs:
        parts += parts_of(rep, task)
        inputs += _inputs(rep, task)
        usage.update({f"{task}: {k}": v for k, v in (rep.get("row_usage") or {}).items()})
        mismatch += [f"task {task}: {m}" for m in rep.get("environment_errors") or []]
        env = env or str(rep.get("environment_url") or "")
        if rep.get("profile") and rep["profile"] not in profiles:
            profiles.append(str(rep["profile"]))
    run = Run(
        run_id=flow.get("run_id"),
        name=str(flow.get("flow") or ""),
        kind="flow",
        profile=", ".join(profiles),
        environment_url=env,
        dry_run=bool(flow.get("dry_run")) or all(bool(r.get("dry_run")) for _, r in jobs),
        dry_reason=flow.get("dry_reason")
        or next((r.get("dry_reason") for _, r in jobs if r.get("dry_reason")), None),
        local_only=bool(flow.get("local_only")),
        started_at=flow.get("started_at"),
        environment_errors=mismatch,
        row_usage=usage,
        dry_run_inputs=inputs,
    )
    return Review(run, parts, **kw).write(path)


def load_preview(folder: str | Path | None) -> dict[str, Any] | None:
    """A run folder's `review.json`, when it has a workbook."""
    if not folder:
        return None
    p = Path(folder) / PREVIEW_FILE
    if not p.is_file() or not (Path(folder) / REVIEW_FILE).is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def preview_view(
    preview: dict[str, Any], sheets: int = 8, rows: int = PREVIEW_ROWS
) -> dict[str, Any]:
    """The app's compact preview: the summary, and per sheet its first rows with each
    column's `was -> will be` in one cell (`changed` marks a value that changes)."""
    out_sheets = []
    for sh in (preview.get("sheets") or [])[:sheets]:
        cols: list[str] = list(sh.get("columns") or [])
        head: list[str] = []
        spans: list[tuple[int, int | None]] = []
        i = 0
        while i < len(cols):
            c = cols[i]
            nxt = cols[i + 1] if i + 1 < len(cols) else ""
            if c.endswith(WAS) and nxt.endswith(WILL_BE):
                head.append(c[: -len(WAS)])
                spans.append((i, i + 1))
                i += 2
            else:
                head.append(c)
                spans.append((i, None))
                i += 1
        body = []
        for row, marks in zip(sh.get("rows") or [], sh.get("changed") or [], strict=False):
            cells = []
            for a, b in spans[: len(head)]:
                if b is None:
                    cells.append({"text": row[a] if a < len(row) else ""})
                else:
                    cells.append(
                        {
                            "was": row[a] if a < len(row) else "",
                            "will": row[b] if b < len(row) else "",
                            "changed": b in marks,
                        }
                    )
            body.append(cells)
        out_sheets.append({**sh, "head": head, "body": body[:rows]})
    return {
        **preview,
        "sheets": out_sheets,
        "more_sheets": max(0, len(preview.get("sheets") or []) - sheets),
    }
