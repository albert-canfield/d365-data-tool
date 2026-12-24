"""Check a job without running it.

`check_structure` works offline: it runs every step's SQL against empty tables in SQLite,
so unknown columns, bad `when:` filters and missing mappings show up before any request.
`check_live` adds the entity metadata: entities, attributes, writability, match keys,
lookups and option-set values written as constants. `fo` / `bc` sources and destinations
are checked against their profile's `$metadata` (entity, fields, keys).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal
from xml.etree import ElementTree as ET

import sqlglot
from pydantic import BaseModel
from sqlglot import exp

from d365tool.jobs import dvsource
from d365tool.jobs.compile import CompileError, NeedColumns
from d365tool.jobs.mapping import MappingError, build_write_mapping, option_warnings
from d365tool.jobs.models import (
    DEFAULT_CHANGES_FOLDER,
    DELETED_COLUMNS,
    DELETED_SUFFIX,
    ERROR_COLUMNS,
    HTTP_OUTPUT_COLUMNS,
    ODATA_OUTPUT_COLUMNS,
    Check,
    CsvSource,
    DataverseAuditSource,
    DataverseChangesSource,
    DataverseDestination,
    DataverseFilesSource,
    DataverseMetadataSource,
    DataverseSource,
    DbDestination,
    DbSource,
    EmailDestination,
    FileDestination,
    HttpDestination,
    HttpSource,
    Job,
    JsonSource,
    ODataDestination,
    ODataSource,
    ParquetSource,
    SqlServerDestination,
    SqlServerSource,
    XlsxSource,
    XmlSource,
    sql_tables,
)
from d365tool.jobs.runner import (
    DEFAULT_OUTPUT,
    RESULT_COLUMNS,
    destination_label,
    job_identifiers,
    q,
)
from d365tool.jobs.sqlcheck import star_set_mismatches
from d365tool.jobs.sqlfuncs import connect, error_text
from d365tool.jobs.steps import StepError, compile_step, execute_step, row_count_vars
from d365tool.jobs.transforms import transform_inputs
from d365tool.metadata.models import EntityMeta, InMemoryMetadata
from d365tool.oscompat import user_path
from d365tool.sql import SqlTranslationError, translate
from d365tool.write.actions import check_action, related_entities
from d365tool.write.coerce import OPTION_TYPES, CoercionError, option_value
from d365tool.write.precision import field_decimals
from d365tool.write.precision import places as decimal_places
from d365tool.write.precision import stored as stored_number
from d365tool.write.prepare import (
    WriteSpecError,
    bind_targets,
    check_writable,
    lookup_targets,
    resolve_columns,
    resolve_match,
)

PLACEHOLDER_PROFILE = "<set me>"
EntityFn = Callable[[str], Awaitable[EntityMeta | None]]
# (profile name or None for the job's, kind, entity set) -> metadata, None when unknown.
# Raises ConfigError when the profile can't be used.
ODataEntityFn = Callable[[str | None, str, str], Awaitable[Any]]


# Transforms that keep every input column unchanged (constants carry through).
_PASS_THROUGH = {"conditional_split", "sort", "row_count", "distinct", "sample", "lookup"}
_PASS_THROUGH |= {"validate", "dedupe", "row_number", "fuzzy_lookup", "fuzzy_group", "profile"}


class Finding(BaseModel):
    level: Literal["error", "warning", "info"]
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.level}: {self.where}: {self.message}"


class Structure(BaseModel):
    """What the offline check learned: table columns (None: unknown) and constant columns."""

    columns: dict[str, list[str] | None] = {}
    constants: dict[str, dict[str, Any]] = {}


def _csv_header(src: CsvSource, path: Path) -> list[str] | None:
    from d365tool.jobs.files import FileError, read_csv_source

    try:
        cols, _ = read_csv_source(src, path)
        return cols
    except (FileError, OSError, LookupError):
        return None


def check_location(
    path: str | None,
    connection: str | None,
    warn: Callable[[str], None],
    err: Callable[[str], None],
) -> None:
    """A remote location's data connection exists and is a file store, and its library is
    installed."""
    from d365tool.config import STORAGE_KINDS, ConfigError, load_data_connections
    from d365tool.connectors import storage

    kind = None
    if connection:
        try:
            conns = load_data_connections()
        except ConfigError as e:
            err(str(e))
            return
        if connection not in conns:
            err(f"no data connection named '{connection}'")
            return
        kind = conns[connection].kind.value
        if kind not in STORAGE_KINDS:
            err(f"data connection '{connection}' is {kind}, not a file store")
            return
    if path and storage.is_remote(path):
        try:
            loc = storage.parse(path)
        except (storage.StorageError, ValueError) as e:
            err(str(e))
            return
        if kind and loc.kind != kind:
            err(f"'{path}' is {loc.kind} but data connection '{connection}' is {kind}")
        kind = loc.kind
    if kind:
        missing = storage.available(kind)
        if missing:
            warn(missing)


def _check_connection(
    name: str | None, kind: str, err: Callable[[str], None], *, optional: bool = False
) -> None:
    from d365tool.config import ConfigError, load_data_connections

    if not name:
        return
    try:
        conns = load_data_connections()
    except ConfigError as e:
        err(str(e))
        return
    if name not in conns:
        if not optional:
            err(f"no data connection named '{name}'")
        return
    if conns[name].kind.value != kind:
        err(f"data connection '{name}' is {conns[name].kind.value}, not {kind}")


def _file_source_columns(
    src: CsvSource | XlsxSource | ParquetSource | JsonSource | XmlSource,
    base: Path,
    warn: Callable[[str], None],
    err: Callable[[str], None],
) -> list[str] | None:
    """Columns a file source will have (None when unknown offline)."""
    from d365tool.connectors import parquet
    from d365tool.jobs.files import FILE_COLUMN, expand_files, needs_staging

    if isinstance(src, ParquetSource) and not parquet.available():
        err("Parquet needs pyarrow: install the 'parquet' extra")
        return None
    if needs_staging(src):
        # Remote or archived: not opened offline.
        check_location(src.path or src.files, src.connection, warn, err)
        cols = list(src.columns) or None
        if cols is not None and src.files and FILE_COLUMN not in cols:
            cols = [*cols, FILE_COLUMN]
        return cols
    if src.files:
        paths = expand_files(src.files, base)
        if not paths:
            warn(f"no files match '{src.files}'")
        first = paths[0] if paths else None
    else:
        assert src.path is not None
        first = user_path(src.path, base)
        if not first.exists():
            warn(f"file not found: {first}")
            first = None
    cols: list[str] | None = list(src.columns) or None
    if cols is None and first is not None:
        if isinstance(src, CsvSource):
            cols = _csv_header(src, first)
        elif isinstance(src, ParquetSource):
            cols = parquet.parquet_columns(first)
        elif isinstance(src, XlsxSource):
            from d365tool.jobs.files import FileError, iter_xlsx_source

            try:
                cols = next(iter(iter_xlsx_source(src, first)), (None, []))[0]
            except FileError as e:
                err(str(e))
        elif isinstance(src, XmlSource):
            from d365tool.connectors.xmlfile import XmlFileError, read_xml

            try:
                cols = read_xml(
                    first,
                    records_path=src.records,
                    namespaces=src.namespaces,
                    separator=src.separator,
                    encoding=src.encoding,
                )[0]
            except XmlFileError as e:
                err(str(e))
    if cols is not None and src.files and FILE_COLUMN not in cols:
        cols = [*cols, FILE_COLUMN]
    return cols


def _sql_source_columns(sql: str) -> list[str] | None:
    try:
        tree = sqlglot.parse_one(sql, read="tsql")
    except sqlglot.errors.ParseError:
        return None
    if not isinstance(tree, exp.Select):
        return None
    out = []
    for e in tree.expressions:
        if isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)):
            return None
        out.append(e.alias_or_name)
    return out


def _literal(e: exp.Expression) -> Any:
    if isinstance(e, exp.Neg) and isinstance(e.this, exp.Literal) and not e.this.is_string:
        v = _literal(e.this)
        return -v if isinstance(v, int | float) else None
    if isinstance(e, exp.Literal):
        if e.is_string:
            return e.this
        try:
            return int(e.this)
        except ValueError:
            try:
                return float(e.this)
            except ValueError:
                return None
    return None


def _step_constants(sql: str, consts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Columns a step sets to a literal, plus those it passes on with `*` from its FROM table."""
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.ParseError:
        return {}
    if not isinstance(tree, exp.Select):
        return {}
    aliases: dict[str, str] = {}
    for t in tree.find_all(exp.Table):
        aliases[(t.alias_or_name or t.name).lower()] = t.name.lower()
    from_ = tree.args.get("from")
    first = from_.this if from_ is not None else None
    first_name = first.name.lower() if isinstance(first, exp.Table) else None
    out: dict[str, Any] = {}
    for e in tree.expressions:
        if isinstance(e, exp.Star) and first_name:
            out.update(consts.get(first_name, {}))
        elif isinstance(e, exp.Column) and isinstance(e.this, exp.Star):
            out.update(consts.get(aliases.get(e.table.lower(), e.table.lower()), {}))
        elif isinstance(e, exp.Alias):
            v = _literal(e.this)
            if v is not None:
                out[e.alias.lower()] = v
            else:
                out.pop(e.alias.lower(), None)
    return out


