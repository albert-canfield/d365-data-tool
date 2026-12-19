"""The revert review workbook and change files.

`revert-review.xlsx` (same style as the run review workbook, `jobs.review`):

- **Summary**: the run reverted, the mode (dry run of the revert, or written), when, then
  one line per table with its environment and what the revert does: restore N updated,
  delete N created, recreate N deleted, and how many records are skipped;
- **one sheet per table**: `action`, `table`, the record id, then for every column the run
  wrote `<column> (is now)` and `<column> (goes back to)` side by side, then `note` (a
  real revert also `result` and `error`). A value that goes back is shaded;
- **Skipped**: records the revert leaves alone, with why (changed since the run, ...);
- **Files**: local files restored or removed, and those left alone;
- **Sent**: what the run sent outside, which can't be recalled.

The change files (`changes/<job> - <destination> - revert.csv`, `(dry run)` for a dry run)
hold the same rows as each table's sheet.
"""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path
from typing import Any

from d365tool.jobs.review import CHANGED_FILL, _Book, _width
from d365tool.oscompat import atomic_output, safe_name
from d365tool.revert.plan import OP_LABELS
from d365tool.write.changes import CHANGES_DIR, DRY_RUN_SUFFIX, cell

WORKBOOK = "revert-review.xlsx"
IS_NOW = " (is now)"
GOES_BACK = " (goes back to)"
SENT_NOTE = "sent: can't be recalled; tell the recipient"
FILE_LABELS = {"restore": "restore its earlier version", "remove": "remove (the run made it)"}


