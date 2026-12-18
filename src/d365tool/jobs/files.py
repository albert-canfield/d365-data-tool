"""File sources (CSV, Excel, Parquet, JSON, XML) and file destinations (CSV, Excel,
Parquet, XML; overwrite or append). A source's `files:` glob reads many files into one table
with a `_file` column. Files may sit in a remote store (`connectors.storage`) and in a zip
or gzip archive: they are downloaded / unpacked to a temporary folder and read from there,
and written there and packed / uploaded afterwards."""

from __future__ import annotations

import csv
import glob
import os
import posixpath
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from d365tool.jobs.models import CsvSource, JsonSource, ParquetSource, XlsxSource, XmlSource
from d365tool.oscompat import atomic_output, safe_name, user_path

FILE_COLUMN = "_file"
FileSource = CsvSource | XlsxSource | ParquetSource | JsonSource | XmlSource
FILE_SOURCES = (CsvSource, XlsxSource, ParquetSource, JsonSource, XmlSource)
QUOTING = {
    "minimal": csv.QUOTE_MINIMAL,
    "all": csv.QUOTE_ALL,
    "nonnumeric": csv.QUOTE_NONNUMERIC,
    "none": csv.QUOTE_NONE,
}


class FileError(ValueError):
    pass


def expand_files(pattern: str, base: Path) -> list[Path]:
    """Files matching a glob (relative patterns resolve against `base`), sorted."""
    full = user_path(pattern, base)
    return sorted(Path(p) for p in glob.glob(str(full), recursive=True) if Path(p).is_file())


def _read_one(src: FileSource, path: Path) -> tuple[list[str], list[dict[str, Any]]]:
    if isinstance(src, CsvSource):
        return read_csv_source(src, path)
    if isinstance(src, XlsxSource):
        return read_xlsx_source(src, path)
    if isinstance(src, ParquetSource):
        from d365tool.connectors.parquet import ParquetError, read_parquet

        try:
            return read_parquet(path, src.columns or None)
        except ParquetError as e:
            raise FileError(str(e)) from None
    if isinstance(src, XmlSource):
        from d365tool.connectors.xmlfile import XmlFileError, read_xml

        try:
            return read_xml(
                path,
                records_path=src.records,
                namespaces=src.namespaces,
                separator=src.separator,
                columns=src.columns,
                encoding=src.encoding,
            )
        except XmlFileError as e:
            raise FileError(str(e)) from None
    from d365tool.connectors import jsonpath
    from d365tool.connectors.jsonfile import JsonFileError, read_json_records

    try:
        recs = read_json_records(path, lines=src.lines, records=src.records, encoding=src.encoding)
    except (JsonFileError, jsonpath.PathError) as e:
        raise FileError(str(e)) from None
    return jsonpath.table(
        recs, flat=src.flatten, sep=src.separator, max_depth=src.max_depth, columns=src.columns
    )


_INT = re.compile(r"^-?(0|[1-9]\d*)$")
_REAL = re.compile(r"^-?(0|[1-9]\d*)\.\d+$")
_TRUE = {"true", "1", "-1", "yes", "y", "t"}
_FALSE = {"false", "0", "no", "n", "f"}


def _convert(v: Any, typ: str) -> Any:
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if typ == "text":
        return v if isinstance(v, str) else str(v)
    t = v.strip() if isinstance(v, str) else v
    if typ == "integer":
        f = float(t)
        if not f.is_integer():
            raise ValueError("not a whole number")
        return int(f)
    if typ in ("real", "decimal"):
        return float(t)
    if typ == "boolean":
        if isinstance(t, bool | int | float):
            return int(bool(t))
        low = str(t).lower()
        if low in _TRUE | _FALSE:
            return int(low in _TRUE)
        raise ValueError("not true / false")
    if isinstance(t, datetime | date):
        d = t
    else:
        d = datetime.fromisoformat(str(t))
    if typ == "date":
        return (d.date() if isinstance(d, datetime) else d).isoformat()
    return d.isoformat(sep=" ") if isinstance(d, datetime) else d.isoformat()