def check_structure(
    job: Job, *, base_dir: Path | None = None, vars: dict[str, Any] | None = None
) -> tuple[list[Finding], Structure]:
    f: list[Finding] = []
    st = Structure()

    def err(where: str, msg: str) -> None:
        f.append(Finding(level="error", where=where, message=msg))

    def warn(where: str, msg: str) -> None:
        f.append(Finding(level="warning", where=where, message=msg))

    base = base_dir or Path.cwd()
    if job.local_only:
        f.append(
            Finding(
                level="info",
                where="job",
                message="local only: Dataverse destinations write change files to "
                f"{job.changes_folder or DEFAULT_CHANGES_FOLDER}; nothing is written to the "
                "environment",
            )
        )
    for p in job.problems():
        err("job", p)
    for t in job.todo:
        err(t.component, f"TODO ({t.kind}): {t.reason}")
    for s in job.steps:
        for t in s.todo:
            err(f"step {s.name}", f"TODO: {t}")
    for i, d in enumerate(job.destinations):
        if d.enabled:
            for t in d.todo:
                err(destination_label(job, i), f"TODO: {t}")
    if not job.profile or job.profile.strip() == PLACEHOLDER_PROFILE:
        warn(
            "job",
            "no environment is set in the job; it runs on the one you choose "
            "(the environment selected in the app, or --profile on the command line)",
        )
    from d365tool.jobs import envguard

    for level, where, msg in envguard.job_notes(job, base_dir=base_dir):
        f.append(Finding(level=level, where=where, message=msg))  # type: ignore[arg-type]
    if not job.enabled:
        warn("job", "enabled: false; `d365 run` needs --force")
    if job.after:
        warn("job", f"runs after {', '.join(job.after)}; the runner doesn't order jobs")
    for i, d in enumerate(job.destinations):
        if isinstance(d, DataverseDestination):
            # A local-only run never switches business logic off.
            for w in option_warnings(d)[1] if not job.local_only else []:
                warn(destination_label(job, i), w)
            if d.options.input_time_zone:
                from d365tool.write.timezone import TimeZoneError, parse_time_zone

                try:
                    parse_time_zone(d.options.input_time_zone)
                except TimeZoneError as e:
                    err(destination_label(job, i), str(e))
            if d.errors.mode == "redirect" and not d.name:
                warn(
                    destination_label(job, i),
                    "errors are redirected but the destination has "
                    "no name, so no _errors table is made",
                )
    if any(x.level == "error" and x.where == "job" for x in f):
        return f, st

    con = connect()
    params = {**row_count_vars(job), **job.vars, **(vars or {})}
    known: dict[str, list[str] | None] = {}
    consts: dict[str, dict[str, Any]] = {}
    wanted = job_identifiers(job)

    def make(name: str, cols: list[str]) -> None:
        con.execute(f"DROP TABLE IF EXISTS {q(name)}")
        con.execute(f"CREATE TABLE {q(name)} ({', '.join(q(c) for c in cols or ['_'])})")

    def cols_of(name: str) -> list[str]:
        return [c[0] for c in con.execute(f"SELECT * FROM {q(name)} LIMIT 0").description]

    sources = {n.lower(): n for n in job.sources}
    steps = {s.name.lower(): s for s in job.steps}
    for node in job.execution_order():
        if node in sources:
            name = sources[node]
            src = job.sources[name]
            cols: list[str] | None
            where = f"source {name}"
            if isinstance(src, CsvSource | XlsxSource | ParquetSource | JsonSource | XmlSource):
                cols = _file_source_columns(
                    src, base, lambda m, w=where: warn(w, m), lambda m, w=where: err(w, m)
                )
            elif isinstance(src, SqlServerSource):
                cols = list(src.columns) or _sql_source_columns(src.query)
                if src.query.count("?") != len(src.params):
                    warn(
                        where, f"{src.query.count('?')} '?' placeholders, {len(src.params)} params"
                    )
            elif isinstance(src, DbSource):
                from d365tool.connectors import sqldb

                cols = list(src.columns) or _sql_source_columns(src.query)
                n = sqldb.placeholder_count(src.type, src.query)
                if n != len(src.params):
                    warn(where, f"{n} placeholders, {len(src.params)} params")
                _check_connection(
                    src.connection, src.type, lambda m, w=where: err(w, m), optional=True
                )
                _check_driver(src.type, lambda m, w=where: warn(w, m))
            elif isinstance(src, HttpSource):
                cols = list(src.columns) or None
            elif isinstance(src, DataverseChangesSource):
                pk = f"{src.entity}id"
                low = [c.lower() for c in src.columns]
                # Offline the primary key is a guess; only trust it when the job lists it.
                cols = [pk] + [c for c in low if c != pk] if pk in low else None
                deleted = name + DELETED_SUFFIX
                make(deleted, list(DELETED_COLUMNS))
                known[deleted.lower()] = list(DELETED_COLUMNS)
            elif isinstance(src, DataverseAuditSource):
                from d365tool.connectors.dataverse import AUDIT_COLUMNS, odata_datetime

                cols = list(AUDIT_COLUMNS)
                for v in (src.since, src.until):
                    if v and v.startswith(":"):
                        if v[1:] not in params:
                            err(where, f"no job var '{v[1:]}'")
                    elif v:
                        try:
                            odata_datetime(v)
                        except ValueError as e:
                            err(where, str(e))
            elif isinstance(src, DataverseMetadataSource):
                from d365tool.connectors.dataverse import METADATA_COLUMNS

                cols = list(METADATA_COLUMNS[src.kind])
            elif isinstance(src, DataverseFilesSource):
                from d365tool.connectors.dvfiles import FILES_COLUMNS, FilesError, target_path
                from d365tool.metadata.models import EntityMeta

                cols = list(FILES_COLUMNS)
                if src.fetchxml:
                    try:
                        ET.fromstring(src.fetchxml)
                    except ET.ParseError as e:
                        err(where, f"FetchXML does not parse: {e}")
                stub = EntityMeta(
                    logical_name=src.entity, entity_set_name="", primary_id_attribute=""
                )
                try:
                    target_path(src.path_template, stub, "id", "column", "file.txt")
                except FilesError as e:
                    err(where, str(e))
            elif isinstance(src, ODataSource):
                if src.columns:
                    cols = list(src.columns)
                elif src.sql:
                    cols = _sql_source_columns(src.sql)
                else:
                    cols = list(src.select) or None
                    if cols and src.type == "bc":
                        cols.append("_etag")
            elif isinstance(src, DataverseSource):
                if src.fetchxml:
                    try:
                        _, shape = dvsource.prepare_fetch(src.fetchxml, lambda n: None, wanted)
                        cols = None if shape.all_attributes else [c.name for c in shape.columns]
                    except ET.ParseError as e:
                        err(f"source {name}", f"FetchXML does not parse: {e}")
                        cols = None
                else:
                    cols = _sql_source_columns(src.sql or "")
                if src.columns and cols is not None:
                    low = {c.lower() for c in cols}
                    extra = [c for c in src.columns if c.lower() not in low]
                    if extra:
                        warn(f"source {name}", f"declared columns not fetched: {', '.join(extra)}")
                    # The run stages them in the declared order.
                    cols = dvsource.declared_order(cols, src.columns)
                if src.key_filter:
                    kf = src.key_filter
                    up = known.get(kf.from_.lower())
                    if up is not None and kf.column.lower() not in {c.lower() for c in up}:
                        err(
                            f"source {name}",
                            f"key_filter column '{kf.column}' is not in '{kf.from_}'",
                        )
            else:
                cols = list(src.columns) or None
            known[node] = cols
            make(name, cols or [])
        elif node in steps:
            s = steps[node]
            reads = s.reads()
            upstream_unknown = any(known.get(t) is None for t in reads)
            outs = [o.lower() for o in s.outputs()]
            where = f"step {s.name}"

            def columns(t: str) -> list[str] | None:
                return known.get(t.lower()) if t.lower() in known else None

            try:
                if s.sql is not None:
                    con.execute(f"DROP TABLE IF EXISTS {q(s.name)}")
                    con.execute(f"CREATE TABLE {q(s.name)} AS {s.sql}", params)
                    unknown = {t for t, c in known.items() if c is None}
                    for m in star_set_mismatches(s.sql, con, params, unknown):
                        warn(where, m.message())
                else:
                    execute_step(con, s, params, base_dir=base, columns=columns, run_scripts=False)
                for o in s.outputs():
                    known[o.lower()] = None if upstream_unknown else cols_of(o)
            except NeedColumns as e:
                warn(where, f"not checked: {e}")
                for o in s.outputs():
                    known[o.lower()] = None
                    make(o, [])
            except (sqlite3.Error, StepError) as e:
                if upstream_unknown:
                    warn(where, f"not checked (an input's columns are unknown): {e}")
                else:
                    err(where, error_text(e))
                for o in s.outputs():
                    known[o.lower()] = None
                    make(o, [])
            consts[node] = _step_constants(s.sql, consts) if s.sql is not None else {}
            if s.transform is not None and s.transform.type in _PASS_THROUGH:
                src = transform_inputs(s.transform)[0].lower()
                consts[node] = dict(consts.get(src, {}))
            for o in outs[1:]:
                consts[o] = dict(consts[node])
        else:
            i = int(node[5:-1])
            d = job.destinations[i]
            where = destination_label(job, i)
            src_cols = known.get(d.from_.lower())
            table = d.from_
            if src_cols is None:
                warn(where, f"columns of '{d.from_}' are unknown offline; mapping not checked")
                cols = None
            else:
                cols = src_cols
                if d.when:
                    try:
                        con.execute(f"SELECT * FROM {q(table)} WHERE ({d.when}) LIMIT 0", params)
                    except sqlite3.Error as e:
                        err(where, f"when: {e}")
                if isinstance(d, DataverseDestination):
                    try:
                        wm = build_write_mapping(d, cols)
                        for c, e in wm.expressions.items():
                            try:
                                con.execute(f"SELECT ({e}) FROM {q(table)} LIMIT 0", params)
                            except sqlite3.Error as ex:
                                err(where, f"{c[1:]}: expression: {ex}")
                    except MappingError as e:
                        err(where, str(e))
                else:
                    low = {c.lower() for c in cols}
                    missing = [s for s in d.columns.values() if s.lower() not in low]
                    if missing:
                        err(where, f"column(s) not in '{d.from_}': {', '.join(missing)}")
                    if isinstance(d, EmailDestination):
                        _check_templates(d, cols, lambda m, w=where: err(w, m))
                    if isinstance(d, SqlServerDestination | DbDestination) and d.mode == "upsert":
                        written = {c.lower() for c in (d.columns or cols)}
                        gone = [k for k in d.keys if k.lower() not in written]
                        if gone:
                            err(where, f"upsert key column(s) not written: {', '.join(gone)}")
            if isinstance(d, SqlServerDestination) and d.enabled:
                _check_pyodbc(lambda m, w=where: warn(w, m))
            if isinstance(d, DbDestination) and d.enabled:
                _check_connection(d.connection, d.type, lambda m, w=where: err(w, m), optional=True)
                _check_driver(d.type, lambda m, w=where: warn(w, m))
            if isinstance(d, FileDestination) and d.enabled:
                _check_file_destination(
                    d, lambda m, w=where: warn(w, m), lambda m, w=where: err(w, m)
                )
            if isinstance(d, EmailDestination) and d.enabled:
                _check_connection(d.connection, "smtp", lambda m, w=where: err(w, m))
            review = getattr(d, "review_columns", None)
            if review and cols is not None:
                have = {c.lower() for c in cols}
                gone = [c for c in review if c.lower() not in have]
                if gone:
                    warn(where, f"review_columns not in '{d.from_}': {', '.join(gone)}")
            if getattr(d, "guards", None) and d.enabled:
                from d365tool.jobs.guards import guard_problems

                for level, msg in guard_problems(d, cols, params):
                    (err if level == "error" else warn)(where, f"guards: {msg}")
            if isinstance(d, ODataDestination) and d.etag_column and cols is not None:
                if d.etag_column.lower() not in {c.lower() for c in cols}:
                    err(where, f"etag_column '{d.etag_column}' not in '{d.from_}'")
            if d.name:
                if isinstance(
                    d, FileDestination | SqlServerDestination | DbDestination | EmailDestination
                ):
                    out = list(cols or [])
                elif isinstance(d, ODataDestination):
                    out = [c for c in (cols or []) if c not in ODATA_OUTPUT_COLUMNS]
                    out += list(ODATA_OUTPUT_COLUMNS)
                    ecols = [c for c in (cols or []) if c not in ERROR_COLUMNS]
                    ecols += list(ERROR_COLUMNS)
                    make(d.name + "_errors", ecols)
                    known[(d.name + "_errors").lower()] = None if cols is None else ecols
                elif isinstance(d, HttpDestination):
                    out = [c for c in (cols or []) if c not in HTTP_OUTPUT_COLUMNS]
                    out += list(HTTP_OUTPUT_COLUMNS)
                else:
                    rid, new = (d.output.record_id, d.output.is_new) if d.output else DEFAULT_OUTPUT
                    extras = [rid, new, *RESULT_COLUMNS]
                    low_x = {x.lower() for x in extras}
                    out = [c for c in (cols or []) if c.lower() not in low_x] + extras
                    ecols = [c for c in (cols or []) if c not in ERROR_COLUMNS] + list(
                        ERROR_COLUMNS
                    )
                    make(d.name + "_errors", ecols)
                    known[(d.name + "_errors").lower()] = None if cols is None else ecols
                make(d.name, out)
                known[d.name.lower()] = None if cols is None else out
                consts[d.name.lower()] = dict(consts.get(d.from_.lower(), {}))
    for name, src in job.sources.items():
        if isinstance(src, SqlServerSource):
            _check_pyodbc(lambda m, w=f"source {name}": warn(w, m))
    for i, a in enumerate(job.post):
        where = f"post[{i}]"
        if a.action != "delete" and not a.to:
            err(where, f"{a.action} needs `to`")
        check_location(
            a.from_, a.connection, lambda m, w=where: warn(w, m), lambda m, w=where: err(w, m)
        )
        if a.to:
            from d365tool.connectors.storage import is_remote

            to_conn = a.to_connection or (a.connection if not is_remote(a.to) else None)
            check_location(
                a.to, to_conn, lambda m, w=where: warn(w, m), lambda m, w=where: err(w, m)
            )
    if not job.local_only:
        _check_connection_writes(job, warn)
    _check_checks(job, con, known, params, err, warn)
    con.close()
    st.columns = known
    st.constants = consts
    return f, st


