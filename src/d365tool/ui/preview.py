"""Run part of a job on a sample, in memory, to preview a source, step or destination input.

Only the nodes the asked-for table depends on run. File sources read the file and keep the
first rows; Dataverse sources call `fetch_dataverse` (top N, key filters ignored) or, when
it isn't given or fails, become empty tables with the columns the offline check knows.
Named destinations become their output tables without writing anything.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from d365tool.client import DataverseClient
from d365tool.jobs import dvsource
from d365tool.jobs.compile import NeedColumns
from d365tool.jobs.files import FileError, apply_types, read_csv_source, read_xlsx_source
from d365tool.jobs.models import (
    ERROR_COLUMNS,
    ERRORS_SUFFIX,
    CsvSource,
    DataverseDestination,
    DataverseSource,
    Job,
    XlsxSource,
)
from d365tool.jobs.runner import (
    DEFAULT_OUTPUT,
    RESULT_COLUMNS,
    job_identifiers,
    placeholder,
    q,
)
from d365tool.jobs.sqlfuncs import connect
from d365tool.jobs.steps import StepError, execute_step, row_count_vars
from d365tool.jobs.validate import check_structure
from d365tool.metadata.cache import MetadataCache
from d365tool.metadata.models import UnknownEntityError
from d365tool.oscompat import is_dataless, request_download
from d365tool.query_runner import load_metadata, table_names
from d365tool.sql import translate

SAMPLE_ROWS = 200
PREVIEW_ROWS = 20

FetchFn = Callable[[str, DataverseSource, int], Awaitable[tuple[list[str], list[dict[str, Any]]]]]


class PreviewError(ValueError):
    pass


def _cell(v: Any) -> Any:
    if isinstance(v, str | int | float | bytes) or v is None:
        return v
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v)


@dataclass
class TablePreview:
    table: str
    columns: list[str]
    rows: list[list[Any]]
    total: int
    notes: list[str] = field(default_factory=list)

    def dicts(self) -> list[dict[str, Any]]:
        return [dict(zip(self.columns, r, strict=False)) for r in self.rows]


def dependencies(job: Job) -> tuple[dict[str, set[str]], dict[str, str]]:
    """(node -> nodes it reads, table -> node). Nodes as in `Job.execution_order()`."""
    owner = {s.lower(): s.lower() for s in job.sources}
    owner |= {o.lower(): s.name.lower() for s in job.steps for o in s.outputs()}
    for i, d in enumerate(job.destinations):
        if d.name:
            owner[d.name.lower()] = f"dest[{i}]"
            owner[(d.name + ERRORS_SUFFIX).lower()] = f"dest[{i}]"
    deps: dict[str, set[str]] = {s.lower(): set() for s in job.sources}
    for name, src in job.sources.items():
        if isinstance(src, DataverseSource) and src.key_filter:
            o = owner.get(src.key_filter.from_.lower())
            deps[name.lower()] = {o} if o else set()
    full = job._deps()
    for s in job.steps:
        try:
            tables = s.reads()
        except Exception:
            tables = set()
        deps[s.name.lower()] = {owner[t] for t in tables if t in owner}
        deps[s.name.lower()] |= {
            d for d in full.get(s.name.lower(), ()) if d in deps or d in owner.values()
        }
    for i, d in enumerate(job.destinations):
        o = owner.get(d.from_.lower())
        deps[f"dest[{i}]"] = {o} if o else set()
    return deps, owner


def ancestors(deps: dict[str, set[str]], start: str) -> set[str]:
    out: set[str] = set()
    todo = [start]
    while todo:
        n = todo.pop()
        if n in out:
            continue
        out.add(n)
        todo += [d for d in deps.get(n, ()) if d not in out]
    return out


class Sampler:
    def __init__(
        self,
        job: Job,
        base_dir: Path,
        *,
        allowed_root: Path | None = None,
        fetch_dataverse: FetchFn | None = None,
        rows: int = SAMPLE_ROWS,
    ):
        self.job = job
        self.base_dir = base_dir
        self.allowed_root = allowed_root
        self.fetch = fetch_dataverse
        self.rows = rows
        self.notes: list[str] = []
        self.con = connect()
        self._known: dict[str, list[str] | None] | None = None
        self.params: dict[str, Any] = {}

    def close(self) -> None:
        self.con.close()

    def known_columns(self, node: str) -> list[str]:
        if self._known is None:
            _, st = check_structure(self.job, base_dir=self.base_dir)
            self._known = st.columns
        return list(self._known.get(node) or [])

    def file_path(self, p: str) -> Path:
        pp = Path(p).expanduser()
        path = pp if pp.is_absolute() else self.base_dir / pp
        if self.allowed_root is not None and not path.resolve().is_relative_to(self.allowed_root):
            raise PreviewError(f"{p}: preview only reads files inside the jobs folder")
        if is_dataless(path):
            from d365tool.ui.cloud import PROVIDER

            request_download(path)
            raise PreviewError(
                f"{p} is still downloading from {PROVIDER}; preview again in a moment"
            )
        return path

    def _table(self, name: str, cols: list[str], rows: list[dict[str, Any]]) -> None:
        cols = cols or ["_"]
        self.con.execute(f"DROP TABLE IF EXISTS {q(name)}")
        self.con.execute(f"CREATE TABLE {q(name)} ({', '.join(q(c) for c in cols)})")
        if rows:
            self.con.executemany(
                f"INSERT INTO {q(name)} VALUES ({', '.join('?' for _ in cols)})",
                [[_cell(r.get(c)) for c in cols] for r in rows],
            )

    def _columns(self, table: str) -> list[str]:
        cur = self.con.execute(f"SELECT * FROM {q(table)} LIMIT 0")
        return [c[0] for c in cur.description]

    async def read_source(self, name: str, limit: int) -> tuple[list[str], list[dict[str, Any]]]:
        src = self.job.sources[name]
        if isinstance(src, CsvSource | XlsxSource):
            reader = read_csv_source if isinstance(src, CsvSource) else read_xlsx_source
            path = self.file_path(src.path)

            def read() -> tuple[list[str], list[dict[str, Any]]]:
                cols, rows = reader(src, path)  # type: ignore[arg-type]
                return cols, apply_types(src, cols, rows)

            cols, rows = await asyncio.to_thread(read)
        else:
            if src.key_filter:
                self.notes.append(f"source {name}: key filter not applied in the preview")
            if self.fetch is None:
                self.notes.append(f"source {name}: not read (no profile); empty in the preview")
                return await asyncio.to_thread(self.known_columns, name.lower()), []
            try:
                cols, rows = await self.fetch(name, src, limit)
            except Exception as e:
                self.notes.append(f"source {name}: not read ({e}); empty in the preview")
                return await asyncio.to_thread(self.known_columns, name.lower()), []
        if len(rows) > limit:
            self.notes.append(f"source {name}: first {limit} of {len(rows)} rows used")
        return cols, rows[:limit]

    async def run_until(self, target: str) -> None:
        """Materialise `target` (a node of `execution_order()`) and what it reads."""
        deps, _ = dependencies(self.job)
        need = ancestors(deps, target)
        sources = {n.lower(): n for n in self.job.sources}
        steps = {s.name.lower(): s for s in self.job.steps}
        params = {**row_count_vars(self.job), **self.job.vars}
        self.params = params
        for node in self.job.execution_order():
            if node not in need:
                continue
            if node in sources:
                cols, rows = await self.read_source(sources[node], self.rows)
                self._table(sources[node], cols, rows)
            elif node in steps:
                s = steps[node]
                if s.script is not None:
                    self.notes.append(f"step {s.name}: ran the script on the sample (local code)")
                try:
                    execute_step(self.con, s, params, base_dir=self.base_dir, log=self._script_log)
                except (StepError, NeedColumns, sqlite3.Error) as e:
                    raise PreviewError(f"step {s.name}: {e}") from None
            else:
                self._destination_output(int(node[5:-1]), params)

    def _script_log(self, msg: str) -> None:
        if len(self.notes) < 40:
            self.notes.append(msg)

    def _destination_output(self, i: int, params: dict[str, Any]) -> None:
        d = self.job.destinations[i]
        if not d.name:
            return
        table = self._resolve(d.from_)
        where = f" WHERE ({d.when})" if d.when else ""
        try:
            cur = self.con.execute(f"SELECT * FROM {q(table)}{where}", params)
        except sqlite3.Error:
            cur = self.con.execute(f"SELECT * FROM {q(table)}")
        names = [c[0] for c in cur.description]
        rows = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]
        if not isinstance(d, DataverseDestination):
            self._table(d.name, names, rows)
            return
        rid, new = (d.output.record_id, d.output.is_new) if d.output else DEFAULT_OUTPUT
        extras = [rid, new, *RESULT_COLUMNS]
        low = {x.lower() for x in extras}
        base = [c for c in names if c.lower() not in low]
        out = []
        for n, r in enumerate(rows, start=1):
            row = {c: r.get(c) for c in base}
            row.update(
                {rid: placeholder(n), new: 1, "_result": f"would_{d.action}", "_error": None}
            )
            out.append(row)
        self._table(d.name, base + extras, out)
        ecols = [c for c in names if c not in ERROR_COLUMNS] + list(ERROR_COLUMNS)
        self._table(d.name + ERRORS_SUFFIX, ecols, [])
        self.notes.append(f"{d.name}: output simulated (placeholder record ids)")

    def _resolve(self, name: str) -> str:
        row = self.con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND lower(name)=?", (name.lower(),)
        ).fetchone()
        if row is None:
            raise PreviewError(f"table '{name}' isn't available")
        return str(row[0])

    def preview(
        self, table: str, limit: int = PREVIEW_ROWS, when: str | None = None
    ) -> TablePreview:
        t = self._resolve(table)
        where = f" WHERE ({when})" if when else ""
        try:
            params = self.params or self.job.vars
            total = self.con.execute(f"SELECT count(*) FROM {q(t)}{where}", params).fetchone()[0]
            cur = self.con.execute(f"SELECT * FROM {q(t)}{where} LIMIT {int(limit)}", params)
        except sqlite3.Error as e:
            raise PreviewError(f"when: {e}") from None
        cols = [c[0] for c in cur.description]
        return TablePreview(
            t, cols, [list(r) for r in cur.fetchall()], int(total), list(self.notes)
        )


def node_for_table(job: Job, table: str) -> str:
    _, owner = dependencies(job)
    node = owner.get(table.lower())
    if node is None:
        raise PreviewError(f"no source, step or destination named '{table}'")
    return node


async def preview_table(
    job: Job,
    table: str,
    base_dir: Path,
    *,
    allowed_root: Path | None = None,
    fetch_dataverse: FetchFn | None = None,
    limit: int = PREVIEW_ROWS,
    when: str | None = None,
) -> TablePreview:
    """Rows of `table` after running what it depends on on a sample."""
    s = Sampler(job, base_dir, allowed_root=allowed_root, fetch_dataverse=fetch_dataverse)
    try:
        await s.run_until(node_for_table(job, table))
        return s.preview(table, limit, when)
    except FileError as e:
        raise PreviewError(str(e)) from None
    finally:
        s.close()


async def preview_source(
    job: Job,
    name: str,
    base_dir: Path,
    *,
    allowed_root: Path | None = None,
    fetch_dataverse: FetchFn | None = None,
    limit: int = PREVIEW_ROWS,
) -> TablePreview:
    s = Sampler(job, base_dir, allowed_root=allowed_root, fetch_dataverse=fetch_dataverse)
    try:
        cols, rows = await s.read_source(name, 10**9)
        shown = rows[:limit]
        return TablePreview(
            name, cols, [[r.get(c) for c in cols] for r in shown], len(rows), s.notes
        )
    except FileError as e:
        raise PreviewError(str(e)) from None
    finally:
        s.close()


async def fetch_dataverse_rows(
    job: Job,
    src: DataverseSource,
    client: DataverseClient,
    cache: MetadataCache,
    limit: int,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Up to `limit` rows of a Dataverse source, named as the runner names them."""
    if src.fetchxml:
        raw = ET.fromstring(src.fetchxml)
        for e in raw.iter():
            if e.tag in ("entity", "link-entity") and e.get("name"):
                try:
                    await cache.get(e.get("name", ""))
                except UnknownEntityError:
                    pass
        root, shape = dvsource.prepare_fetch(
            src.fetchxml, cache.lookup_loaded, job_identifiers(job)
        )
    else:
        assert src.sql is not None
        await load_metadata(cache, table_names(src.sql))
        tq = translate(src.sql, cache.provider())
        root = ET.fromstring(tq.fetchxml)
        shape = dvsource.FetchShape(
            tq.entity, [dvsource.FetchColumn(c.name, (c.fetch_key,)) for c in tq.columns]
        )
    meta = await cache.get(shape.entity)
    top = root.get("top")
    if top is not None:
        root.set("top", str(min(int(top), limit)))
    else:
        root.set("count", str(limit))
        root.attrib.pop("page", None)
    records: list[dict[str, Any]] = []
    async for page in client.fetchxml(meta.entity_set_name, ET.tostring(root, encoding="unicode")):
        records += page
        if len(records) >= limit:
            break
    columns = list(shape.columns)
    if shape.all_attributes:
        known = {c.name.lower() for c in columns}
        columns += [
            c for c in dvsource.all_attribute_columns(records) if c.name.lower() not in known
        ]
    columns = dvsource.order_columns(columns, src.columns)
    return [c.name for c in columns], [dvsource.record_row(r, columns) for r in records[:limit]]
