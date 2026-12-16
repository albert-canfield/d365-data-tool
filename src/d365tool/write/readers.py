"""Read input rows from CSV or Excel."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from d365tool.write.logs import ERROR_COLUMNS


class InputError(ValueError):
    pass


def read_rows(path: Path) -> tuple[list[str], list[dict[str, Any]]]:
    """(columns, rows). The error columns of a rejected.csv are dropped so it can be re-run."""
    suffix = path.suffix.lower()
    if not path.exists():
        raise InputError(f"{path}: no such file")
    if suffix == ".csv":
        cols, rows = _read_csv(path)
    elif suffix in (".xlsx", ".xlsm"):
        cols, rows = _read_xlsx(path)
    else:
        raise InputError(f"{path}: expected a .csv or .xlsx file")
    if not cols:
        raise InputError(f"{path}: no header row")
    dupes = {c for c in cols if [x.lower() for x in cols].count(c.lower()) > 1}
    if dupes:
        raise InputError(f"{path}: duplicate column names: {', '.join(sorted(dupes))}")
    drop = [c for c in cols if c in ERROR_COLUMNS]
    if drop:
        cols = [c for c in cols if c not in drop]
        for r in rows:
            for c in drop:
                r.pop(c, None)
    return cols, rows


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, Any]]]:
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        cols = [c.strip() for c in reader.fieldnames or []]
        rows = []
        for raw in reader:
            values = list(raw.values())
            if all(v is None or str(v).strip() == "" for v in values):
                continue
            rows.append({c: v for c, v in zip(cols, values, strict=False)})
    return cols, rows


def _read_xlsx(path: Path) -> tuple[list[str], list[dict[str, Any]]]:
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        header = next(it, None)
        if header is None:
            return [], []
        cols = [str(c).strip() if c is not None else "" for c in header]
        while cols and cols[-1] == "":
            cols.pop()
        if "" in cols:
            raise InputError(f"{path}: blank column header at position {cols.index('') + 1}")
        rows = []
        for values in it:
            vals = list(values[: len(cols)])
            if all(v is None or (isinstance(v, str) and v.strip() == "") for v in vals):
                continue
            vals += [None] * (len(cols) - len(vals))
            rows.append(dict(zip(cols, vals, strict=True)))
        return cols, rows
    finally:
        wb.close()