def _check_connection_writes(job: Job, warn: Callable[[str, str], None]) -> None:
    """What a real run would refuse: writing through a read-only data connection."""
    from d365tool import writeguard
    from d365tool.config import ConfigError, load_data_connections

    try:
        conns = load_data_connections()
    except ConfigError:
        return
    items: list[tuple[str, Any]] = [
        (destination_label(job, i), d) for i, d in enumerate(job.destinations) if d.enabled
    ]
    items += [
        (f"source {n}", s) for n, s in job.sources.items() if isinstance(s, DataverseFilesSource)
    ]
    items += [(f"post[{i}]", a) for i, a in enumerate(job.post)]
    for where, item in items:
        for name in writeguard.read_only_connections(writeguard.write_connections(item), conns):
            warn(where, writeguard.connection_note(name))


def _check_checks(
    job: Job,
    con: sqlite3.Connection,
    known: dict[str, list[str] | None],
    params: dict[str, Any],
    err: Callable[[str, str], None],
    warn: Callable[[str, str], None],
) -> None:
    """Quality checks: their table and columns exist, expressions and SQL compile."""
    from d365tool.jobs.checks import check_tables
    from d365tool.jobs.expressions import Untranslatable, compile_expression

    owned: list[tuple[str, str | None, Check]] = []
    for name, src in job.sources.items():
        owned += [(f"source {name}", c.table or name, c) for c in src.checks]
    for s in job.steps:
        owned += [(f"step {s.name}", c.table or s.name, c) for c in s.checks]
    for c in job.checks:
        if c.type != "sql" and not c.table:
            err("job checks", f"{c.label}: a job-level {c.type} check needs `table`")
            continue
        owned.append(("job checks", c.table, c))
    tables = job.tables()
    for where, table, c in owned:
        w = f"{where}: check {c.label}"
        missing = [t for t in check_tables(c, table) if t not in tables]
        if missing:
            err(w, f"unknown table(s) {', '.join(sorted(missing))}")
            continue
        cols = known.get(table.lower()) if table else None
        names = [*c.columns, *([c.column] if c.column else [])]
        if cols is not None and names:
            low = {x.lower() for x in cols}
            gone = [n for n in names if n.lower() not in low]
            if gone:
                err(w, f"column(s) not in {table}: {', '.join(gone)}")
        if c.type == "references" and c.to:
            other, _, ocol = c.to.rpartition(".")
            ocols = known.get(other.lower())
            if ocols is not None and ocol.lower() not in {x.lower() for x in ocols}:
                err(w, f"column '{ocol}' not in {other}")
        if c.type == "expression" and c.expression:
            try:
                compile_expression(c.expression, cols, params)
            except Untranslatable as e:
                err(w, f"expression: {e}")
        if c.type == "sql" and c.sql:
            if any(known.get(t) is None for t in check_tables(c, None)):
                warn(w, "not checked (a table's columns are unknown offline)")
                continue
            try:
                con.execute(f"SELECT count(*) FROM ({c.sql.strip().rstrip(';')})", params)
            except sqlite3.Error as e:
                err(w, f"sql: {e}")