def _when(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return ""


def _fields(step: dict[str, Any]) -> list[str]:
    out: dict[str, None] = {}
    for a in step["actions"]:
        for f in a.get("fields") or []:
            out.setdefault(str(f[0]), None)
    return list(out)


def _key(step: dict[str, Any]) -> str:
    if step["kind"] == "dataverse":
        return step.get("primary_id") or "id"
    return "key"


def step_rows(
    step: dict[str, Any], results: list[dict[str, Any]] | None
) -> tuple[list[str], list[list[Any]], list[set[int]]]:
    """(header, rows, shaded cells per row) of one table's sheet / change file."""
    fields = _fields(step)
    head = ["action", "table", _key(step)]
    for f in fields:
        head += [f + IS_NOW, f + GOES_BACK]
    head.append("note")
    if results is not None:
        head += ["result", "error"]
    rows: list[list[Any]] = []
    shades: list[set[int]] = []
    for k, a in enumerate(step["actions"]):
        by = {str(f[0]): f for f in a.get("fields") or []}
        row: list[Any] = [OP_LABELS[a["op"]], step["entity"], a.get("key") or a["record_id"]]
        shade: set[int] = set()
        for f in fields:
            got = by.get(f)
            now, back = (got[1], got[2]) if got else (None, None)
            row += [cell(now), cell(back)]
            if got and str(now) != str(back):
                shade.add(len(row) - 1)
        notes = [f"was: {a.get('was')}", *(a.get("notes") or [])]
        row.append("; ".join(n for n in notes if n))
        if results is not None:
            res = results[k] if k < len(results) else {}
            row += [res.get("result") or "", res.get("error") or ""]
        rows.append(row)
        shades.append(shade)
    return head, rows, shades


def write_change_files(
    plan: dict[str, Any], folder: Path, results: list[dict[str, Any]] | None
) -> list[str]:
    """One CSV per table with actions; returns their paths."""
    out_dir = folder / CHANGES_DIR
    out: list[str] = []
    taken: set[str] = set()
    suffix = DRY_RUN_SUFFIX if results is None else ""
    for n, step in enumerate(plan["steps"]):
        if not step["actions"]:
            continue
        res = results[n]["results"] if results is not None else None
        head, rows, _ = step_rows(step, res)
        stem = (
            f"{safe_name(step.get('job') or 'job', default='job')} - "
            f"{safe_name(step['label'], default='destination')} - revert"
        )
        base, k = stem, 2
        while stem.lower() in taken:
            stem = f"{base} ({k})"
            k += 1
        taken.add(stem.lower())
        path = out_dir / f"{stem}{suffix}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        with atomic_output(path) as tmp:
            with tmp.open("w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(head)
                w.writerows(rows)
        out.append(str(path))
    return out


def _bold(ws: Any, values: list[Any]) -> list[Any]:
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font

    out = []
    for v in values:
        c = WriteOnlyCell(ws, value=v)
        c.font = Font(bold=True)
        out.append(c)
    return out


def write_workbook(
    plan: dict[str, Any],
    path: Path,
    *,
    dry_run: bool,
    revert_run: int | None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write the workbook; returns its preview (summary lines per table)."""
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import PatternFill
    from openpyxl.utils import get_column_letter

    from d365tool.revert.plan import lines, totals

    book = _Book(1_048_575)
    book.names.taken |= {"skipped", "files", "sent"}
    sheets = [book.names.make(s["entity"]) if s["actions"] else "" for s in plan["steps"]]
    t = totals(plan)
    mode = "Dry run of the revert: nothing was written" if dry_run else "Revert written for real"
    facts = [
        ("Revert of run", f"{plan['run_id']} ({plan['kind']} {plan.get('name') or ''})".strip()),
        ("Revert run", revert_run or ""),
        ("Mode", mode),
        ("Planned", _when(plan.get("created_at"))),
        ("Files restored", t["files_restore"]),
        ("Files removed", t["files_remove"]),
        ("Files left alone", t["files_skipped"]),
        ("Sent (can't be recalled)", t["sent"]),
    ]
    if result is not None:
        for e in result.get("errors") or []:
            facts.append(("ERROR", e))
    head = [
        "Job run",
        "Destination",
        "Table",
        "Environment",
        "Profile",
        "Restore updated",
        "Delete created",
        "Recreate deleted",
        "Skipped",
        "Sheet",
    ]
    rows = []
    for line, sheet in zip(lines(plan), sheets, strict=True):
        c = line["counts"]
        rows.append(
            [
                line["source_run"],
                line["label"],
                line["table"],
                line["url"],
                line["profile"],
                c["restore"],
                c["delete"],
                c["recreate"],
                line["skipped"],
                sheet,
            ]
        )
    ws = book.wb.create_sheet("Summary")
    widths = [_width([h, *(x[i] for x in rows)]) for i, h in enumerate(head)]
    widths[0] = max(widths[0], 24)
    widths[1] = max(widths[1], _width([str(v) for _, v in facts]))
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for k, v in facts:
        ws.append([*_bold(ws, [k]), v])
    ws.append([])
    ws.append(_bold(ws, head))
    for r in rows:
        ws.append(r)

    fill = PatternFill("solid", fgColor=CHANGED_FILL)
    for n, (step, sheet) in enumerate(zip(plan["steps"], sheets, strict=True)):
        if not sheet:
            continue
        res = result["steps"][n]["results"] if result is not None else None
        head2, rows2, shades = step_rows(step, res)
        widths2 = [_width([h, *(x[i] for x in rows2[:50])]) for i, h in enumerate(head2)]
        ws2 = book.sheet(sheet, head2, widths2)
        for row, shade in zip(rows2, shades, strict=True):
            cells = []
            for i, v in enumerate(row):
                c = WriteOnlyCell(ws2, value=v if v != "" else None)
                if i in shade:
                    c.fill = fill
                cells.append(c)
            ws2.append(cells)
        book.finish(ws2, len(head2), len(rows2))

    skipped = [
        [s.get("source_run"), s["label"], s["entity"], x.get("key") or x.get("record_id"),
         x.get("was"), x.get("why"),
         "; ".join(f"{f[0]}: {cell(f[1])} -> {cell(f[2])}" for f in x.get("fields") or [])]
        for s in plan["steps"]
        for x in s["skipped"]
    ]  # fmt: skip
    head3 = ["Job run", "Destination", "Table", "Record", "Was", "Why", "Columns (now -> before)"]
    ws3 = book.sheet("Skipped", head3, [_width([h, *(x[i] for x in skipped[:50])]) for i, h in
                                        enumerate(head3)])  # fmt: skip
    for r in skipped:
        ws3.append([cell(v) for v in r])
    book.finish(ws3, len(head3), len(skipped))

    files = [
        [f.get("source_run"), f.get("label"), f["path"], FILE_LABELS[f["op"]], ""]
        for f in plan["files"]
    ]
    if result is not None:
        for row, r in zip(files, result.get("files") or [], strict=False):
            row[4] = r.get("result") if not r.get("error") else f"{r['result']}: {r['error']}"
    files += [
        [f.get("source_run"), f.get("label"), f["path"], "leave alone", f["why"]]
        for f in plan["files_skipped"]
    ]
    head4 = ["Job run", "Destination", "File", "Action", "Result" if result else "Note"]
    ws4 = book.sheet("Files", head4, [_width([h, *(x[i] for x in files)]) for i, h in
                                      enumerate(head4)])  # fmt: skip
    for r in files:
        ws4.append(r)
    book.finish(ws4, len(head4), len(files))

    sent = [
        [s.get("source_run"), s.get("label"), s.get("kind"), s.get("target"), s.get("what"),
         _when(s.get("at")), SENT_NOTE]
        for s in plan["sent"]
    ]  # fmt: skip
    head5 = ["Job run", "Destination", "Kind", "Where", "What", "When", "Note"]
    ws5 = book.sheet("Sent", head5, [_width([h, *(x[i] for x in sent)]) for i, h in
                                     enumerate(head5)])  # fmt: skip
    for r in sent:
        ws5.append(r)
    book.finish(ws5, len(head5), len(sent))

    with atomic_output(path) as tmp:
        book.wb.save(str(tmp))
    return {"file": path.name, "sheets": [s for s in sheets if s], "rows": rows, "facts": facts}