def _inferred(values: list[Any]) -> str | None:
    """'integer' / 'real' when every non-empty value is a plain number (no leading zeros)."""
    kind = None
    for v in values:
        if v is None or (isinstance(v, str) and not v.strip()):
            continue
        if isinstance(v, bool) or not isinstance(v, str | int | float):
            return None
        if isinstance(v, int | float):
            k = "integer" if isinstance(v, int) else "real"
        elif _INT.match(v.strip()):
            k = "integer"
        elif _REAL.match(v.strip()):
            k = "real"
        else:
            return None
        kind = "real" if "real" in (kind, k) else k
    return kind


def apply_types(src: Any, cols: list[str], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert values per the source's `types:` and `infer_types:` (CSV and Excel)."""
    declared = getattr(src, "types", None) or {}
    infer = getattr(src, "infer_types", False)
    if not declared and not infer:
        return rows
    by_low = {k.lower(): v for k, v in declared.items()}
    missing = [k for k in declared if k.lower() not in {c.lower() for c in cols}]
    if missing:
        raise FileError(f"types: no column {', '.join(missing)} in the file")
    plan: dict[str, str] = {}
    for c in cols:
        typ = by_low.get(c.lower())
        if typ is None and infer and c != FILE_COLUMN:
            typ = _inferred([r.get(c) for r in rows])
        if typ:
            plan[c] = typ
    for i, r in enumerate(rows, start=1):
        for c, typ in plan.items():
            try:
                r[c] = _convert(r.get(c), typ)
            except (ValueError, TypeError) as e:
                raise FileError(f"row {i}, column {c}: {r.get(c)!r} is not {typ} ({e})") from None
    return rows


def needs_staging(src: Any) -> bool:
    """Whether a file source or destination is remote or (un)packed on the way."""
    from d365tool.connectors.archive import compression_of
    from d365tool.connectors.storage import is_remote

    where = getattr(src, "path", None) or getattr(src, "files", None) or ""
    if getattr(src, "connection", None) or is_remote(where):
        return True
    if getattr(src, "compression", None) not in (None, "none"):
        return True
    return compression_of(where, None) is not None


def read_file_source(
    src: FileSource,
    resolve: Callable[[str], Path],
    base: Path,
    *,
    storage: Any = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Read a file source: its `path`, or every file its `files` glob matches; values are
    converted per `types:` / `infer_types:`. Remote and archived files are staged in a
    temporary folder (`storage` is the run's `StorageContext`)."""
    if needs_staging(src):
        with tempfile.TemporaryDirectory(prefix="d365-src-", ignore_cleanup_errors=True) as tmp:
            items, multi = _stage(src, resolve, base, storage, Path(tmp))
            cols, rows = _read_items(src, items, multi)
    else:
        cols, rows = _read_files(src, resolve, base)
    return cols, apply_types(src, cols, rows)


def _storage(storage: Any, base: Path) -> Any:
    from d365tool.connectors.storage import StorageContext

    return storage if storage is not None else StorageContext(base_dir=base)


def _stage(
    src: FileSource, resolve: Callable[[str], Path], base: Path, storage: Any, tmp: Path
) -> tuple[list[tuple[str, Path]], bool]:
    """Local copies of the source's files, unpacked: ([(name, path)], several files?)."""
    from d365tool.connectors.archive import ArchiveError, compression_of, extract
    from d365tool.connectors.storage import StorageError, open_location

    where = src.path or src.files or ""
    got: list[tuple[str, Path]] = []
    try:
        fs, rpath = open_location(where, src.connection, _storage(storage, base))
        if fs.scheme == "file":
            if src.path:
                found = [str(resolve(src.path))]
            else:
                found = [str(p) for p in expand_files(rpath, base)]
        else:
            found = fs.glob(rpath) if src.files else [rpath]
        if src.files and not found:
            raise FileError(f"no files match '{src.files}'")
        for i, f in enumerate(found):
            name = posixpath.basename(f.replace("\\", "/"))
            if fs.scheme == "file":
                local = Path(f)
                if not local.exists():
                    raise FileError(f"{local}: no such file")
            else:
                local = tmp / str(i) / safe_name(name, default="file", max_len=120)
                fs.download(f, local)
            got.append((name, local))
    except StorageError as e:
        raise FileError(str(e)) from None
    items: list[tuple[str, Path]] = []
    for i, (name, local) in enumerate(got):
        comp = compression_of(name, src.compression)
        if comp is None:
            items.append((name, local))
            continue
        try:
            inner = extract(local, comp, tmp / f"x{i}", src.member)
        except ArchiveError as e:
            raise FileError(str(e)) from None
        if not inner:
            raise FileError(f"{name}: no file in the archive matches '{src.member or '*'}'")
        if src.path and len(inner) > 1:
            names = ", ".join(n for n, _ in inner[:5])
            raise FileError(f"{name} holds {len(inner)} files ({names}); set `member:`")
        items += inner
    return items, bool(src.files)


def _read_files(
    src: FileSource, resolve: Callable[[str], Path], base: Path
) -> tuple[list[str], list[dict[str, Any]]]:
    if src.path:
        return _read_one(src, resolve(src.path))
    assert src.files is not None
    paths = expand_files(src.files, base)
    if not paths:
        raise FileError(f"no files match '{src.files}'")
    return _read_items(src, [(p.name, p) for p in paths], True)


def _read_items(
    src: FileSource, items: list[tuple[str, Path]], multi: bool
) -> tuple[list[str], list[dict[str, Any]]]:
    if not multi:
        return _read_one(src, items[0][1])
    cols: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    for fname, p in items:
        c, r = _read_one(src, p)
        for col in c:
            cols.setdefault(col.lower(), col)
        for row in r:
            row = {k.lower(): v for k, v in row.items()}
            row[FILE_COLUMN] = fname
            rows.append(row)
    names = [*cols.values(), FILE_COLUMN] if FILE_COLUMN not in cols else list(cols.values())
    return names, [{n: r.get(n.lower(), r.get(n)) for n in names} for r in rows]


@dataclass
class FileBatch:
    """Rows read from one file of a source: `item` is the file's position in the source's
    file list (after unpacking archives), `offset` how many of its rows have been read up
    to and including this batch."""

    columns: list[str]
    rows: list[dict[str, Any]]
    item: int
    offset: int
    items: list[str]
    # Things worth reporting about the file, e.g. rows with more values than the header.
    warnings: list[str] = field(default_factory=list)


def iter_file_source(
    src: FileSource,
    resolve: Callable[[str], Path],
    base: Path,
    *,
    storage: Any = None,
    size: int = 5000,
    start: tuple[int, int] = (0, 0),
) -> Iterator[FileBatch]:
    """Read a file source in batches of at most `size` rows, one file after the other;
    memory holds one batch (see `_iter_one` for the formats that can't be streamed).
    Remote and archived files are staged in a temporary folder first. `start` (item,
    rows) skips what an earlier attempt already read. Declared `types:` are applied here;
    `infer_types` needs every value, so the caller applies it afterwards (`infer_kind`)."""
    if needs_staging(src):
        with tempfile.TemporaryDirectory(prefix="d365-src-", ignore_cleanup_errors=True) as tmp:
            items, multi = _stage(src, resolve, base, storage, Path(tmp))
            yield from _iter_items(src, items, multi, size, start)
        return
    if src.path:
        items, multi = [(Path(src.path).name, resolve(src.path))], False
    else:
        assert src.files is not None
        paths = expand_files(src.files, base)
        if not paths:
            raise FileError(f"no files match '{src.files}'")
        items, multi = [(p.name, p) for p in paths], True
    yield from _iter_items(src, items, multi, size, start)


def _iter_items(
    src: FileSource,
    items: list[tuple[str, Path]],
    multi: bool,
    size: int,
    start: tuple[int, int],
) -> Iterator[FileBatch]:
    names = [n for n, _ in items]
    canon: dict[str, str] = {}
    declared = {k.lower(): v for k, v in (getattr(src, "types", None) or {}).items()}
    row_no = 0
    for i, (fname, path) in enumerate(items):
        if i < start[0]:
            continue
        skip = start[1] if i == start[0] else 0
        done = 0
        notes: list[str] = []
        for cols, rows in _iter_one(src, path, size, notes):
            if multi:
                for c in cols:
                    canon.setdefault(c.lower(), c)
                cols = [canon[c.lower()] for c in cols]
                if FILE_COLUMN.lower() not in {c.lower() for c in cols}:
                    cols = [*cols, FILE_COLUMN]
                rows = [
                    {**{canon.get(k.lower(), k): v for k, v in r.items()}, FILE_COLUMN: fname}
                    for r in rows
                ]
            if skip:
                drop = min(skip, len(rows))
                rows = rows[drop:]
                skip -= drop
                done += drop
                row_no += drop
            if declared:
                _convert_rows(cols, rows, declared, row_no)
            done += len(rows)
            row_no += len(rows)
            if rows or not done or notes:
                yield FileBatch(cols, rows, i, done, names, list(notes))
                notes.clear()


def _convert_rows(
    cols: list[str], rows: list[dict[str, Any]], declared: dict[str, str], before: int
) -> None:
    plan = {c: declared[c.lower()] for c in cols if c.lower() in declared}
    for n, r in enumerate(rows, start=before + 1):
        for c, typ in plan.items():
            try:
                r[c] = _convert(r.get(c), typ)
            except (ValueError, TypeError) as e:
                raise FileError(f"row {n}, column {c}: {r.get(c)!r} is not {typ} ({e})") from None


def missing_types(src: Any, cols: list[str]) -> list[str]:
    """Columns named in `types:` that the source doesn't have."""
    have = {c.lower() for c in cols}
    return [k for k in (getattr(src, "types", None) or {}) if k.lower() not in have]


def infer_kind(values: Iterable[Any], kind: str | None = None) -> str | None | bool:
    """`_inferred` over values arriving in batches: feed each batch with the previous
    answer; 'integer' / 'real' so far, None when nothing but empty values so far, False
    once a value rules numbers out."""
    for v in values:
        if v is None or (isinstance(v, str) and not v.strip()):
            continue
        if isinstance(v, bool) or not isinstance(v, str | int | float):
            return False
        if isinstance(v, int | float):
            k = "integer" if isinstance(v, int) else "real"
        elif _INT.match(v.strip()):
            k = "integer"
        elif _REAL.match(v.strip()):
            k = "real"
        else:
            return False
        kind = "real" if "real" in (kind, k) else k
    return kind


def _iter_one(
    src: FileSource, path: Path, size: int, notes: list[str] | None = None
) -> Iterator[tuple[list[str], list[dict[str, Any]]]]:
    """One file as (columns, rows) batches; at least one batch. CSV, Excel, Parquet,
    JSON (Lines, or a document with or without a `records` path) and XML are streamed.
    Only a JSON path with a negative index, or an XML path with positions or functions
    (`item[1]`, `last()`), makes the whole document be parsed (memory grows with it)."""
    if isinstance(src, CsvSource):
        yield from iter_csv_source(src, path, size, notes)
    elif isinstance(src, XlsxSource):
        yield from iter_xlsx_source(src, path, size)
    elif isinstance(src, ParquetSource):
        from d365tool.connectors.parquet import ParquetError, iter_parquet

        try:
            yield from iter_parquet(path, src.columns or None, size)
        except ParquetError as e:
            raise FileError(str(e)) from None
    elif isinstance(src, XmlSource):
        from d365tool.connectors.xmlfile import XmlFileError, iter_xml

        try:
            yield from iter_xml(
                path,
                records_path=src.records,
                namespaces=src.namespaces,
                separator=src.separator,
                columns=src.columns,
                encoding=src.encoding,
                size=size,
            )
        except XmlFileError as e:
            raise FileError(str(e)) from None
    else:
        from d365tool.connectors import jsonpath
        from d365tool.connectors.jsonfile import JsonFileError, iter_json_records

        try:
            first = True
            for recs in iter_json_records(
                path, lines=src.lines, records=src.records, encoding=src.encoding, size=size
            ):
                if not recs and not first:
                    continue
                first = False
                yield jsonpath.table(
                    recs,
                    flat=src.flatten,
                    sep=src.separator,
                    max_depth=src.max_depth,
                    columns=src.columns,
                )
        except (JsonFileError, jsonpath.PathError) as e:
            raise FileError(str(e)) from None


def iter_csv_source(
    src: CsvSource, path: Path, size: int = 5000, notes: list[str] | None = None
) -> Iterator[tuple[list[str], list[dict[str, Any]]]]:
    """`read_csv_source` in batches (one batch in memory); at least one batch.

    A file that starts with a UTF-16 or UTF-32 byte order mark is read in that encoding
    when the source says UTF-8 (the default). Rows with more values than the header keep
    the first ones; `notes` gets a line saying how many and where. Malformed CSV (a
    quoted value never closed, a field over FIELD_LIMIT) fails naming the file and line."""
    if not path.exists():
        raise FileError(f"{path}: no such file")
    _raise_field_limit()
    quoting = csv.QUOTE_MINIMAL if src.quote else csv.QUOTE_NONE
    kw: dict[str, Any] = {"delimiter": src.delimiter, "quoting": quoting}
    if src.quote:
        kw["quotechar"] = src.quote
    enc = _sniff_encoding(path, _encoding(src.encoding))
    line = 0
    try:
        if not src.header:
            width = len(src.columns)
            if not src.columns:
                with path.open(newline="", encoding=enc) as fh:
                    lines = csv.reader(fh, **kw)
                    for n, r in enumerate(lines):
                        line = lines.line_num
                        if n >= src.skip_rows:
                            width = max(width, len(r))
        with path.open(newline="", encoding=enc) as fh:
            reader = csv.reader(fh, **kw)
            for _ in range(src.skip_rows):
                if next(reader, None) is None:
                    break
            line = reader.line_num
            if src.header:
                first = next(reader, None)
                if first is None:
                    yield list(src.columns), []
                    return
                cols = [c.strip() for c in first]
            else:
                cols = list(src.columns) or [f"column{i + 1}" for i in range(width)]
            if src.columns:
                missing = [c for c in src.columns if c.lower() not in {x.lower() for x in cols}]
                if missing:
                    raise FileError(f"{path}: expected column(s) missing: {', '.join(missing)}")
            lowered = [c.lower() for c in cols]
            dupes = sorted({c for c in cols if lowered.count(c.lower()) > 1})
            if dupes:
                raise FileError(f"{path}: duplicate column names: {', '.join(dupes)}")
            rows: list[dict[str, Any]] = []
            sent = False
            longer, first_longer = 0, 0
            last: list[str] | None = None
            start = last_start = reader.line_num + 1
            for raw in reader:
                line, last, last_start = reader.line_num, raw, start
                if len(raw) > len(cols) and any(v.strip() for v in raw[len(cols) :]):
                    longer += 1
                    first_longer = first_longer or start
                start = line + 1
                if src.skip_empty_rows and all(v.strip() == "" for v in raw):
                    continue
                vals: list[Any] = list(raw[: len(cols)]) + [None] * (len(cols) - len(raw))
                if src.trim:
                    vals = [v.strip() if isinstance(v, str) else v for v in vals]
                if src.empty_as_null:
                    vals = [None if isinstance(v, str) and v.strip() == "" else v for v in vals]
                rows.append(dict(zip(cols, vals, strict=True)))
                if len(rows) >= size:
                    yield cols, rows
                    rows, sent = [], True
            if src.quote and last and _unclosed(path, enc, src.quote, last):
                raise FileError(
                    f"{path}: line {last_start}: a quoted value is never closed (it runs to the "
                    f"end of the file); check the {src.quote} characters on that line"
                )
            if longer and notes is not None:
                notes.append(
                    f"{path.name}: {longer} row(s) have more values than the {len(cols)} "
                    f"columns of the header (first on line {first_longer}); the extra values "
                    "were left out"
                )
            if rows or not sent or longer:
                yield cols, rows
    except UnicodeDecodeError as e:
        raise FileError(
            f"{path}: line {line + 1}: not valid {src.encoding} ({e.reason}); set `encoding:`"
        ) from None
    except csv.Error as e:
        raise FileError(f"{path}: line {line + 1}: {e}") from None


# The csv module's default (128 KiB per value) is below what a notes or document column
# holds; values larger than this still fail, naming the line.
FIELD_LIMIT = 64 * 1024 * 1024


def _raise_field_limit() -> None:
    if csv.field_size_limit() < FIELD_LIMIT:
        csv.field_size_limit(FIELD_LIMIT)


_BOMS = (
    (b"\xff\xfe\x00\x00", "utf-32"),
    (b"\x00\x00\xfe\xff", "utf-32"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)


def _sniff_encoding(path: Path, enc: str) -> str:
    """`enc`, or UTF-16 / UTF-32 when the file starts with their byte order mark and `enc`
    is UTF-8 (a file saved as "Unicode" by Excel or Notepad)."""
    if enc.lower() not in ("utf-8", "utf-8-sig"):
        return enc
    try:
        with path.open("rb") as fh:
            head = fh.read(4)
    except OSError:
        return enc
    for bom, name in _BOMS:
        if head.startswith(bom):
            return name
    return enc


def _unclosed(path: Path, enc: str, quote: str, last: list[str]) -> bool:
    """Whether the file ended inside a quoted value: its last value spans lines and the
    file does not end with the quote character."""
    if not any("\n" in v or "\r" in v for v in last):
        return False
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            fh.seek(max(0, size - 64) & ~3)
            tail = fh.read().decode(enc.replace("-sig", ""), errors="ignore")
    except (OSError, LookupError):
        return False
    return not tail.rstrip().endswith(quote)


def iter_xlsx_source(
    src: XlsxSource, path: Path, size: int = 5000
) -> Iterator[tuple[list[str], list[dict[str, Any]]]]:
    """`read_xlsx_source` in batches, from openpyxl's read-only (streaming) mode. Merged
    cells read as their top-left value then empty cells (as Excel stores them)."""
    from zipfile import BadZipFile

    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    if not path.exists():
        raise FileError(f"{path}: no such file")
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except (BadZipFile, InvalidFileException, KeyError, ValueError, OSError) as e:
        raise FileError(f"{path}: not a readable Excel workbook (.xlsx): {e}") from None
    row_no = src.header_row
    try:
        if isinstance(src.sheet, int):
            if not 1 <= src.sheet <= len(wb.sheetnames):
                n = len(wb.sheetnames)
                raise FileError(f"{path}: no sheet number {src.sheet} ({n} sheets)")
            ws = wb.worksheets[src.sheet - 1]
        elif src.sheet:
            if src.sheet not in wb.sheetnames:
                raise FileError(f"{path}: no sheet '{src.sheet}'")
            ws = wb[src.sheet]
        else:
            if not wb.worksheets:
                raise FileError(f"{path}: the workbook has no worksheets")
            ws = wb.worksheets[0]
        it = ws.iter_rows(min_row=src.header_row, values_only=True)
        header = next(it, None)
        if header is None:
            yield list(src.columns), []
            return
        cols = [str(c).strip() if c is not None else "" for c in header]
        while cols and cols[-1] == "":
            cols.pop()
        cols = [c or f"column{i + 1}" for i, c in enumerate(cols)]
        lowered = [c.lower() for c in cols]
        dupes = sorted({c for c in cols if lowered.count(c.lower()) > 1})
        if dupes:
            raise FileError(
                f"{path}: sheet '{ws.title}' row {src.header_row}: duplicate column names: "
                + ", ".join(dupes)
            )
        rows: list[dict[str, Any]] = []
        sent = False
        for values in it:
            row_no += 1
            vals = list(values[: len(cols)])
            if all(v is None or (isinstance(v, str) and v.strip() == "") for v in vals):
                continue
            vals += [None] * (len(cols) - len(vals))
            rows.append({c: _xl_in(v) for c, v in zip(cols, vals, strict=True)})
            if len(rows) >= size:
                yield cols, rows
                rows, sent = [], True
        if rows or not sent:
            yield cols, rows
    except (BadZipFile, KeyError, ValueError, OSError) as e:
        raise FileError(f"{path}: row {row_no}: can't read the workbook: {e}") from None
    finally:
        wb.close()


def _encoding(enc: str) -> str:
    return "utf-8-sig" if enc.lower().replace("_", "-") in ("utf-8", "utf8") else enc


def read_csv_source(src: CsvSource, path: Path) -> tuple[list[str], list[dict[str, Any]]]:
    """The whole file (for previews and small lists; jobs stream `iter_csv_source`)."""
    cols: list[str] = []
    rows: list[dict[str, Any]] = []
    for got, batch in iter_csv_source(src, path):
        cols = got
        rows.extend(batch)
    return cols, rows


def read_xlsx_source(src: XlsxSource, path: Path) -> tuple[list[str], list[dict[str, Any]]]:
    cols: list[str] = []
    rows: list[dict[str, Any]] = []
    for got, batch in iter_xlsx_source(src, path):
        cols = got
        rows.extend(batch)
    return cols, rows


def _xl_in(v: Any) -> Any:
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def write_csv(
    path: Path,
    columns: list[str],
    rows: list[list[Any]],
    *,
    mode: str,
    header: bool,
    delimiter: str,
    encoding: str,
    quoting: str = "minimal",
) -> list[str]:
    """Write or append rows; returns warnings. Appending follows the existing header."""
    return write_csv_batches(
        path,
        columns,
        [rows],
        mode=mode,
        header=header,
        delimiter=delimiter,
        encoding=encoding,
        quoting=quoting,
    )


def write_csv_batches(
    path: Path,
    columns: list[str],
    batches: Iterable[Sequence[Sequence[Any]]],
    *,
    mode: str,
    header: bool,
    delimiter: str,
    encoding: str,
    quoting: str = "minimal",
) -> list[str]:
    """`write_csv` for rows arriving in batches (one batch in memory at a time)."""
    warnings: list[str] = []
    qkw: dict[str, Any] = {"quoting": QUOTING[quoting]}
    if quoting == "none":
        qkw["escapechar"] = "\\"
    path.parent.mkdir(parents=True, exist_ok=True)
    enc = _encoding(encoding)
    if mode == "append" and path.exists() and path.stat().st_size > 0:
        with path.open(newline="", encoding=enc) as fh:
            existing = next(csv.reader(fh, delimiter=delimiter), [])
        if header and existing:
            pos = {c.lower(): i for i, c in enumerate(columns)}
            dropped = [c for c in columns if c.lower() not in {e.lower() for e in existing}]
            if dropped:
                warnings.append(
                    f"{path.name}: columns not in the file's header, left out: {', '.join(dropped)}"
                )
            order = [pos.get(e.lower()) for e in existing]
            batches = (
                [[r[i] if i is not None else None for i in order] for r in rows] for rows in batches
            )
        # Appending must not write a second BOM.
        with path.open("a", newline="", encoding=encoding if enc != "utf-8-sig" else "utf-8") as fh:
            w = csv.writer(fh, delimiter=delimiter, **qkw)
            for rows in batches:
                w.writerows([[_csv_cell(v) for v in r] for r in rows])
        return warnings
    with path.open("w", newline="", encoding=enc) as fh:
        w = csv.writer(fh, delimiter=delimiter, **qkw)
        if header:
            w.writerow(columns)
        for rows in batches:
            w.writerows([[_csv_cell(v) for v in r] for r in rows])
    return warnings


def _csv_cell(v: Any) -> Any:
    return "" if v is None else v


def write_xlsx(
    path: Path,
    sheet: str | None,
    columns: list[str],
    rows: list[list[Any]],
    *,
    mode: str,
    header: bool,
) -> list[str]:
    """Write or append rows to a sheet; appending keeps the sheet's header and order."""
    return write_xlsx_batches(path, sheet, columns, [rows], mode=mode, header=header)


def write_xlsx_batches(
    path: Path,
    sheet: str | None,
    columns: list[str],
    batches: Iterable[Sequence[Sequence[Any]]],
    *,
    mode: str,
    header: bool,
) -> list[str]:
    """`write_xlsx` for rows arriving in batches. A new file is written in openpyxl's
    write-only mode (one batch in memory at a time); appending loads the existing workbook,
    so it holds that file in memory."""
    from openpyxl import Workbook, load_workbook

    warnings: list[str] = []
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode == "append" and path.exists():
        wb = load_workbook(path)
        if sheet and sheet in wb.sheetnames:
            ws = wb[sheet]
        elif sheet:
            ws = wb.create_sheet(sheet)
        else:
            ws = wb.active
        existing = [c.value for c in ws[1]] if ws.max_row >= 1 else []
        while existing and existing[-1] is None:
            existing.pop()
        empty = not existing and ws.max_row <= 1
        if empty:
            if header:
                for i, c in enumerate(columns, start=1):
                    ws.cell(row=1, column=i, value=c)
            start = 2 if header else 1
            ordered: Iterable[Sequence[Any]] = (r for rows in batches for r in rows)
        elif header:
            names = [str(e) if e is not None else "" for e in existing]
            low = [n.lower() for n in names]
            for c in columns:
                if c.lower() not in low:
                    names.append(c)
                    low.append(c.lower())
                    ws.cell(row=1, column=len(names), value=c)
                    warnings.append(f"{path.name}: added column '{c}' to the header")
            pos = {c.lower(): i for i, c in enumerate(columns)}
            idx = [pos.get(n) for n in low]
            ordered = (
                [r[i] if i is not None else None for i in idx] for rows in batches for r in rows
            )
            start = _last_row(ws) + 1
        else:
            ordered = (r for rows in batches for r in rows)
            start = _last_row(ws) + 1
        for offset, r in enumerate(ordered):
            for j, v in enumerate(r, start=1):
                ws.cell(row=start + offset, column=j, value=v)
        wb.save(path)
        return warnings
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(sheet or "Sheet1")
    if header:
        ws.append(columns)
    for rows in batches:
        for r in rows:
            ws.append(list(r))
    wb.save(path)
    return warnings


def _last_row(ws: Any) -> int:
    """Last row with any value (max_row counts formatted but empty rows)."""
    for r in range(ws.max_row, 0, -1):
        if any(c.value is not None for c in ws[r]):
            return r
    return 0


@contextmanager
def file_target(
    d: Any,
    resolve: Callable[[str], Path],
    base: Path,
    storage: Any = None,
    *,
    append: bool = False,
) -> Iterator[Path]:
    """A local path to write a file destination to. Remote and archived targets are
    written to a temporary file, then packed and uploaded when the block succeeds; an
    append to a remote file downloads it first.

    A local file is written to a temporary file next to it that replaces it when the block
    succeeds, so a failed or killed run leaves the earlier file whole (never a truncated
    one). An append works on a copy of the file the same way: a crash between batches
    leaves the file as it was before the run, and the next run appends everything again."""
    from d365tool.connectors.archive import compress, compression_of
    from d365tool.connectors.storage import StorageError, open_location

    if not needs_staging(d):
        with atomic_output(resolve(d.path), copy_existing=append) as tmp:
            yield tmp
        return
    comp = compression_of(d.path, d.compression)
    if append and comp:
        raise FileError(f"{d.path}: can't append to a {comp} archive; use mode: overwrite")
    try:
        fs, rpath = open_location(d.path, d.connection, _storage(storage, base))
    except StorageError as e:
        raise FileError(str(e)) from None
    with tempfile.TemporaryDirectory(prefix="d365-dest-", ignore_cleanup_errors=True) as tmp:
        name = member_name(d)
        local = Path(tmp) / "w" / safe_name(name, default="file", max_len=120)
        local.parent.mkdir(parents=True)
        try:
            if append and fs.scheme != "file" and fs.exists(rpath):
                fs.download(rpath, local)
            elif append and fs.scheme == "file" and resolve(d.path).exists():
                shutil.copyfile(resolve(d.path), local)
        except StorageError as e:
            raise FileError(str(e)) from None
        yield local
        out = compress(local, comp, Path(tmp) / "packed" / "out", name) if comp else local
        try:
            if fs.scheme == "file":
                with atomic_output(resolve(d.path)) as part:
                    shutil.copyfile(out, part)
            else:
                fs.upload(out, rpath)
        except StorageError as e:
            raise FileError(str(e)) from None


def member_name(d: Any) -> str:
    """The file name a destination writes (inside its archive, when packed): `member`,
    else the path without .zip / .gz, given the type's extension when it has none."""
    from d365tool.connectors.archive import compression_of, inner_name

    if d.member:
        return str(d.member)
    name = inner_name(d.path, compression_of(d.path, d.compression))
    return name if Path(name).suffix else f"{name}.{d.type}"


def target_label(d: Any, resolve: Callable[[str], Path]) -> str:
    """Where a file destination writes, for logs and reports."""
    from d365tool.connectors.storage import is_remote

    if getattr(d, "connection", None):
        return f"{d.connection}:{d.path}"
    return d.path if is_remote(d.path) else str(resolve(d.path))


@dataclass(frozen=True)
class DryRunInput:
    """A dry-run copy (`dry_run_copy`) an earlier task of a flow dry run made of a file: a
    later job task's source of that file reads `copy` instead (`RunOptions.dry_run_inputs`)."""

    copy: str
    task: str


def path_key(path: str | Path) -> str:
    """A local file's absolute path, normalised so that two spellings of one file match."""
    return os.path.normcase(str(Path(path).expanduser().resolve()))