def _check_driver(kind: str, warn: Callable[[str], None]) -> None:
    from d365tool.connectors.sqldb import DbError, driver

    try:
        driver(kind)
    except DbError as e:
        warn(str(e))


def _check_file_destination(
    d: FileDestination, warn: Callable[[str], None], err: Callable[[str], None]
) -> None:
    from d365tool.connectors.archive import compression_of
    from d365tool.jobs.files import needs_staging

    if not needs_staging(d):
        return
    check_location(d.path, d.connection, warn, err)
    comp = compression_of(d.path, d.compression)
    if comp and d.mode == "append":
        err(f"can't append to a {comp} archive; use mode: overwrite")


def _check_templates(d: EmailDestination, cols: list[str], err: Callable[[str], None]) -> None:
    from d365tool.connectors.email import EmailError, placeholders

    known = {"job", "date"} | ({c.lower() for c in cols} if d.mode == "per_row" else {"rows"})
    for label, text in [("subject", d.subject), ("body", d.body)] + [
        ("to", t) for t in [*d.to, *d.cc, *d.bcc]
    ]:
        try:
            names = placeholders(text)
        except EmailError as e:
            err(str(e))
            continue
        bad = [n for n in names if n.lower() not in known]
        if bad:
            err(f"{label}: unknown placeholder(s) {', '.join('{' + b + '}' for b in bad)}")


