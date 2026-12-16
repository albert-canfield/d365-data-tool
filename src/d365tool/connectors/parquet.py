"""Parquet sources and destinations (needs the optional `parquet` extra, pyarrow)."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

from d365tool.oscompat import replace_file


class ParquetError(ValueError):
    pass


def _pa() -> Any:
    try:
        import pyarrow
        import pyarrow.parquet  # noqa: F401
    except ImportError:
        raise ParquetError(
            "Parquet needs pyarrow: install the 'parquet' extra (pip install "
            "'d365-data-tool[parquet]')"
        ) from None
    return pyarrow


def available() -> bool:
    try:
        _pa()
    except ParquetError:
        return False
    return True


def _cell(v: Any) -> Any:
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if isinstance(v, bytes):
        return v.hex()
    if isinstance(v, dict | list):
        import json

        return json.dumps(v, default=str)
    if isinstance(v, bool):
        return int(v)
    return v


def read_parquet(
    path: Path, columns: list[str] | None = None
) -> tuple[list[str], list[dict[str, Any]]]:
    pa = _pa()
    if not path.exists():
        raise ParquetError(f"{path}: no such file")
    try:
        tbl = pa.parquet.read_table(path, columns=list(columns) if columns else None)
    except (pa.ArrowInvalid, KeyError) as e:
        raise ParquetError(f"{path}: {e}") from None
    cols = list(tbl.column_names)
    rows = [{c: _cell(r.get(c)) for c in cols} for r in tbl.to_pylist()]
    return cols, rows


def iter_parquet(
    path: Path, columns: list[str] | None = None, size: int = 5000
) -> Iterator[tuple[list[str], list[dict[str, Any]]]]:
    """`read_parquet` in batches of at most `size` rows (record batches from the file's row
    groups; one batch in memory); at least one batch."""
    pa = _pa()
    if not path.exists():
        raise ParquetError(f"{path}: no such file")
    try:
        pf = pa.parquet.ParquetFile(path)
        cols = list(columns) if columns else list(pf.schema_arrow.names)
        missing = [c for c in cols if c not in pf.schema_arrow.names]
        if missing:
            raise ParquetError(f"{path}: no column {', '.join(missing)}")
        sent = False
        try:
            for b in pf.iter_batches(batch_size=max(1, size), columns=cols):
                yield cols, [{c: _cell(r.get(c)) for c in cols} for r in b.to_pylist()]
                sent = True
        finally:
            pf.close()
        if not sent:
            yield cols, []
    except (pa.ArrowInvalid, KeyError) as e:
        raise ParquetError(f"{path}: {e}") from None


def parquet_columns(path: Path) -> list[str] | None:
    try:
        pa = _pa()
        return list(pa.parquet.read_schema(path).names)
    except Exception:
        return None


def write_parquet(path: Path, columns: list[str], rows: list[list[Any]], *, mode: str) -> list[str]:
    """Write rows; `append` rewrites the file with the old rows first (Parquet files are
    immutable). Returns warnings."""
    return write_parquet_batches(path, columns, lambda: [rows], mode=mode)


def _column_types(
    pa: Any, columns: list[str], batches: Callable[[], Iterable[Sequence[Sequence[Any]]]]
) -> list[Any] | None:
    """One Arrow type per column over every batch; None when a column mixes types."""
    found: list[Any] = [pa.null()] * len(columns)
    for rows in batches():
        for i in range(len(columns)):
            try:
                t = pa.array([r[i] for r in rows]).type
            except (pa.ArrowInvalid, pa.ArrowTypeError):
                return None
            cur = found[i]
            if pa.types.is_null(t) or t == cur:
                continue
            if pa.types.is_null(cur):
                found[i] = t
            elif {str(cur), str(t)} <= {"int64", "double"}:
                found[i] = pa.float64()
            else:
                return None
    return found


def write_parquet_batches(
    path: Path,
    columns: list[str],
    batches: Callable[[], Iterable[Sequence[Sequence[Any]]]],
    *,
    mode: str,
    batch_rows: int = 50_000,
) -> list[str]:
    """`write_parquet` for rows arriving in batches. `batches()` is called twice: once to
    settle each column's type, once to write; one batch is in memory at a time. Appending
    streams the old file's row groups into the new file first."""
    pa = _pa()
    warnings: list[str] = []
    path.parent.mkdir(parents=True, exist_ok=True)
    types = _column_types(pa, columns, batches)
    if types is None:
        # Mixed types in a column: store every value as text.
        warnings.append(f"{path.name}: columns with mixed types were written as text")
        schema = pa.schema([(c, pa.string()) for c in columns])
    else:
        schema = pa.schema(list(zip(columns, types, strict=True)))
    text = types is None

    def table(rows: Sequence[Sequence[Any]], target: Any) -> Any:
        data = {}
        for i, c in enumerate(columns):
            vals = [r[i] for r in rows]
            if text:
                vals = [None if v is None else str(v) for v in vals]
            data[c] = vals
        return pa.table(data, schema=schema).cast(target)

    old = None
    target = schema
    if mode == "append" and path.exists():
        try:
            old = pa.parquet.ParquetFile(path)
        except (pa.ArrowInvalid, OSError) as e:
            raise ParquetError(f"{path}: can't append, not a readable Parquet file: {e}") from None
        try:
            target = pa.unify_schemas([old.schema_arrow, schema], promote_options="permissive")
        except (pa.ArrowInvalid, pa.ArrowTypeError) as e:
            old.close()
            raise ParquetError(f"{path}: can't append, the columns don't fit: {e}") from None
    tmp = path.with_name(path.name + ".part")
    try:
        with pa.parquet.ParquetWriter(tmp, target) as w:
            if old is not None:
                for b in old.iter_batches(batch_size=batch_rows):
                    w.write_table(_conform(pa, pa.Table.from_batches([b]), target))
            wrote = False
            for rows in batches():
                if rows:
                    w.write_table(_conform(pa, table(rows, schema), target))
                    wrote = True
            if not wrote and old is None:
                w.write_table(target.empty_table())
    except (pa.ArrowInvalid, pa.ArrowTypeError) as e:
        tmp.unlink(missing_ok=True)
        raise ParquetError(f"{path}: can't append, the columns don't fit: {e}") from None
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        if old is not None:
            old.close()
    replace_file(tmp, path)
    return warnings


def _conform(pa: Any, tbl: Any, target: Any) -> Any:
    """`tbl` with `target`'s columns (missing ones null) and types."""
    cols = []
    for f in target:
        if f.name in tbl.column_names:
            cols.append(tbl.column(f.name).cast(f.type))
        else:
            cols.append(pa.nulls(tbl.num_rows, f.type))
    return pa.Table.from_arrays(cols, schema=target)