def _check_pyodbc(warn: Callable[[str], None]) -> None:
    from d365tool.connectors.sqlserver import SqlServerError, _pyodbc

    try:
        _pyodbc()
    except SqlServerError as e:
        warn(str(e))


def _fetch_entities(fetchxml: str) -> list[tuple[ET.Element, str]]:
    root = ET.fromstring(fetchxml)
    return [(e, e.get("name", "")) for e in root.iter() if e.tag in ("entity", "link-entity")]


async def check_live(job: Job, entity_of: EntityFn, structure: Structure) -> list[Finding]:
    f: list[Finding] = []
    loaded: dict[str, EntityMeta] = {}

    async def ent(name: str) -> EntityMeta | None:
        key = name.lower()
        if key not in loaded:
            m = await entity_of(key)
            if m is None:
                return None
            loaded[key] = m
        return loaded[key]

    def err(where: str, msg: str) -> None:
        f.append(Finding(level="error", where=where, message=msg))

    def warn(where: str, msg: str) -> None:
        f.append(Finding(level="warning", where=where, message=msg))

    others = sorted(job.profiles() - {job.profile or ""})
    if others:
        warn(
            "job",
            f"profile overrides ({', '.join(others)}) are checked against the job profile's "
            "metadata",
        )
    for name, src in job.sources.items():
        where = f"source {name}"
        if isinstance(src, DataverseChangesSource | DataverseAuditSource):
            m = await ent(src.entity)
            if m is None:
                err(where, f"no entity '{src.entity}'")
                continue
            attrs = src.columns if isinstance(src, DataverseChangesSource) else src.attributes
            for a in attrs:
                if m.attribute(a) is None:
                    err(where, f"{m.logical_name} has no attribute '{a.lower()}'")
            if isinstance(src, DataverseChangesSource):
                if m.change_tracking_enabled is False:
                    err(where, f"change tracking is not enabled on {m.logical_name}")
                elif m.change_tracking_enabled is None:
                    warn(where, f"unknown whether {m.logical_name} tracks changes")
            continue
        if isinstance(src, DataverseMetadataSource):
            for e in src.entities:
                if await ent(e) is None:
                    err(where, f"no entity '{e}'")
            continue
        if isinstance(src, DataverseFilesSource):
            from d365tool.connectors.dvfiles import FilesError, file_columns

            m = await ent(src.entity)
            if m is None:
                err(where, f"no entity '{src.entity}'")
                continue
            try:
                file_columns(m, src.columns)
            except FilesError as e:
                err(where, str(e))
            continue
        if not isinstance(src, DataverseSource):
            continue
        if src.sql:
            for t in sorted(sql_tables(src.sql)):
                await ent(t)
            try:
                translate(src.sql, InMemoryMetadata(list(loaded.values())))
            except (SqlTranslationError, KeyError) as e:
                err(where, f"SQL: {e}")
            continue
        try:
            nodes = _fetch_entities(src.fetchxml or "")
        except ET.ParseError:
            continue
        root_meta = None
        by_alias: dict[str, Any] = {}
        for el, ename in nodes:
            if el.tag == "link-entity":
                # `entityname` names a link by its alias, or by its name when unaliased.
                key = (el.get("alias") or ename).lower()
                if el.get("alias") or key not in by_alias:
                    by_alias[key] = await ent(ename)
        for el, ename in nodes:
            m = await ent(ename)
            if m is None:
                err(where, f"no entity '{ename}'")
                continue
            if el.tag == "entity":
                root_meta = m
            else:
                lt = " ".join((el.get("link-type") or "inner").lower().split())
                if lt not in FETCH_LINK_TYPES:
                    err(where, f"link-entity {ename}: unknown link-type '{lt}'")
            for a in el.findall("attribute"):
                an = (a.get("name") or "").lower()
                if an and m.attribute(an) is None:
                    err(where, f"{ename} has no attribute '{an}'")
            # Only this element's own filters: conditions inside nested link-entities belong
            # to those entities, and `entityname` points a condition at an aliased link.
            for c in _own_conditions(el):
                an = (c.get("attribute") or "").lower()
                if not an:
                    continue
                target, tname = m, ename
                if c.get("entityname"):
                    tname = c.get("entityname", "")
                    if tname.lower() not in by_alias:
                        err(where, f"condition {an}: no link-entity has the alias '{tname}'")
                        continue
                    target = by_alias[tname.lower()]
                    if target is None:
                        continue
                if target.attribute(an) is None:
                    owner = getattr(target, "logical_name", tname)
                    err(where, f"{owner} has no attribute '{an}' (condition)")
            # A link-entity inside this element's filter (any, not any, ...) joins to it too.
            for link in _own_links(el):
                to = (link.get("to") or "").lower()
                if to and m.attribute(to) is None:
                    err(
                        where,
                        f"link-entity {link.get('name')}: {ename} has no attribute '{to}' (to)",
                    )
            if el.tag == "link-entity":
                if m.attribute(el.get("from", "")) is None:
                    err(where, f"link-entity {ename}: no attribute '{el.get('from')}'")
        if src.key_filter and root_meta is not None:
            if root_meta.attribute(src.key_filter.attribute) is None:
                err(
                    where,
                    f"key_filter: {root_meta.logical_name} has no attribute "
                    f"'{src.key_filter.attribute}'",
                )

    for i, d in enumerate(job.destinations):
        if not isinstance(d, DataverseDestination) or not d.enabled:
            continue
        where = destination_label(job, i)
        m = await ent(d.entity)
        if m is None:
            err(where, f"no entity '{d.entity}'")
            continue
        if d.match.key_name:
            names = {k.logical_name.lower() for k in m.keys}
            if d.match.key_name.lower() not in names:
                err(
                    where,
                    f"no alternate key '{d.match.key_name}' on {m.logical_name}; keys: "
                    f"{', '.join(sorted(names)) or 'none'}",
                )
        cols = structure.columns.get(d.from_.lower())
        if cols is None:
            warn(where, "input columns unknown offline; attribute checks only")
            for attr in d.columns:
                if m.attribute(attr) is None:
                    err(where, f"{m.logical_name} has no attribute '{attr}'")
            continue
        try:
            wm = build_write_mapping(d, cols)
        except MappingError:
            continue
        write_cols = cols + [c for c in wm.synthetic if c not in cols]
        try:
            bindings = resolve_columns(wm.spec, m, write_cols)
            for w in check_action(wm.spec, m):
                warn(where, w)
            for t in sorted(lookup_targets(bindings) | related_entities(wm.spec, m)):
                if await ent(t) is None:
                    err(where, f"entity '{t}' (a lookup target or related entity) doesn't exist")
            bind_targets(bindings, InMemoryMetadata(list(loaded.values())))
            if wm.spec.match.duplicate_rule:
                # The rule itself is read at run time; check the rest of the mapping.
                match = wm.spec.match
                warn(where, f"duplicate rule '{match.duplicate_rule}' is checked at run time")
            else:
                match = resolve_match(wm.spec, m, bindings)
            for w in check_writable(wm.spec, match, bindings, m):
                warn(where, w)
        except (WriteSpecError, KeyError) as e:
            err(where, str(e).strip("'\""))
            continue
        consts = structure.constants.get(d.from_.lower(), {})
        for b in bindings:
            places = field_decimals(b.attr)
            if places is not None and b.source is not None:
                fixed: Any = wm.constants.get(b.source)
                if fixed is None:
                    fixed = consts.get(wm.copies.get(b.source, b.source).lower())
                try:
                    over = fixed is not None and decimal_places(fixed) > places
                except (TypeError, ValueError):
                    over = False
                if over:
                    what = {
                        "stop": "a run stops before writing (precision: stop)",
                        "warn": f"Dynamics stores it as {stored_number(fixed, places)}",
                        "round": f"it is written as {stored_number(fixed, places)}",
                    }[d.options.precision]
                    warn(
                        where,
                        f"{b.attr.logical_name} keeps {places} decimals in this environment; "
                        f"the value {fixed} has more: {what}",
                    )
            if b.attr.attribute_type not in OPTION_TYPES or b.source is None:
                continue
            if b.settings.on_unknown != "error":
                continue
            value: Any = wm.constants.get(b.source)
            if value is None:
                value = consts.get(wm.copies.get(b.source, b.source).lower())
            if value is None:
                continue
            try:
                option_value(b.attr, value)
            except CoercionError as e:
                err(where, e.message)
    return f


def _has_odata(job: Job) -> bool:
    return any(isinstance(s, ODataSource) for s in job.sources.values()) or any(
        isinstance(d, ODataDestination) for d in job.destinations
    )


async def check_odata(job: Job, entity_of: ODataEntityFn, structure: Structure) -> list[Finding]:
    """Entities, fields and keys of `fo` / `bc` sources and destinations."""
    from d365tool.config import ConfigError
    from d365tool.connectors.odataquery import parse_select, query_tables
    from d365tool.sql.errors import SqlTranslationError as SqlError

    f: list[Finding] = []

    def err(where: str, msg: str) -> None:
        f.append(Finding(level="error", where=where, message=msg))

    def warn(where: str, msg: str) -> None:
        f.append(Finding(level="warning", where=where, message=msg))

    async def ent(where: str, profile: str | None, kind: str, name: str) -> Any:
        try:
            m = await entity_of(profile, kind, name)
        except ConfigError as e:
            err(where, str(e))
            return None
        if m is None:
            err(where, f"no entity '{name}'")
        return m

    def fields(where: str, m: Any, names: list[str], what: str = "field") -> None:
        for n in names:
            if m.prop(n) is None:
                err(where, f"{m.name} has no {what} '{n}'")

    for name, src in job.sources.items():
        if not isinstance(src, ODataSource):
            continue
        where = f"source {name}"
        if src.entity:
            m = await ent(where, src.profile, src.type, src.entity)
            if m is not None:
                fields(where, m, src.select)
            continue
        try:
            tables = query_tables(parse_select(src.sql or ""))
        except SqlError as e:
            err(where, str(e))
            continue
        for t in tables:
            await ent(where, src.profile, src.type, t)

    for i, d in enumerate(job.destinations):
        if not isinstance(d, ODataDestination) or not d.enabled:
            continue
        where = destination_label(job, i)
        if not d.entity and getattr(d, "service", None):
            # Business Central web services aren't in the API $metadata; checked at run time.
            continue
        m = await ent(where, d.profile, d.type, d.entity)
        if m is None:
            continue
        fields(where, m, list(d.columns))
        fields(where, m, d.keys, "key field")
        if d.action != "create" and not (d.keys or m.keys):
            err(where, f"{m.name} has no key; give `keys`")
        keys = d.keys or m.keys
        written = {c.lower() for c in d.columns}
        cols = structure.columns.get(d.from_.lower())
        if not d.columns and cols is not None:
            written = {c.lower() for c in cols if m.prop(c) is not None}
            if not written:
                err(where, f"no column of '{d.from_}' is named like a field of {m.name}")
        if d.action != "create" and (d.columns or cols is not None):
            gone = [k for k in keys if k.lower() not in written]
            if d.type == "fo":
                gone = [k for k in gone if k.lower() != "dataareaid"]
            if gone:
                err(where, f"key field(s) not written: {', '.join(gone)}")
        if d.type == "fo" and m.has_data_area and "dataareaid" not in written:
            warn(
                where,
                "dataAreaId is not mapped; the profile's company (or the user's "
                "default company) applies",
            )
        ro = [n for n in (d.columns or {}) if (p := m.prop(n)) is not None and p.read_only]
        if ro and d.action != "delete":
            warn(where, f"read-only field(s) written: {', '.join(ro)}")
    return f


def default_odata_entity_of(job: Job) -> ODataEntityFn:
    """Read metadata through the configured profiles (cached in their stores)."""
    from d365tool.config import ConfigError, ProfileKind, get_profile
    from d365tool.connectors.odata import open_client
    from d365tool.metadata.models import UnknownEntityError
    from d365tool.metadata.odata import ODataMetadataCache
    from d365tool.store import open_store

    async def entity_of(profile: str | None, kind: str, name: str) -> Any:
        pname = profile or job.profile
        if not pname or pname.strip() == PLACEHOLDER_PROFILE:
            raise ConfigError(f"set `profile:` to a {kind} profile")
        resolved, prof = get_profile(pname)
        if prof.kind != ProfileKind(kind):
            raise ConfigError(f"profile '{resolved}' is not a {kind} profile")
        with open_store(resolved) as store:
            async with open_client(prof) as client:
                try:
                    return await ODataMetadataCache(client, store).get(name)
                except UnknownEntityError:
                    return None

    return entity_of


async def validate_job(
    job: Job,
    *,
    base_dir: Path | None = None,
    vars: dict[str, Any] | None = None,
    entity_of: EntityFn | None = None,
    odata_entity_of: ODataEntityFn | None = None,
) -> list[Finding]:
    """Offline structure checks, plus metadata checks when `entity_of` is given (and for
    `fo` / `bc` parts, through `odata_entity_of` or the configured profiles)."""
    findings, st = check_structure(job, base_dir=base_dir, vars=vars)
    blocked = any(x.where == "job" and x.level == "error" for x in findings)
    if entity_of is not None and not blocked:
        findings += await check_live(job, entity_of, st)
    if (entity_of is not None or odata_entity_of is not None) and not blocked and _has_odata(job):
        findings += await check_odata(job, odata_entity_of or default_odata_entity_of(job), st)
    return findings


class StepSql(BaseModel):
    """What a step runs: SQL (its own, or compiled from a transform) or a script."""

    name: str
    kind: str
    sql: str | None = None
    note: str | None = None


def explain_step(step: Any, structure: Structure, vars: dict[str, Any] | None = None) -> StepSql:
    out = StepSql(name=step.name, kind=step.kind)
    if step.script is not None:
        src = step.script.file or "inline code"
        if step.script.language != "python":
            lang = "VB.NET" if step.script.language == "vb" else "C#"
            out.note = f"{lang} script ({src}); runs with the .NET script host"
        else:
            out.note = f"Python script ({step.script.mode} mode, {src}); runs in a separate process"
        return out
    if step.sql is not None:
        out.sql = step.sql
        return out

    def columns(t: str) -> list[str] | None:
        return structure.columns.get(t.lower())

    try:
        out.sql = compile_step(step, columns, vars).sql()
    except NeedColumns as e:
        out.note = f"{e}; the SQL is generated once they are (preview the input, or list them)"
    except CompileError as e:
        out.note = f"does not compile: {e}"
    return out


def explain_steps(
    job: Job, *, base_dir: Path | None = None, vars: dict[str, Any] | None = None
) -> list[StepSql]:
    """The SQL every step runs, in job order (transforms compiled against the columns the
    offline check finds)."""
    _, st = check_structure(job, base_dir=base_dir, vars=vars)
    names = {**row_count_vars(job), **job.vars, **(vars or {})}
    return [explain_step(s, st, names) for s in job.steps]


FETCH_LINK_TYPES = (
    "inner", "outer", "any", "not any", "all", "not all", "exists", "in",
    "matchfirstrowusingcrossapply",
)  # fmt: skip


def _own_links(el: ET.Element) -> list[ET.Element]:
    """Link-entities joined to `el`: its children and those inside its own filters."""
    out = list(el.findall("link-entity"))

    def walk(f: ET.Element) -> None:
        for child in f:
            if child.tag == "link-entity":
                out.append(child)
            elif child.tag == "filter":
                walk(child)

    for f in el.findall("filter"):
        walk(f)
    return out


def _own_conditions(el: ET.Element) -> list[ET.Element]:
    """Conditions in `el`'s own filters, not those of nested link-entities."""
    out: list[ET.Element] = []

    def walk(node: ET.Element) -> None:
        for child in node:
            if child.tag == "link-entity":
                continue
            if child.tag == "condition":
                out.append(child)
            walk(child)

    walk(el)
    return out
