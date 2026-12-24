"""Run a job: sources into a per-run SQLite database, SQL steps, then destinations.

Each run gets a log folder `<logs>/<job>/<run id>/` holding `job.sqlite` (every source,
step and destination table, for inspection), `run.log` (each line names the node it was
written at), `destinations.csv`, `report.json` (status "running" until the end, rewritten
after each node), the incident trace `events.jsonl` and `progress.json` (`jobs.journal`),
`dryrun.md` for dry runs, and one sub-folder of write logs per Dataverse destination.
A named destination's written rows become a table that later steps read (`SavedRecordId`,
`IsNew`, `_result`, `_error` added), and its failed rows land in `<name>_errors`.

Resilience (`Job.resilience`): the clients retry 429 / 5xx / 408 / dropped connections
(`client.RetryPolicy`); a Dataverse source page that still fails because the service is
unavailable is asked for again (same paging cookie) for up to `outage_wait` seconds, as is
a write batch (`write.engine`). A stall watchdog warns when nothing progressed for
`stall_warning` seconds, naming the request the run waits on.

A dry run reads Dataverse for real but only plans writes: for its duration every client
it uses refuses writes (as in a local-only run), and business logic is never switched off.
Records a create would make get placeholder ids (`PLACEHOLDER_PREFIX`) so chained
destinations can still be planned. HTTP and SQL Server destinations are not contacted in a
dry run.

Every dry run writes a change file (`write.changes`) per Dataverse, F&O and Business Central
destination with the proposed changes (`... (dry run).csv`); for a Dataverse destination it
also reads the current values of the records it would change (`write.compare`, unless the job
says `compare: false`) and sets them beside the new ones. A job with `change_files: true` also
writes one on every real run: what was sent with each row's result. Every change file is also
copied to the run's `changes/` folder, so run history keeps each run's files, and a run that
wrote change files gets one review workbook of them all (`jobs.review`, `review.xlsx` in the
run folder, a copy next to the change files).

A real run whose job writes to a read-only environment (its own profile, a destination's
`profile:`, an F&O or Business Central profile) runs as a dry run instead (`dry_reason`
"read_only"): nothing is written and the report says so.

Every dry run also keeps its reviewed plan in its run folder; a real run with
`RunOptions.apply_dry_run` writes exactly that plan instead of reading the sources again,
each record only if unchanged since the dry run read it (`jobs.reviewed`,
`jobs.reviewed_run`). `write_if_unchanged` gives normal real runs the same check.

A local-only run (`Job.local_only`, `RunOptions.local_only`) never changes data in
Dataverse, F&O or Business Central: its clients refuse every write whatever the profile
allows, their destinations are planned like a dry run (placeholder ids included) and each
writes a change file (`write.changes`) to the job's `changes_folder`. File destinations and
file actions run for real; HTTP, email and database destinations and remote file targets are
skipped (not local files). Business logic is never switched off.

Sources and Dataverse destinations may name another `profile:` (environment-to-environment
copies); each extra profile gets its own client, store and metadata for the run. `fo` / `bc`
sources and destinations (Finance & Operations, Business Central) use the profile they name,
or the job's own, which must be of that kind; their writes need `allow_writes` on it.
A `dataverse_changes` source's delta token is saved only when the whole job succeeds
(status ok) and never in a dry run; `RunOptions.full` ignores the stored token.

Run control (`jobs.execution`): the runner calls `control.gate(node)` before every unit of
work and reports through `control.emit`. Node ids: `source:<name>` (then
`source:<name>/page:<n>` before each further page), `step:<name>`, `check:<table>`,
`dest:<name or index>` (then `dest:<id>/plan:<n>` before planning each chunk and
`dest:<id>/chunk:<n>/batch:<i>` before each batch), `post:<index>`. A breakpoint on the
plain node id holds once, at the start of that node; pause and stop act at every gate.

Checkpoints (key -> data), so a stopped, failed or interrupted run continues where it was
(`run_job(..., resume_from=run_id)`, `d365 run JOB --resume ID`):

- `source:<name>`: `done`, `rows`, `info`, `hash`; while a Dataverse source is still
  paging also `text` / `page` / `cookie` / `columns` of the last staged page;
- `step:<name>`: `done`, `tables` (row counts), `content` (hash of the rows), `vars`;
- `dest:<id>/plan`: the chunk plans (`plan_id`, `rows`, `offset`) and the planned report;
- `dest:<id>/chunk:<n>`: `done`, `plan_id`, `write_run_id` (batches inside a chunk are
  checkpointed by the write engine, `write_checkpoints`, with per-row outcomes in
  `write_ops`); `dest:<id>`: `done` and the final report;
- `post:<index>`: `done`.

Each done node also stores a `hash` of its definition and the job vars; resuming refuses a
job whose done work changed unless forced, and then redoes the changed nodes and every node
after them that reads their tables. The staging database (`job.sqlite`) is reused as is.

Big data: Dataverse sources stream page by page into SQLite; a Dataverse destination reads
its input with a cursor in chunks of `RunOptions.chunk_rows` rows, plans each chunk (plans
are kept in the profile store), then executes them, so memory stays bounded by the chunk
size. Other sources and destinations still hold their rows in memory.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import threading
import time
import traceback
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from datetime import time as dtime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from pydantic import BaseModel, Field

from d365tool import fetchpaging, runas, trace, writeguard
from d365tool.asyncutil import finish
from d365tool.client import (
    MORE_RECORDS_KEY,
    PAGING_COOKIE_KEY,
    RETRY_FIELDS,
    DataverseClient,
    DataverseError,
    RetryPolicy,
    _extract_cookie,
    is_transient,
)
from d365tool.config import ConfigError, Profile, ProfileKind
from d365tool.connectors import dataverse as dvconn
from d365tool.connectors import http as httpconn
from d365tool.connectors import jsonpath, odatawrite, sqldb, sqlserver
from d365tool.connectors.bc import read as bcread
from d365tool.connectors.bc import write as bcwrite
from d365tool.connectors.fo import read as foread
from d365tool.connectors.storage import StorageContext, StorageError
from d365tool.jobs import dvsource, quality
from d365tool.jobs.checks import CheckResult, check_tables, run_check
from d365tool.jobs.compile import NeedColumns
from d365tool.jobs.control import StoreRunControl, mark_interrupted
from d365tool.jobs.execution import LocalRunControl, RunControl, RunEvent, RunState, RunStopped
from d365tool.jobs.files import (
    FILE_COLUMN,
    FILE_SOURCES,
    DryRunInput,
    FileError,
    file_target,
    infer_kind,
    iter_file_source,
    member_name,
    missing_types,
    needs_staging,
    path_key,
    target_label,
    write_csv,
    write_csv_batches,
    write_xlsx_batches,
)
from d365tool.jobs.guard_run import GuardRun, RowGuards, guard_notes, held_result, held_rows
from d365tool.jobs.guards import GUARD_CODES, HELD
from d365tool.jobs.journal import Journal, exception_fields
from d365tool.jobs.mapping import MappingError, build_write_mapping, option_warnings
from d365tool.jobs.models import (
    AUDIT_OPERATIONS,
    DEFAULT_CHANGES_FOLDER,
    DELETED_COLUMNS,
    DELETED_SUFFIX,
    ERROR_COLUMNS,
    ERRORS_SUFFIX,
    HTTP_OUTPUT_COLUMNS,
    ODATA_OUTPUT_COLUMNS,
    Check,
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
    ODataDestination,
    ODataSource,
    SqlServerDestination,
    SqlServerSource,
    XmlDestination,
    lists_exceptions,
    url_columns,
)
from d365tool.jobs.revert_run import RevertCapture
from d365tool.jobs.reviewed_run import ReviewedRun
from d365tool.jobs.runstats import ProgressThrottle
from d365tool.jobs.script import ScriptControl, ScriptPaused, ScriptStopped
from d365tool.jobs.sqlfuncs import connect, set_run_info
from d365tool.jobs.steps import StepError, execute_step
from d365tool.jobs.transforms import table_ref
from d365tool.jobs.writecheck_run import WriteChecks, stored_differently
from d365tool.metadata.cache import MetadataCache
from d365tool.metadata.models import EntityMeta, MetadataProvider, UnknownEntityError
from d365tool.oscompat import FileLock, atomic_output, atomic_write_text, safe_name, user_path
from d365tool.pacing import (
    connection_pacing,
    paced_batch_size,
    paced_concurrency,
    paced_write_options,
)
from d365tool.pacing import describe as describe_pace
from d365tool.revert.data import REVERT_FILE
from d365tool.sql import SqlTranslationError, translate
from d365tool.store import Store
from d365tool.write import logic
from d365tool.write.changes import (
    CHANGES_DIR,
    DRY_RUN_SUFFIX,
    PLACEHOLDER_PREFIX,
    ChangeFile,
    DataverseChanges,
    ODataChanges,
)
from d365tool.write.changes import change_paths as _change_paths
from d365tool.write.coerce import is_empty
from d365tool.write.compare import READ_CONCURRENCY, CompareError, CurrentValues, column_attrs
from d365tool.write.engine import (
    RunResult,
    WriteGuardError,
    execute_plan,
    load_plan_data,
    plan_write,
    resume_run,
    retract_rows,
)
from d365tool.write.executor import CHANGED, RESULT, WRITTEN_RESULTS
from d365tool.write.inputkeys import InputKeys
from d365tool.write.lookups import LookupCache
from d365tool.write.precision import stored_values
from d365tool.write.prepare import STATE_ATTRS, WriteSpecError, stats_warnings

DEFAULT_OUTPUT = ("SavedRecordId", "IsNew")
RESULT_COLUMNS = ("_result", "_error")
RESULT_OPS = {res: op.value for op, res in RESULT.items()}
PLACEHOLDER_OPS = ("would_create", "would_update", "would_upsert")
# The summary a local-only run writes to its run folder (like a dry run's dryrun.md).
LOCAL_ONLY_REPORT = "localonly.md"
CHOICE_TYPES = ("picklist", "state", "status", "multiselectpicklist", "boolean")
SHOW_INVALID = 20
SHOW_SAMPLES = 3
CHUNK_ROWS = 10_000
STAGE_ROWS = 5_000
# Hidden staging columns holding a source's sort values until it is sorted locally.
_SORT_PREFIX = "__d365sort_"
# Plans of a job run stay valid this long, so a stopped run can be resumed later.
JOB_PLAN_TTL = 30 * 86400.0
FINAL_STATE = {
    "ok": RunState.SUCCEEDED,
    "planned": RunState.SUCCEEDED,
    "completed_with_errors": RunState.SUCCEEDED,
    "failed": RunState.FAILED,
    "stopped": RunState.STOPPED,
    "interrupted": RunState.INTERRUPTED,
}


def placeholder(n: int) -> str:
    return f"{PLACEHOLDER_PREFIX}{n:012x}"


def is_placeholder(v: Any) -> bool:
    return isinstance(v, str) and v.lower().startswith(PLACEHOLDER_PREFIX)


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class JobRefused(Exception):
    """The job can't run as asked (problems, disabled, read-only profile, ...)."""


class _Stop(Exception):
    pass


AnyDestination = (
    DataverseDestination | FileDestination | HttpDestination | SqlServerDestination
) | ODataDestination
# profile name -> (profile, client, store) for sources / destinations with `profile:`.
ConnectFn = Callable[[str], tuple[Profile, DataverseClient, Store]]
# profile name -> (profile, F&O / Business Central client, store).
ODataConnectFn = Callable[[str], tuple[Profile, Any, Store]]


def connect_profile(name: str) -> tuple[Profile, DataverseClient, Store]:
    """Client and store for a profile named by a `profile:` override."""
    from d365tool.auth import build_token_provider
    from d365tool.config import get_profile
    from d365tool.store import open_store

    resolved, prof = get_profile(name)
    client = DataverseClient(prof, token_provider=build_token_provider(prof))
    return prof, client, open_store(resolved)


@dataclass
class ODataConn:
    """One F&O or Business Central environment the run talks to."""

    name: str
    profile: Profile
    client: Any
    store: Store
    owned_store: bool = True

    @property
    def cache(self) -> Any:
        from d365tool.metadata.odata import ODataMetadataCache

        if not hasattr(self, "_cache"):
            self._cache = ODataMetadataCache(self.client, self.store)
        return self._cache


@dataclass
class Conn:
    """One environment the run talks to."""

    name: str
    profile: Profile
    client: DataverseClient
    store: Store
    cache: MetadataCache | None
    lookup_cache: LookupCache
    owned: bool = False


def delta_key(profile_name: str, job: str, source: str) -> str:
    """Store `kv` key of a change-tracking source's delta token."""
    return f"delta:{profile_name}:{job}:{source}"


@dataclass
class RunOptions:
    dry_run: bool = False
    strict: bool = False
    vars: dict[str, Any] = field(default_factory=dict)
    max_records: int | None = None
    force: bool = False
    log_root: Path | None = None
    # Relative file paths in the job resolve against this (normally the job file's folder).
    base_dir: Path | None = None
    # Change-tracking sources ignore their stored delta token and read everything.
    full: bool = False
    # Rows a Dataverse destination plans and executes at a time (bounds memory).
    chunk_rows: int = CHUNK_ROWS
    # Count Dataverse source rows first (FetchXML aggregate; capped by the service) so
    # progress events carry a total.
    count_rows: bool = False
    # Never write to Dataverse / F&O / Business Central (also when the job doesn't say so).
    local_only: bool = False
    # Why a run asked for as a real one is a dry run ("read_only": an environment it
    # writes to doesn't allow writes).
    dry_reason: str | None = None
    # Write exactly what this dry run reviewed (`jobs.reviewed`), with the change check,
    # instead of reading the sources again.
    apply_dry_run: int | None = None
    # Write again the failed and unsent rows of this run that applied a dry run.
    retry_failed: int | None = None
    # Hours a dry run can be applied after it finished (None: the job's `apply_max_age`).
    apply_max_age: float | None = None
    # A dry run inside a flow dry run: the dry-run copies (`dry_run_copy`) earlier tasks of
    # that flow run made, by the real file's `path_key`. A file source of one of those files
    # reads the copy. None: not in a flow dry run.
    dry_run_inputs: dict[str, DryRunInput] | None = None


class DestinationReport(BaseModel):
    index: int
    label: str
    type: str
    target: str
    action: str | None = None
    status: str = "not_run"
    rows_in: int = 0
    rows_selected: int = 0
    counts: dict[str, int] = Field(default_factory=dict)
    invalid: int = 0
    skipped: int = 0
    unchanged: int = 0
    failed: int = 0
    written: int = 0
    null_keys: int = 0
    first_invalid: list[dict[str, Any]] = Field(default_factory=list)
    samples: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    placeholders_made: int = 0
    placeholder_rows: int = 0
    plan_id: str | None = None
    write_run_id: int | None = None
    log_dir: str | None = None
    output_table: str | None = None
    # Every write run of the destination (one per chunk).
    write_run_ids: list[int] = Field(default_factory=list)
    chunks: int = 0
    # input = filtered + written + unchanged + skipped + rejected (+ not_sent); see
    # JobRunner._reconcile.
    reconciliation: dict[str, int] = Field(default_factory=dict)
    reconciled: bool | None = None
    verify: dict[str, Any] | None = None
    # Values cleaned, cut or left out while planning (write.prepare STAT_*).
    value_stats: dict[str, int] = Field(default_factory=dict)
    # Plug-in steps, workflows and auditing switched off while writing (or, in a dry run,
    # that would be).
    logic_off: list[str] = Field(default_factory=list)
    # The change file and rejected-rows file written (local-only runs, `change_files`),
    # and their rows.
    change_file: str | None = None
    change_rows: int = 0
    rejected_file: str | None = None
    rejected_rows: int = 0
    # The change file's key columns (the review workbook puts them first), and its context
    # columns (`review_columns`, shown after the key).
    change_keys: list[str] = Field(default_factory=list)
    change_context: list[str] = Field(default_factory=list)
    # Before -> after (`write.compare`): whether the current values were read, the rows
    # where some value differs and those where none does, and how long the reads took.
    compared: bool = False
    changed_rows: int = 0
    unchanged_rows: int = 0
    compare_seconds: float | None = None
    # A file destination's local file: the one written, or in a dry run its preview in the
    # run folder (`output_preview`).
    output_file: str | None = None
    output_preview: bool = False
    # `dry_run_copy`: the copy a dry run wrote next to the real file, and the real file.
    dry_run_copy: str | None = None
    real_path: str | None = None
    # Change check (`write_if_unchanged`, applied dry runs): rows not written because their
    # record changed since it was read, and the file listing them.
    changed_since_review: int = 0
    changed_file: str | None = None
    # Guards (`jobs.guards`): each rule's result (`RuleStat.as_dict`), the rows they held
    # back and clamped, and whether one stops a real run.
    guards: list[dict[str, Any]] = Field(default_factory=list)
    held_by_guard: int = 0
    guard_clamped: int = 0
    guard_stop: bool = False
    # The destination's description, and whether its file lists exceptions to follow up
    # (`exception_list`, or a description that says so): the review workbook's Read me.
    description: str | None = None
    exception_list: bool = False
    # Number precision (`jobs.writecheck_run`): per column, the planned values with more
    # decimals than it keeps (`precision.Finding.as_dict`), the destination's
    # `options.precision` and whether it stops a real run.
    precision: list[dict[str, Any]] = Field(default_factory=list)
    precision_mode: str | None = None
    precision_stop: bool = False
    # Read back after a real run wrote (`options.verify_writes`): {"verified", "differ",
    # "not_found", "error", "file", "examples"}; None when not read back.
    read_back: dict[str, Any] | None = None

    @property
    def stored_differently(self) -> int:
        return int((self.read_back or {}).get("differ") or 0)


class JobReport(BaseModel):
    job: str
    profile: str
    dry_run: bool
    run_id: int
    status: str = "running"
    log_dir: str
    database: str
    started_at: float
    finished_at: float | None = None
    vars: dict[str, Any] = Field(default_factory=dict)
    sources: dict[str, dict[str, Any]] = Field(default_factory=dict)
    steps: dict[str, int] = Field(default_factory=dict)
    destinations: list[DestinationReport] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    # File actions (`post:`) done, or planned in a dry run.
    post: list[str] = Field(default_factory=list)
    checks: list[CheckResult] = Field(default_factory=list)
    # Profile steps: step -> profile (d365tool.jobs.profiling).
    profiles: dict[str, Any] = Field(default_factory=dict)
    # Run this one continued (`resume_from`), and the nodes skipped as already done.
    resumed: bool = False
    skipped_nodes: list[str] = Field(default_factory=list)
    # Nothing was written to Dataverse / F&O / Business Central; see `change_files`.
    local_only: bool = False
    change_files: list[str] = Field(default_factory=list)
    # The profile's Run as user (`{"id", "name"}`), when set.
    acting_as: dict[str, str] | None = None
    # A run asked for as a real one that ran dry, and why ("read_only"); the read-only
    # profiles it would have written to.
    dry_reason: str | None = None
    read_only: list[str] = Field(default_factory=list)
    environment_url: str | None = None
    # Environment mismatches a real run would be refused for (`jobs.envguard`); a dry run
    # still runs and shows them.
    environment_errors: list[str] = Field(default_factory=list)
    # The review workbook (`jobs.review`) in the run folder, and its copy next to the change
    # files.
    review_file: str | None = None
    review_copy: str | None = None
    # Source -> how many of its rows reached a destination's input (`jobs.rowusage`).
    row_usage: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # The dry run whose reviewed plan this run wrote (`jobs.reviewed`), and the run whose
    # failed rows it wrote again (--retry-failed).
    applied_from: int | None = None
    retry_of: int | None = None
    # Sources that read a dry-run copy an earlier task of the flow dry run made instead of
    # the real file: {"source", "path", "copy", "task", "note"}.
    dry_run_inputs: list[dict[str, str]] = Field(default_factory=list)
    # Whether the run can be reverted (`revert.status`): {"available", "reason",
    # "reverted_by"}; None for a dry run.
    revert: dict[str, Any] | None = None
    # What the job does, for the review workbook's Read me (`description`, `review_notes`).
    description: str | None = None
    review_notes: list[str] = Field(default_factory=list)

    @property
    def changed_since_review(self) -> int:
        return sum(d.changed_since_review for d in self.destinations)

    @property
    def held_by_guard(self) -> int:
        return sum(d.held_by_guard for d in self.destinations)

    @property
    def stored_differently(self) -> int:
        """Records read back after writing that hold a value other than the one sent."""
        return sum(d.stored_differently for d in self.destinations)

    @property
    def ok(self) -> bool:
        return not self.errors and self.status in ("ok", "planned")

    @property
    def reconciled(self) -> bool | None:
        """True when every destination accounted for every input row (None: none checked)."""
        flags = [d.reconciled for d in self.destinations if d.reconciled is not None]
        return all(flags) if flags else None

    def totals(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for d in self.destinations:
            for k, v in d.counts.items():
                out[k] = out.get(k, 0) + v
        return out


def destination_label(job: Job, i: int) -> str:
    d = job.destinations[i]
    return d.name or d.description or f"destinations[{i}]"


def preflight(job: Job, profile_name: str, profile: Profile, options: RunOptions) -> list[str]:
    """Refuse jobs that must not run; return warnings for those that may."""
    problems = job.problems()
    if problems:
        raise JobRefused("the job has problems:\n- " + "\n- ".join(problems))
    todos = [f"{t.component}: {t.reason}" for t in job.todo]
    todos += [f"step {s.name}: {t}" for s in job.steps for t in s.todo]
    todos += [
        f"{destination_label(job, i)}: {t}"
        for i, d in enumerate(job.destinations)
        if d.enabled
        for t in d.todo
    ]
    if todos:
        raise JobRefused("the job has unfinished TODOs:\n- " + "\n- ".join(todos))
    from d365tool.jobs import envguard

    found = envguard.run_mismatches(
        job, profile_name, base_dir=options.base_dir, run_config=profile
    )
    block = envguard.blocking(job, found)
    if block and not options.dry_run:
        raise JobRefused(envguard.refusal(job, block))
    warnings = [f"{m.message} (allowed: {envguard.OPT_IN})" for m in envguard.allowed(job, found)]
    if not job.enabled:
        if not options.force:
            raise JobRefused(f"job '{job.job}' is disabled (enabled: false); pass --force")
        warnings.append("job is disabled (enabled: false); running because of --force")
    # A real run that writes to a read-only profile runs as a dry run (JobRunner).
    if job.after:
        warnings.append(
            f"this job runs after {', '.join(job.after)}; the runner doesn't order jobs, "
            "so run those first"
        )
    return warnings


def writes_here(job: Job) -> bool:
    """Whether the job writes to Dataverse through its own profile. Only that needs
    allow_writes on it: jobs that read Dataverse and write files, SQL Server or HTTP run on a
    read-only profile. Destinations with a `profile:` override and F&O / Business Central
    destinations are checked against their own profiles (`JobRunner._check_profiles`)."""
    return any(
        isinstance(d, DataverseDestination) and d.enabled and not d.profile
        for d in job.destinations
    )


def read_only_notice(rep: Any, review: bool = True) -> str:
    """What a run that became a dry run because an environment is read-only says (with the
    review workbook's path unless `review` is false)."""
    names = list(getattr(rep, "read_only", None) or [rep.profile])
    url = getattr(rep, "environment_url", None)
    where = ", ".join(names)
    if url and len(names) == 1 and names[0] == rep.profile:
        where += f" ({url})"
    path = getattr(rep, "review_file", None) if review else None
    what = "Environment" if len(names) == 1 else "Environments"
    verb = "is" if len(names) == 1 else "are"
    return f"{what} {where} {verb} read-only, so this ran as a dry run. Nothing was written." + (
        f" Review: {path}" if path else ""
    )


_IDENT = re.compile(r'"((?:[^"]|"")+)"|\[([^\]]+)\]|([A-Za-z_][\w.]*)')


def param_columns(d: DataverseDestination) -> list[str]:
    """Input columns a destination's action parameters read."""
    p = d.params
    cols = [
        p.subordinate,
        p.principal,
        p.principal_type_from,
        p.access_from,
        p.fetchxml_from,
        p.related,
        p.tracking_token_from,
    ]
    cols += [v if isinstance(v, str) else v.column for v in p.parameters.values()]
    return [c for c in cols if c]


def job_identifiers(job: Job) -> set[str]:
    """Every name the job's SQL and mappings mention (lower case), for `<attr>name` columns."""
    texts: list[str] = [step_text(s) for s in job.steps]
    for d in job.destinations:
        if d.when:
            texts.append(d.when)
        for m in d.columns.values():
            if isinstance(m, str):
                texts.append(q(m))
            elif m.column:
                texts.append(q(m.column))
            elif m.expression:
                texts.append(m.expression)
            if not isinstance(m, str):
                if m.lookup:
                    v = m.lookup.value
                    texts += [q(x) for x in ([v] if isinstance(v, str) else v)]
                if m.optionset:
                    texts.append(q(m.optionset.from_label))
                texts += [q(c) for c in (m.target_from, m.file_name_from) if c]
        if isinstance(d, DataverseDestination):
            texts += [q(c) for c in param_columns(d)]
    for s in job.sources.values():
        texts += [q(c) for c in s.columns]
    out: set[str] = set()
    for t in texts:
        for a, b, c in _IDENT.findall(t):
            out.add((a.replace('""', '"') or b or c).lower())
    return out


def step_text(s: Any) -> str:
    """The text a step's names appear in (its SQL, transform settings or script)."""
    if s.sql is not None:
        return str(s.sql)
    if s.transform is not None:
        return " ".join(_strings(s.transform.model_dump()))
    spec = s.script
    return " ".join([*(q(c) for c in spec.columns), spec.code or ""])


def _strings(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [x for k, val in v.items() for x in (q(str(k)), *_strings(val))]
    if isinstance(v, list):
        return [x for item in v for x in _strings(item)]
    return []


def _sql_value(v: Any) -> Any:
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, dict | list):
        return json.dumps(v)
    return v


def _split_code(message: str | None) -> tuple[str | None, str | None]:
    if not message:
        return None, message
    head, sep, rest = message.partition(": ")
    if sep and head and " " not in head and len(head) <= 40:
        return head, rest
    return None, message


class JobRunner(ReviewedRun, GuardRun, RevertCapture, WriteChecks):
    def __init__(
        self,
        job: Job,
        *,
        profile_name: str,
        profile: Profile,
        store: Store,
        client: DataverseClient,
        options: RunOptions | None = None,
        metadata: MetadataProvider | None = None,
        on_event: Callable[[str], None] | None = None,
        connect: ConnectFn | None = None,
        odata_connect: ODataConnectFn | None = None,
        control: RunControl | None = None,
        resume_from: int | None = None,
    ):
        self.job = job
        self.control: RunControl = control or LocalRunControl(0)
        self._own_control = control is None
        self.resume_from = resume_from
        # Nodes (execution-order names) executed in this run, and those skipped as done.
        self._redone: set[str] = set()
        self._resuming = resume_from is not None
        self._pending_checks: list[Check] = []
        self._stopped = False
        self.profile_name = profile_name
        self.profile = profile
        self.store = store
        self.client = client
        self.opts = options or RunOptions()
        self.metadata = metadata
        self.cache = MetadataCache(client, store) if metadata is None else None
        self.on_event = on_event
        self.vars = {k: _sql_value(v) for k, v in {**job.vars, **self.opts.vars}.items()}
        self._vars0 = dict(self.vars)
        self.base_dir = (self.opts.base_dir or Path.cwd()).resolve()
        self._placeholders = 0
        self._wanted = job_identifiers(job)
        self._log_fh: Any = None
        self.db: sqlite3.Connection | None = None
        self.report: JobReport | None = None
        self._failed_rows = 0
        # Text-lookup results shared by every destination of the run (per environment).
        self.lookup_cache = LookupCache()
        self._connect = connect or connect_profile
        self._conns: dict[str, Conn] = {
            profile_name.lower(): Conn(
                profile_name, profile, client, store, self.cache, self.lookup_cache
            )
        }
        self._odata_connect = odata_connect
        self._odata: dict[str, ODataConn] = {}
        # source name -> (kv key, token JSON) to save when the job succeeds.
        self._tokens: dict[str, tuple[str, str]] = {}
        self.run_dir = Path()
        # Remote file stores (shared connections) and OAuth tokens for this run.
        self.storage = StorageContext(profile=profile, base_dir=self.base_dir)
        self.http_tokens = httpconn.TokenCache()
        # Connections already checked for business logic left switched off (write.logic).
        self._logic_checked: set[str] = set()
        self._lock: FileLock | None = None
        self.local_only = bool(self.opts.local_only or job.local_only)
        self._changes_mode()
        self.changes_dir = self.path(job.changes_folder or DEFAULT_CHANGES_FOLDER)
        # Read-only profiles a real run would have written to (it ran dry instead).
        self.read_only: list[str] = []
        self._change_names: set[str] = set()
        # Clients made read-only for the run, with what to restore.
        self._guarded: list[tuple[Any, bool]] = []
        self._throttle = ProgressThrottle()
        # The run's incident trace (events.jsonl, progress.json) and the last gate passed.
        self.journal: Journal | None = None
        self._node: str | None = None
        self._retry_prev: list[tuple[Any, Any]] = []
        self._made_control = False
        self._cursors: list[Iterator[Any]] = []
        self._init_review()
        self._init_guards()
        self._init_revert()
        self._init_write_checks()
        self._guard(client)

    def _changes_mode(self) -> None:
        """Change files: "local" (a local-only run; not a dry run of one), "dry" (every dry
        run: proposed changes) or, with `change_files`, "sent" (a real run's)."""
        self.changes_kind: str | None = None
        if self.local_only and not self.opts.dry_run:
            self.changes_kind = "local"
        elif self.opts.dry_run:
            self.changes_kind = "dry"
        elif self.job.change_files:
            self.changes_kind = "sent"
        self.writes_changes = self.changes_kind == "local"

    def _run_dry(self, profiles: list[str]) -> None:
        """A real run that would write to read-only profiles becomes a dry run."""
        self.read_only = list(dict.fromkeys(profiles))
        self.opts = replace(self.opts, dry_run=True, dry_reason="read_only")
        self._changes_mode()
        for c in self._conns.values():
            self._guard(c.client)
        for oc in self._odata.values():
            self._guard(oc.client)

    @property
    def no_writes(self) -> bool:
        """Nothing may be written to Dataverse, F&O or Business Central (dry or local-only)."""
        return self.opts.dry_run or self.local_only

    def _guard(self, client: Any) -> None:
        """Make a client refuse every write for the run (dry runs, local-only runs), whatever
        its profile allows; `run` restores it."""
        if self.no_writes and not any(c is client for c, _ in self._guarded):
            self._guarded.append((client, getattr(client, "read_only", False)))
            client.read_only = True

    def _unguard(self) -> None:
        for client, was in reversed(self._guarded):
            client.read_only = was
        self._guarded = []
        for client, was in reversed(self._retry_prev):
            client.set_retry(was)
        self._retry_prev = []

    def _set_retry(self, client: Any) -> None:
        """Give a client the retry limits the job's `resilience:` sets. Field by field, the
        job wins over the connection's pacing (already in `client.retry`), which wins over
        the defaults."""
        if "resilience" not in self.job.model_fields_set or not hasattr(client, "set_retry"):
            return
        r = self.job.resilience
        given = r.model_fields_set
        was: RetryPolicy = client.retry
        self._retry_prev.append((client, was))
        client.set_retry(
            replace(
                was,
                **{
                    ours: getattr(r, theirs)
                    for ours, theirs in RETRY_FIELDS.items()
                    if theirs in given
                },
            )
        )

    @staticmethod
    def _pace(conn: Conn, options: Any) -> str:
        """The pace a Dataverse destination writes at (job options, then the profile's
        pacing, then the defaults), for run.log."""
        o = paced_write_options(options, conn.profile.pacing)
        limiter = getattr(conn.client, "limiter", None)
        return describe_pace(
            concurrency=o.concurrency,
            max_concurrency=o.max_concurrency,
            batch_size=o.batch_size,
            requests_per_minute=limiter.per_minute if limiter is not None else None,
        )

    def plan_only(self, d: Any) -> bool:
        """Whether a destination is only planned: in a dry run, and in a local-only run for
        anything that isn't a local file."""
        return self.opts.dry_run or (self.local_only and not self._local_target(d))

    def _local_target(self, d: Any) -> bool:
        from d365tool.connectors.storage import is_remote

        if isinstance(d, FileDestination):
            return not d.connection and not is_remote(d.path)
        return False

    def _not_local(self, d: Any, dr: DestinationReport) -> None:
        """A local-only run skips a destination that sends data out (after planning it)."""
        what = {
            "http": "an HTTP endpoint",
            "email": "email",
            "sqlserver": "SQL Server",
        }.get(dr.type, "a remote file" if isinstance(d, FileDestination) else "a database")
        dr.status = "skipped"
        note = f"local only: not sent ({what} is not a local file)"
        dr.warnings.append(note)
        self.log(f"{dr.label}: {note}")

    # helpers

    def path(self, p: str) -> Path:
        return user_path(p, self.base_dir)

    def log(self, msg: str) -> None:
        if self._log_fh:
            where = f"[{self._node}] " if self._node else ""
            stamp = datetime.now().isoformat(timespec="seconds")
            try:
                self._log_fh.write(f"{stamp} {where}{msg}\n")
                self._log_fh.flush()
            except (OSError, ValueError):
                pass
        if self.on_event:
            self.on_event(msg)

    def _log_error(self, where: str, e: BaseException, node: str | None) -> None:
        """An unexpected exception: its traceback in run.log and the journal."""
        if self._log_fh:
            tb = "".join(traceback.format_exception(e)).rstrip()
            try:
                self._log_fh.write(tb + "\n")
                self._log_fh.flush()
            except (OSError, ValueError):
                pass
        if self.journal is not None:
            self.journal.error(where, e, node)

    def _table(self, name: str, cols: list[str], rows: list[dict[str, Any]]) -> None:
        self._create(name, cols)
        self._append(name, cols, rows)
        assert self.db is not None
        self.db.commit()

    def _create(self, name: str, cols: list[str]) -> None:
        assert self.db is not None
        cols = cols or ["_"]
        self.db.execute(f"DROP TABLE IF EXISTS {q(name)}")
        self.db.execute(f"CREATE TABLE {q(name)} ({', '.join(q(c) for c in cols)})")

    def _append(self, name: str, cols: list[str], rows: list[dict[str, Any]]) -> None:
        """Insert rows in chunks (no commit)."""
        assert self.db is not None
        if not rows or not cols:
            return
        sql = f"INSERT INTO {q(name)} ({', '.join(q(c) for c in cols)}) VALUES "
        sql += f"({', '.join('?' for _ in cols)})"
        for start in range(0, len(rows), STAGE_ROWS):
            self.db.executemany(
                sql,
                [[_sql_value(r.get(c)) for c in cols] for r in rows[start : start + STAGE_ROWS]],
            )

    def _columns(self, table: str) -> list[str]:
        assert self.db is not None
        cur = self.db.execute(f"SELECT * FROM {q(table)} LIMIT 0")
        return [c[0] for c in cur.description]

    def _count(self, table: str) -> int:
        assert self.db is not None
        return int(self.db.execute(f"SELECT count(*) FROM {q(table)}").fetchone()[0])

    async def _entity(self, name: str, conn: Conn | None = None) -> EntityMeta | None:
        try:
            if self.metadata is not None:
                return self.metadata.get_entity(name)
            cache = conn.cache if conn is not None else self.cache
            assert cache is not None
            return await cache.get(name)
        except UnknownEntityError:
            return None

    def conn(self, profile_name: str | None) -> Conn:
        """The environment for a `profile:` override (the job's own when None)."""
        name = profile_name or self.profile_name
        key = name.lower()
        if key not in self._conns:
            try:
                prof, client, store = self._connect(name)
            except ConfigError as e:
                raise JobRefused(f"profile '{name}': {e}") from None
            cache = MetadataCache(client, store) if self.metadata is None else None
            self._guard(client)
            self._set_retry(client)
            self._conns[key] = Conn(name, prof, client, store, cache, LookupCache(), owned=True)
        return self._conns[key]

    def odata_conn(self, profile_name: str | None, kind: str, where: str) -> ODataConn:
        """The F&O / Business Central environment of an `fo` / `bc` source or destination."""
        name = profile_name or self.profile_name
        key = name.lower()
        if key not in self._odata:
            try:
                if self._odata_connect is not None:
                    prof, client, store = self._odata_connect(name)
                    conn = ODataConn(name, prof, client, store, owned_store=store is not self.store)
                else:
                    from d365tool.config import get_profile
                    from d365tool.connectors.odata import open_client
                    from d365tool.store import open_store

                    if key == self.profile_name.lower():
                        prof, store, owned = self.profile, self.store, False
                    else:
                        resolved, prof = get_profile(name)
                        store, owned = None, True
                    if prof.kind == ProfileKind.DATAVERSE:
                        raise ConfigError("it is a Dataverse profile")
                    client = open_client(prof)
                    if store is None:
                        store = open_store(resolved)
                    conn = ODataConn(name, prof, client, store, owned_store=owned)
            except ConfigError as e:
                raise JobRefused(f"{where}: profile '{name}': {e}") from None
            self._guard(conn.client)
            self._set_retry(conn.client)
            self._odata[key] = conn
        conn = self._odata[key]
        if conn.profile.kind.value != kind:
            raise JobRefused(
                f"{where} is type {kind} but profile '{conn.name}' is a "
                f"{conn.profile.kind_label} profile (kind: {conn.profile.kind.value})"
            )
        return conn

    async def _close_conns(self) -> None:
        """Close the connections the run opened; one that fails to close doesn't keep the
        others open (the first error is raised after)."""
        errors: list[Exception] = []

        async def close(aclose: Callable[[], Any], store: Store | None) -> None:
            try:
                await aclose()
            except Exception as e:  # noqa: BLE001 - every connection gets closed
                errors.append(e)
            finally:
                if store is not None:
                    store.close()

        for oc in self._odata.values():
            await close(oc.client.aclose, oc.store if oc.owned_store else None)
        self._odata = {}
        for c in self._conns.values():
            if c.owned:
                await close(c.client.aclose, c.store)
        self._conns = {k: c for k, c in self._conns.items() if not c.owned}
        if errors:
            raise errors[0]

    def _check_connections(self) -> None:
        """Refuse a real run that would send through a read-only data connection before
        anything is read or written, so no destination writes while a later one is refused.
        A real run a read-only environment turned into a dry run counts as a real run."""
        if self.opts.dry_run and self.opts.dry_reason != "read_only":
            return
        items = [d for d in self.job.destinations if getattr(d, "enabled", True)]
        items += list(self.job.post)
        names = writeguard.read_only_connections(
            n
            for d in items
            if not (self.local_only and not self._local_target(d))
            for n in writeguard.write_connections(d)
        )
        if names:
            # the CLI and the app put their own "Refused:" in front
            raise JobRefused(writeguard.read_only_refusal(names[0]).removeprefix("Refused: "))

    def _check_profiles(self) -> None:
        """Refuse a run whose `fo` / `bc` parts name a profile of another kind; a real run
        that writes to a read-only profile (its own, a `profile:` override, F&O or Business
        Central) becomes a dry run."""
        for name, src in self.job.sources.items():
            if isinstance(src, ODataSource):
                self.odata_conn(src.profile, src.type, f"source {name}")
        for i, d in enumerate(self.job.destinations):
            if isinstance(d, ODataDestination) and d.enabled:
                self.odata_conn(d.profile, d.type, destination_label(self.job, i))
        asked = self.opts.dry_run and self.opts.dry_reason == "read_only"
        if self.local_only or (self.opts.dry_run and not asked):
            return
        ro: list[str] = []
        if writes_here(self.job) and not self.profile.allow_writes:
            ro.append(self.profile_name)
        for i, d in enumerate(self.job.destinations):
            if isinstance(d, ODataDestination) and d.enabled:
                oc = self.odata_conn(d.profile, d.type, destination_label(self.job, i))
                if not oc.profile.allow_writes:
                    ro.append(oc.name)
            if isinstance(d, DataverseDestination) and d.enabled and d.profile:
                c = self.conn(d.profile)
                if not c.profile.allow_writes:
                    ro.append(c.name)
        if asked:
            # A dry run asked for because an environment is read-only (the app, the CLI).
            self.read_only = list(dict.fromkeys(ro or [self.profile_name]))
            return
        if ro:
            if self.resume_from is not None:
                raise JobRefused(
                    f"profile '{ro[0]}' is read-only; a run that writes to it can't be resumed"
                )
            if self.opts.apply_dry_run is not None or self.opts.retry_failed is not None:
                raise JobRefused(
                    f"profile '{ro[0]}' is read-only; a reviewed plan is applied only where "
                    "writes are allowed"
                )
            self._run_dry(ro)

    def _var(self, v: Any) -> Any:
        """A ':name' reference to a job var, or the value itself."""
        if isinstance(v, str) and v.startswith(":") and len(v) > 1:
            if v[1:] not in self.vars:
                raise ValueError(f"no job var '{v[1:]}'")
            return self.vars[v[1:]]
        return v

    # main

    async def run(self) -> JobReport:
        try:
            with trace.use(_Sink(self)):
                return await self._run()
        finally:
            try:
                await self._close_conns()
                await asyncio.to_thread(self.storage.close)
            finally:
                self._close_files()
                if self._lock is not None:
                    self._lock.release()
                self._unguard()

    def _close_files(self) -> None:
        """The staging database and the run log; normally closed by `_finish`, here for a
        run that ended before it got there."""
        if self.db is not None:
            try:
                self.db.close()
            except sqlite3.Error:
                pass
        self._drop_review()
        if self._log_fh:
            self._log_fh.close()
            self._log_fh = None
        if self.journal is not None:
            self.journal.close("interrupted")
            self.journal = None
        if self._made_control:
            # Ended before `_finish` (an error setting the run up): the control is left
            # interrupted, not running (a no-op when `_finish` closed it).
            self._close_control(None)

    def _take_lock(self) -> None:
        """One real run at a time of a job (with the same vars) on a profile: another one,
        from the command line, the app or a schedule, is refused while it runs."""
        if self.opts.dry_run:
            return
        key = json.dumps(
            {"job": self.job.job.lower(), "profile": self.profile_name.lower(), "vars": self.vars},
            sort_keys=True,
            default=str,
        )
        digest = hashlib.sha256(key.encode()).hexdigest()[:16]
        name = safe_name(self.job.job, default="job", strict=True, max_len=40)
        lock = FileLock(Path(self.store.path).parent / "locks" / f"job-{name}-{digest}.lock")
        if not lock.acquire(self._lock_note(None)):
            try:
                held = json.loads(lock.note() or "{}")
            except ValueError:
                held = {}
            who = f" (pid {held['pid']} on {held.get('host', '?')})" if held.get("pid") else ""
            run = f" as run {held['run_id']}" if held.get("run_id") else ""
            raise JobRefused(
                f"job '{self.job.job}' is already running on profile '{self.profile_name}'"
                f"{run}{who}; wait for it to finish or stop it first"
            )
        self._lock = lock

    def _lock_note(self, run_id: int | None) -> str:
        note = {"pid": os.getpid(), "host": socket.gethostname(), "started": time.time()}
        if run_id is not None:
            note["run_id"] = run_id
        return json.dumps(note)

    def _ev(self, kind: str, node: str | None = None, **kw: Any) -> None:
        rid = self.report.run_id if self.report is not None else self.control.run_id
        ev = RunEvent(run_id=rid, kind=kind, node=node, **kw)  # type: ignore[arg-type]
        self.control.emit(ev)
        if self.journal is not None:
            self.journal.event(ev)

    def _checkpoint(self, key: str, data: dict[str, Any]) -> None:
        self.control.checkpoint(key, data)
        if self.journal is not None:
            self.journal.checkpoint(key, data)

    def _progress(
        self,
        node: str,
        rows: int,
        total: int | None = None,
        *,
        force: bool = False,
        **data: Any,
    ) -> None:
        """A throttled node_progress (see `ProgressThrottle`); the last batch of a known
        total always goes through."""
        last = total is not None and rows >= total and not data.get("estimate")
        if self._throttle.due(node, data.get("phase"), force=force or last):
            self._ev("node_progress", node, rows=rows, total=total, data=data)
        elif self.journal is not None:
            # Not worth an event, but progress.json counts it.
            rid = self.report.run_id if self.report is not None else self.control.run_id
            self.journal.stats.feed(
                RunEvent(
                    run_id=rid, kind="node_progress", node=node, rows=rows, total=total, data=data
                )
            )

    async def gate(self, node: str) -> None:
        self._node = node
        if self.journal is not None:
            self.journal.at(node)
        # Let the loop run signal handlers and the watchdog even when no request waits.
        await asyncio.sleep(0)
        await self.control.gate(node)

    def request_stop(self, reason: str) -> None:
        """Stop at the next gate (as `d365 runs stop` does), e.g. on SIGTERM."""
        self.log(f"stop requested ({reason}); stopping at the next page, batch or step")
        if self.journal is not None:
            self.journal.note("stop_requested", reason=reason)
        self.control.command("stop")

    def _cp(self, key: str) -> dict[str, Any] | None:
        return self.control.get_checkpoint(key) if self._resuming else None

    def _node_hash(self, node: str) -> str:
        """Hash of what a node's done work depends on: its definition and the job vars."""
        job = self.job
        if node.startswith("dest["):
            obj: Any = job.destinations[int(node[5:-1])]
            skip = {"description", "notes", "verify", "todo", "review_columns"}
        elif node in self._sources_low:
            obj = job.sources[self._sources_low[node]]
            skip = {"description", "checks", "expect_unused"}
        else:
            obj = self._steps_low[node]
            skip = {"description", "checks", "todo"}
        body = obj.model_dump(mode="json", by_alias=True, exclude=skip)
        text = json.dumps({"node": body, "vars": self._vars0}, sort_keys=True, default=str)
        return hashlib.sha256(text.encode()).hexdigest()[:32]

    def _node_id(self, node: str) -> str:
        if node.startswith("dest["):
            i = int(node[5:-1])
            d = self.job.destinations[i]
            return f"dest:{d.name or i}"
        if node in self._sources_low:
            return f"source:{self._sources_low[node]}"
        return f"step:{self._steps_low[node].name}"

    def _done(self, node: str) -> dict[str, Any] | None:
        """The node's checkpoint when a resumed run can skip it (done, same definition, and
        nothing it reads was redone in this run)."""
        if not self._resuming:
            return None
        cp = self.control.get_checkpoint(self._node_id(node))
        if not cp or not cp.get("done") or cp.get("hash") != self._node_hash(node):
            return None
        if self.job._deps().get(node, set()) & self._redone:
            return None
        return cp

    def _skipped(self, node: str, cp: dict[str, Any]) -> None:
        nid = self._node_id(node)
        assert self.report is not None
        self.report.skipped_nodes.append(nid)
        self._ev("node_skipped", nid, rows=cp.get("rows"), message="done in an earlier attempt")
        self.log(f"{nid}: done in an earlier attempt, skipped")

    def _order(self) -> list[str]:
        """`execution_order()`, with every source and step that doesn't read a destination's
        output moved before the first destination, so their checks run before any write."""
        order = self.job.execution_order()
        deps = self.job._deps()
        after_dest: set[str] = set()
        for n in order:
            if n.startswith("dest[") or deps.get(n, set()) & after_dest:
                after_dest.add(n)
        return [n for n in order if n not in after_dest] + [n for n in order if n in after_dest]

    def _changed_nodes(self, ctl: RunControl) -> list[str]:
        out = []
        for node in self.job.execution_order():
            cp = ctl.get_checkpoint(self._node_id(node))
            if cp and cp.get("hash") and cp["hash"] != self._node_hash(node):
                out.append(self._node_id(node))
        return out

    def _resume_target(self, run_id: int) -> Path:
        """The run folder of a run to continue; refuses runs that can't be."""
        run = self.store.get_run(run_id)
        if run is None or run["kind"] != "job":
            raise JobRefused(f"no job run {run_id} in this profile's store")
        if run["target"] != self.job.job:
            raise JobRefused(f"run {run_id} is of job '{run['target']}', not '{self.job.job}'")
        if run["status"] in ("ok", "completed_with_errors", "planned"):
            raise JobRefused(f"run {run_id} already finished ({run['status']})")
        ctl = self.store.control_get(run_id)
        if ctl is not None and ctl["state"] in ("running", "pausing", "paused", "stopping"):
            raise JobRefused(
                f"run {run_id} is still {ctl['state']} (pid {ctl['pid']} on {ctl['host']}); "
                f"stop it first (d365 runs stop {run_id})"
            )
        detail: dict[str, Any] = {}
        for raw in (ctl["detail"] if ctl else None, run["detail"]):
            try:
                detail.update(json.loads(raw or "{}"))
            except ValueError:
                pass
        if detail.get("dry_run"):
            raise JobRefused(f"run {run_id} was a dry run; dry runs aren't resumed")
        if bool(detail.get("local_only")) != self.local_only:
            was = "a local-only run" if detail.get("local_only") else "a run that writes"
            raise JobRefused(
                f"run {run_id} was {was}; resume it the same way"
                + (" (--local-only)" if detail.get("local_only") else "")
            )
        if not detail.get("log_dir") or not (Path(detail["log_dir"]) / "job.sqlite").exists():
            raise JobRefused(f"run {run_id}: its staging database is gone; run the job again")
        return Path(detail["log_dir"])

    async def _run(self) -> JobReport:
        job, opts = self.job, self.opts
        warnings = preflight(job, self.profile_name, self.profile, opts)
        # before _check_profiles, which can turn a real run into a dry run
        self._check_connections()
        self._check_profiles()
        opts = self.opts
        self._sources_low = {n.lower(): n for n in job.sources}
        self._steps_low = {s.name.lower(): s for s in job.steps}
        self._take_lock()
        mark_interrupted(self.store)
        self._check_apply()
        opts = self.opts
        safe = safe_name(job.job, default="job", strict=True, max_len=60)
        if self.resume_from is not None:
            if opts.dry_run:
                raise JobRefused("a dry run can't resume a run")
            run_dir = self._resume_target(self.resume_from)
            run_id = self.resume_from
        else:
            # A StoreRunControl made for this run (same store, a job run row) gives the id;
            # any other control (in memory, or a flow's child control) gets a new run row.
            ctl = self.control
            existing = None
            if isinstance(ctl, StoreRunControl) and ctl.store.path == self.store.path:
                existing = self.store.get_run(int(ctl.run_id))
            if existing is not None and existing["kind"] == "job":
                run_id = int(ctl.run_id)
            else:
                run_id = self.store.start_run("job", job.job)
            run_dir = (opts.log_root or Path("logs")).resolve() / safe / str(run_id)
        if self._lock is not None:
            self._lock.write_note(self._lock_note(run_id))
        run_dir.mkdir(parents=True, exist_ok=True)
        self.run_dir = run_dir
        db_path = run_dir / "job.sqlite"
        detail = {
            "job": job.job,
            "log_dir": str(run_dir),
            "database": str(db_path),
            "dry_run": opts.dry_run,
            "profile": self.profile_name,
        }
        if opts.dry_reason:
            detail["dry_reason"] = opts.dry_reason
        if self.local_only:
            detail["local_only"] = True
        if self.profile.impersonate is not None:
            detail["acting_as"] = runas.acting_as(self.profile)
        detail.update(self._apply_detail())
        if self.resume_from is not None:
            peek: RunControl | None = self.control
            if self._own_control:
                has = self.store.control_get(run_id) is not None
                peek = StoreRunControl.attach(self.store, run_id) if has else None
            changed = self._changed_nodes(peek) if peek is not None else []
            if changed and not opts.force:
                raise JobRefused(
                    f"the job changed since run {run_id} in work already done ("
                    + ", ".join(changed)
                    + "); pass --force to redo those parts"
                )
        if self.resume_from is None:
            # Where the staging database is, for a resume after a crash.
            self.store.set_run_detail(run_id, json.dumps(detail))
        if self._own_control:
            # Dry runs read Dataverse too (sometimes for minutes), so they are pausable and
            # stoppable from another process like real runs.
            self.control = StoreRunControl(self.store, run_id, detail=detail)
            self._made_control = True
        elif isinstance(self.control, StoreRunControl) and self.control.owner:
            self.store.control_update(run_id, detail=json.dumps(detail))
        if self.resume_from is not None:
            self.store.reopen_run(run_id)
        self._start_review(run_id, db_path)
        self.db = connect(str(db_path))
        _tune(self.db)
        set_run_info(self.db, run_id=run_id, job=job.job, profile=self.profile_name)
        self._log_fh = (run_dir / "run.log").open("a", encoding="utf-8")
        self.journal = Journal(
            run_dir, run_id, job=job.job, profile=self.profile_name, log=self.log
        )
        for c in list(self._conns.values()):
            self._set_retry(c.client)
        rep = self.report = JobReport(
            job=job.job,
            profile=self.profile_name,
            dry_run=opts.dry_run,
            run_id=run_id,
            log_dir=str(run_dir),
            database=str(db_path),
            started_at=time.time(),
            vars=self.vars,
            warnings=warnings,
            resumed=self.resume_from is not None,
            local_only=self.local_only,
            acting_as=runas.acting_as(self.profile),
            dry_reason=opts.dry_reason,
            read_only=list(self.read_only),
            environment_url=self.profile.url or None,
            applied_from=self.opts.apply_dry_run,
            retry_of=self.opts.retry_failed,
            description=job.description,
            review_notes=list(job.review_notes),
        )
        self._pending_checks = list(job.checks)
        kind = "run_resumed" if self.resume_from is not None else "run_started"
        order = self._order()
        self._ev(
            kind,
            data={
                "job": job.job,
                "dry_run": opts.dry_run,
                "dry_reason": opts.dry_reason,
                "local_only": self.local_only,
                "log_dir": str(run_dir),
                "nodes": [self._node_id(n) for n in order],
                "labels": {
                    self._node_id(n): destination_label(job, int(n[5:-1]))
                    for n in order
                    if n.startswith("dest[")
                },
            },
        )
        self.log(
            f"{'dry run' if opts.dry_run else 'run'} {run_id} of job {job.job} "
            f"on profile {self.profile_name}"
            + (" (local only)" if self.local_only else "")
            + (" (resumed)" if self._resuming else "")
        )
        if self.profile.impersonate is not None:
            self.log(runas.identity_line(self.profile) or "")
        if opts.dry_run:
            from d365tool.jobs import envguard

            found = envguard.run_mismatches(
                job, self.profile_name, base_dir=opts.base_dir, run_config=self.profile
            )
            rep.environment_errors = [m.message for m in envguard.blocking(job, found)]
            for m in rep.environment_errors:
                self.log(f"ENVIRONMENT MISMATCH (a real run is refused): {m}")
        if opts.dry_reason == "read_only":
            msg = (
                f"read-only: {', '.join(self.read_only)} doesn't allow writes, so this runs as "
                "a dry run; nothing is written"
            )
            self.log(msg)
            self._ev("warning", message=msg)
        if self.writes_changes:
            self.log(
                "local only: nothing is written to Dataverse, Finance & Operations or "
                f"Business Central; their destinations write change files to {self.changes_dir}"
            )
        elif self.changes_kind:
            what = "proposed changes" if self.changes_kind == "dry" else "changes sent"
            self.log(f"change files ({what}) go to {self.changes_dir}")
            if self.changes_kind == "dry" and not job.compare:
                self.log("compare: false; current values are not read")
        for w in warnings:
            self.log(f"warning: {w}")
        if self._resuming:
            self._restore_vars()
        self._apply_vars()
        self._write_report()
        where = ""
        node_id: str | None = None
        cancelled = False
        stall = job.resilience.stall_warning
        watchdog = asyncio.create_task(self._watchdog(stall)) if stall > 0 else None
        try:
            for node in order:
                node_id = self._node_id(node)
                if self._from_review(node, order):
                    continue
                if node.startswith("dest["):
                    where = destination_label(job, int(node[5:-1]))
                    await self._destination(int(node[5:-1]))
                elif node in self._sources_low:
                    where = f"source {self._sources_low[node]}"
                    await self._source(self._sources_low[node])
                else:
                    where = f"step {node}"
                    await self._step(self._steps_low[node])
                self._run_due_checks()
                self._write_report()
            node_id = None
            self._run_due_checks(final=True)
            if not rep.errors:
                await self._row_usage()
            if not rep.errors:
                where = "post"
                await self._post()
        except _Stop:
            if node_id:
                self._ev("node_failed", node_id, message=rep.errors[-1] if rep.errors else "")
        except RunStopped as e:
            self._stopped = True
            self.log(f"stopped at {e}")
        except Exception as e:
            msg = _error_line(where, e)
            rep.errors.append(msg)
            self.log(f"error: {msg}")
            self._log_error(where, e, self._node or node_id)
            if node_id:
                self._ev("node_failed", node_id, message=msg, data=_error_data(e))
        except BaseException as e:
            # Cancelled or the process is going down: leave the run resumable.
            cancelled = True
            self.log(f"interrupted ({type(e).__name__}) at {self._node or node_id or 'start'}")
            if self.journal is not None:
                self.journal.note("interrupted", error=type(e).__name__, where=where)
            raise
        finally:
            if watchdog is not None:
                watchdog.cancel()
            rep.warnings += [w for w in self.storage.warnings if w not in rep.warnings]
            if cancelled:
                rep.status = "interrupted"
            else:
                try:
                    self._save_tokens()
                except Exception as e:  # noqa: BLE001 - the run must still be finished
                    rep.errors.append(_error_line("saving the delta tokens", e))
                    self._log_error("saving the delta tokens", e, None)
            self._finish(interrupted=cancelled)
        return rep

    async def _row_usage(self) -> None:
        """How many rows of each source reached a destination's input (`jobs.rowusage`);
        sources whose rows reached none are a warning, or an error (`unused_rows`)."""
        from d365tool.jobs import rowusage

        rep = self.report
        assert rep is not None and self.db is not None
        if self.job.unused_rows == "ignore":
            return
        try:
            ids: dict[str, str | None] = {}
            for name, src in self.job.sources.items():
                entity = rep.sources.get(name, {}).get("entity") or rowusage.entity_of(src)
                if entity:
                    meta = await self._entity(entity, self.conn(getattr(src, "profile", None)))
                    ids[name] = meta.primary_id_attribute if meta is not None else None
            usage = rowusage.measure(self.db, self.job, self.vars, ids, self.log)
        except Exception as e:  # noqa: BLE001 - the run's outcome doesn't depend on it
            self.log(f"warning: rows not used: not measured: {type(e).__name__}: {e}")
            return
        rep.row_usage = usage
        error = self.job.unused_rows == "error"
        for name, e in usage.items():
            if not rowusage.flag(self.job, {name: e}):
                continue
            msg = rowusage.message(name, e)
            (rep.errors if error else rep.warnings).append(msg)
            self.log(f"{'error' if error else 'warning'}: {msg}")
            self._ev("warning", f"source:{name}", message=msg)

    def _write_report(self) -> None:
        """report.json as it stands (status "running" until the run ends)."""
        assert self.report is not None
        try:
            atomic_write_text(self.run_dir / "report.json", self.report.model_dump_json(indent=2))
        except OSError as e:
            self.log(f"warning: could not write report.json: {e}")

    async def _watchdog(self, after: float) -> None:
        """Warn (run.log, journal) when nothing progressed for `after` seconds, naming the
        request or wait the run is held by."""
        every = max(0.05, min(30.0, after / 4))
        while True:
            await asyncio.sleep(every)
            j = self.journal
            msg = j.stalled(after) if j is not None else None
            if msg:
                self.log(f"warning: {msg}")
                self._ev("warning", self._node, message=msg)

    async def _outage_retry(self, client: Any, what: str, fn: Callable[[], Any]) -> Any:
        """`fn()` (a read), tried again while the service is unavailable, for up to the
        client's `retry.outage_wait` seconds in all (the same request: same page, same
        paging cookie). Pause and stop still work in between."""
        policy = getattr(client, "retry", None)
        waits = policy.outage_delays() if policy is not None else []
        n = 0
        while True:
            try:
                return await fn()
            except DataverseError as e:
                if not is_transient(e) or n >= len(waits):
                    raise
                delay = waits[n]
                n += 1
                trace.record(
                    "outage_wait",
                    what=what,
                    attempt=n,
                    max=len(waits),
                    delay_s=delay,
                    reason=str(e)[:300],
                    request_id=e.request_id,
                )
                with trace.waiting(f"{what}: service unavailable, trying again in {delay:.0f}s"):
                    await client.pause(delay)
                await self.control.gate(f"{self._node or what}/retry")

    def _restore_vars(self) -> None:
        """Vars set by row-count steps done in the earlier attempt."""
        for step in self.job.steps:
            cp = self.control.get_checkpoint(f"step:{step.name}")
            if cp and cp.get("done") and cp.get("vars"):
                self.vars.update(cp["vars"])

    def _close_control(self, state: RunState | None) -> None:
        ctl = self.control
        if isinstance(ctl, StoreRunControl) and ctl.owner:
            if state is None:
                ctl.close()
            else:
                ctl.finish(state)
        elif isinstance(ctl, LocalRunControl) and state is not None:
            ctl._state = state

    def _save_tokens(self) -> None:
        rep = self.report
        assert rep is not None
        if self.opts.dry_run:
            why = "not saved (dry run)"
        elif self.local_only and not self.job.local_only:
            why = "not saved (local-only run of a job that writes)"
        elif self._stopped:
            why = "not saved (the run was stopped)"
        elif rep.errors or self._failed_rows:
            why = "not saved (the job did not succeed)"
        else:
            why = ""
        if not why:
            quality.save_snapshots(self.db, self.store, self.job, rep.run_id, self.log)
        for name, (key, value) in self._tokens.items():
            if not why:
                self.store.kv_set(key, value)
            rep.sources.setdefault(name, {})["delta_token"] = why or "saved"
            self.log(f"source {name}: delta token {why or 'saved'}")

    def _finish(self, interrupted: bool = False) -> None:
        rep = self.report
        assert rep is not None and self.db is not None
        rep.finished_at = time.time()
        if interrupted:
            rep.status = "interrupted"
        elif rep.errors:
            rep.status = "failed"
        elif self._stopped:
            rep.status = "stopped"
        elif self.opts.dry_run:
            rep.status = "planned"
        elif self._failed_rows:
            rep.status = "completed_with_errors"
        else:
            rep.status = "ok"
        differ = rep.stored_differently
        self.log(
            f"finished: {rep.status}"
            + (f", warning: {stored_differently(differ)}" if differ else "")
            + _reconciled_line(rep)
        )
        self._finish_review(rep)
        self._close_revert()
        self._revert_report(rep)
        try:
            self._write_outputs(rep)
        except BaseException as e:
            # The run history couldn't be updated: leave the run interrupted (resumable),
            # not running.
            interrupted = True
            self.log(f"error: could not record the end of the run: {type(e).__name__}: {e}")
            self._log_error("finishing the run", e, None)
            raise
        finally:
            for it in self._cursors:
                getattr(it, "close", lambda: None)()
            self._cursors = []
            # Closed even when writing the report fails: on Windows an open staging database
            # or log keeps the run folder from being moved or deleted.
            self.db.close()
            if self._log_fh:
                self._log_fh.close()
                self._log_fh = None
            try:
                self._ev(
                    "run_finished",
                    data={
                        "status": rep.status,
                        "reconciled": rep.reconciled,
                        "errors": rep.errors[:5],
                    },
                )
            finally:
                journal, self.journal = self.journal, None
                if journal is not None:
                    journal.close(rep.status)
                if interrupted:
                    self._close_control(None)
                else:
                    self._close_control(FINAL_STATE.get(rep.status, RunState.FAILED))

    def _review(self, rep: JobReport) -> None:
        """The review workbook of the run's change files, in the run folder and next to
        the change files."""
        from d365tool.jobs.review import REVIEW_FILE, review_name, write_job_review

        path = self.run_dir / REVIEW_FILE
        try:
            write_job_review(rep.model_dump(mode="json"), path)
        except Exception as e:  # noqa: BLE001 - the run's outcome doesn't depend on it
            self.log(f"warning: could not write the review workbook: {type(e).__name__}: {e}")
            self._log_error("writing the review workbook", e, None)
            return
        rep.review_file = str(path)
        self.log(f"review workbook {path}")
        copy = self.changes_dir / review_name(self.job.job, rep.dry_run)
        try:
            self.changes_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, copy)
            rep.review_copy = str(copy)
        except OSError as e:
            self.log(f"warning: could not copy the review workbook to {copy}: {e}")

    def _write_outputs(self, rep: JobReport) -> None:
        # Records stored differently than sent get a workbook even without change files.
        if (rep.change_files or rep.stored_differently) and rep.status != "interrupted":
            self._review(rep)
        atomic_write_text(self.run_dir / "report.json", rep.model_dump_json(indent=2))
        _write_destinations_csv(self.run_dir / "destinations.csv", rep)
        if self.opts.dry_run or self.local_only:
            from d365tool.jobs.report import render_markdown

            name = "dryrun.md" if self.opts.dry_run else LOCAL_ONLY_REPORT
            atomic_write_text(self.run_dir / name, render_markdown(rep))
        written = sum(d.written for d in rep.destinations)
        failed = sum(d.failed for d in rep.destinations)
        read = sum(int(s.get("rows", 0)) for s in rep.sources.values())
        self.store.finish_run(
            rep.run_id,
            rep.status,
            rows_read=read,
            rows_written=written,
            rows_failed=failed,
            detail=json.dumps(
                {
                    "log_dir": rep.log_dir,
                    "dry_run": rep.dry_run,
                    **({"dry_reason": rep.dry_reason} if rep.dry_reason else {}),
                    **({"review": rep.review_file} if rep.review_file else {}),
                    "profile": rep.profile,
                    "totals": rep.totals(),
                    **({"local_only": True} if rep.local_only else {}),
                    **({"acting_as": rep.acting_as} if rep.acting_as else {}),
                    "errors": rep.errors[:5],
                    "reconciled": rep.reconciled,
                    **self._apply_detail(),
                    **(
                        {"revert_data": str(self.run_dir / REVERT_FILE)}
                        if (self.run_dir / REVERT_FILE).is_file()
                        else {}
                    ),
                }
            ),
        )

    # sources and steps

    async def _source(self, name: str) -> None:
        src = self.job.sources[name]
        rep = self.report
        assert rep is not None
        node = f"source:{name}"
        low = name.lower()
        done = self._done(low)
        if done is not None and self._has_table(name):
            rep.sources[name] = done.get("info") or {}
            if rep.sources[name].get("dry_run_input"):
                rep.dry_run_inputs.append(rep.sources[name]["dry_run_input"])
            if done.get("token"):
                self._tokens[name] = tuple(done["token"])  # type: ignore[assignment]
            self._skipped(low, done)
            self._run_checks(node, name, src.checks)
            return
        self._redone.add(low)
        await self.gate(node)
        self._ev("node_started", node)
        info: dict[str, Any] = {"type": src.type}
        if getattr(src, "profile", None):
            info["profile"] = src.profile
        staged: int | None = None
        if isinstance(src, FILE_SOURCES):
            staged = await self._file_source(name, src, info)
        elif isinstance(src, HttpSource):
            staged = await self._http_source(name, src, info)
        elif isinstance(src, SqlServerSource):
            staged = await self._sqlserver_source(name, src)
        elif isinstance(src, DbSource):
            staged = await self._db_source(name, src)
        elif isinstance(src, DataverseChangesSource):
            staged = await self._changes_source(name, src, info)
        elif isinstance(src, DataverseAuditSource):
            staged = await self._audit_source(name, src, info)
        elif isinstance(src, DataverseMetadataSource):
            cols, rows = await self._metadata_source(src, info)
        elif isinstance(src, DataverseFilesSource):
            cols, rows = await self._files_source(name, src, info)
        elif isinstance(src, ODataSource):
            got = await self._odata_source(name, src, info)
            if isinstance(got, int):
                staged = got
            else:
                cols, rows = got
        else:
            staged = await self._dataverse_source(name, src, info)
        if staged is None:
            self._table(name, cols, rows)
            staged = len(rows)
            del rows
        info["rows"] = staged
        rep.sources[name] = info
        self.log(f"source {name}: {staged} rows")
        cp: dict[str, Any] = {
            "done": True,
            "rows": staged,
            "info": info,
            "hash": self._node_hash(low),
        }
        if name in self._tokens:
            cp["token"] = list(self._tokens[name])
        self._checkpoint(node, cp)
        self._ev("node_finished", node, rows=staged)
        self._run_checks(node, name, src.checks)

    def _has_table(self, name: str) -> bool:
        assert self.db is not None
        row = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND lower(name)=?", (name.lower(),)
        ).fetchone()
        return row is not None

    async def _odata_source(
        self, name: str, src: ODataSource, info: dict[str, Any]
    ) -> int | tuple[list[str], list[dict[str, Any]]]:
        """F&O / BC: an entity (with `$expand` children) streams page by page and continues
        from the stored next link when resumed; a `sql` query runs as a whole (its plan may
        join or sort locally)."""
        from d365tool.query_runner import plan_odata, run_odata_plan

        oc = self.odata_conn(src.profile, src.type, f"source {name}")
        if src.sql and not bcread.uses_bc_features(src) and not foread.uses_expand(src):
            plan = await plan_odata(oc.cache, src.sql, oc.profile.kind)
            header, data, _, fetched = await run_odata_plan(oc.client, plan, max_local_rows=None)
            info.update(entity=plan.scans[0].entity.name, read=fetched)
            if plan.is_local:
                info["local"] = True
            return header, [dict(zip(header, r, strict=True)) for r in data]
        assert src.entity is not None or getattr(src, "service", None)
        sp = await bcread.plan_source(oc.client, oc.cache, src)
        node = f"source:{name}"
        cp = self._partial(name, node)
        link, read, resume = None, 0, 0
        if cp and cp.get("next_link") and all(self._has_table(c) for c in cp.get("children", [])):
            link, read, resume = cp["next_link"], int(cp.get("read", 0)), int(cp["rows"])
            self._continue(name, node, cp)
            for c, n in (cp.get("child_rows") or {}).items():
                self._truncate(c, int(n))
        elif cp:
            self._restart(name)
        scale = getattr(src, "read_scale_out", True) is not False if src.type == "bc" else None
        pages = 0
        child_rows: dict[str, int] = dict((cp or {}).get("child_rows") or {}) if resume else {}
        made: set[str] = set(child_rows) if resume else set()
        position: dict[str, Any] = {}

        async def batches() -> AsyncIterator[tuple[list[str], list[dict[str, Any]]]]:
            nonlocal pages, read
            it = bcread.iter_source(sp, next_link=link, read=read, read_scale_out=scale)
            async with aclosing(it):
                async for page in it:
                    pages += 1
                    read = page.read
                    for nav, (ccols, crows) in page.children.items():
                        t = f"{name}{bcread.CHILD_SEP}{nav}"
                        self._stage_rows(t, ccols, crows, create=t not in made)
                        made.add(t)
                        child_rows[t] = child_rows.get(t, 0) + len(crows)
                    position.update(
                        next_link=page.next_link,
                        read=read,
                        children=sorted(made),
                        child_rows=dict(child_rows),
                    )
                    yield page.columns, page.rows

        staged = await self._stage_stream(
            name, node, batches(), resume_rows=resume, tail=("_etag",), position=lambda: position
        )
        prefix = f"{name}{bcread.CHILD_SEP}"
        for t, n in child_rows.items():
            info.setdefault("children", {})[t.removeprefix(prefix)] = n
        info.update(entity=sp.entity.name, pages=pages)
        if getattr(src, "service", None):
            info["service"] = sp.entity.name
        return staged

    async def _sql_token(self, cfg: Any) -> str | None:
        auth = sqlserver.effective(cfg).auth
        return await sqlserver.entra_token(self.profile) if auth == "entra" else None

    async def _sqlserver_source(self, name: str, src: SqlServerSource) -> int:
        """Rows are fetched from the server a batch at a time (fetchmany) and staged as they
        come; a resumed run reads the query again."""
        token = await self._sql_token(src)
        params = [self._var(v) for v in src.params]

        def rows() -> Iterator[tuple[list[str], list[dict[str, Any]]]]:
            conn = sqlserver.connect(src, token)
            try:
                yield from sqlserver.iter_query(conn, src.query, params, STAGE_ROWS)
            finally:
                conn.close()

        return await self._query_source(name, rows())

    async def _db_source(self, name: str, src: DbSource) -> int:
        """PostgreSQL / MySQL / Oracle through a server-side cursor, a batch at a time."""
        params = [self._var(v) for v in src.params]

        def rows() -> Iterator[tuple[list[str], list[dict[str, Any]]]]:
            conn = sqldb.connect(src)
            try:
                yield from sqldb.iter_query(conn, src.type, src.query, params, STAGE_ROWS)
            finally:
                conn.close()

        return await self._query_source(name, rows())

    async def _query_source(
        self, name: str, rows: Iterator[tuple[list[str], list[dict[str, Any]]]]
    ) -> int:
        node = f"source:{name}"
        if self._partial(name, node):
            self._restart(name)
        return await self._stage_stream(name, node, _in_thread(rows))

    async def _http_source(self, name: str, src: HttpSource, info: dict[str, Any]) -> int:
        """Page by page; a resumed run continues from the stored next link / page number."""
        node = f"source:{name}"
        cp = self._partial(name, node)
        start, resume = None, 0
        if cp and cp.get("next"):
            start, resume = cp["next"], int(cp["rows"])
            self._continue(name, node, cp)
        elif cp:
            self._restart(name)
        warnings: list[str] = []
        position: dict[str, Any] = {}
        pages = int((start or {}).get("pages", 0))

        async def batches() -> AsyncIterator[tuple[list[str], list[dict[str, Any]]]]:
            nonlocal pages
            it = httpconn.iter_http(src, tokens=self.http_tokens, warnings=warnings, start=start)
            async with aclosing(it):
                async for page in it:
                    pages += 1
                    position["next"] = page.next
                    yield jsonpath.table(
                        page.records,
                        flat=src.flatten,
                        sep=src.separator,
                        max_depth=src.max_depth,
                        columns=src.columns,
                    )

        staged = await self._stage_stream(
            name, node, batches(), resume_rows=resume, position=lambda: position
        )
        info["pages"] = pages
        assert self.report is not None
        self.report.warnings += [f"source {name}: {w}" for w in warnings]
        return staged

    async def _file_source(self, name: str, src: Any, info: dict[str, Any]) -> int:
        """Files are parsed in batches (see `files.iter_file_source`), remote and archived
        ones from a local temporary copy. A resumed run continues with the file and row
        where the earlier attempt stopped, when the source lists the same files."""
        node = f"source:{name}"
        src = self._dry_run_input(name, src, info)
        cp = self._partial(name, node)
        start, resume, expect = (0, 0), 0, None
        if cp and cp.get("item") is not None:
            start = (int(cp["item"]), int(cp["offset"]))
            resume, expect = int(cp["rows"]), cp.get("items")
        elif cp:
            self._restart(name)
        multi = bool(src.files)
        for attempt in range(2):
            position: dict[str, Any] = {}
            gen = iter_file_source(
                src,
                self.path,
                self.base_dir,
                storage=self.storage,
                size=STAGE_ROWS,
                start=start,
            )

            exact, guess = _file_rows_hint(src, self.path, self.base_dir)

            async def batches(
                gen: Iterator[Any] = gen,
                position: dict[str, Any] = position,
                expect: str | None = expect,
                guess: _RowGuess | None = guess,
            ) -> AsyncIterator[tuple[list[str], list[dict[str, Any]]]]:
                async with aclosing(_in_thread(gen)) as parts:
                    async for b in parts:
                        listed = _items_hash(b.items)
                        if expect is not None and listed != expect:
                            raise _Relist
                        position.update(item=b.item, offset=b.offset, items=listed)
                        for w in b.warnings:
                            self._source_warning(name, w)
                        if guess is not None:
                            guess.seen(b.rows)
                        yield b.columns, b.rows

            if resume and attempt == 0:
                self._continue(name, node, cp or {})
            try:
                staged = await self._stage_stream(
                    name,
                    node,
                    batches(),
                    resume_rows=resume if attempt == 0 else 0,
                    tail=(FILE_COLUMN,) if multi else (),
                    position=lambda position=position: position,
                    total=exact,
                    estimate=guess,
                )
            except _Relist:
                assert self.report is not None
                self.report.warnings.append(
                    f"source {name}: the files changed since the earlier attempt; read again"
                )
                start, resume, expect = (0, 0), 0, None
                continue
            break
        missing = missing_types(src, self._columns(name))
        if missing:
            raise FileError(f"types: no column {', '.join(missing)} in the file")
        if getattr(src, "infer_types", False):
            self._infer_types(name, src)
        if multi:
            assert self.db is not None
            got = self.db.execute(f"SELECT count(DISTINCT {q(FILE_COLUMN)}) FROM {q(name)}")
            info["files"] = int(got.fetchone()[0])
        return staged

    def _dry_run_input(self, name: str, src: Any, info: dict[str, Any]) -> Any:
        """In a flow dry run, a source of a file an earlier task of that run wrote a dry-run
        copy of reads the copy (what a real run of that task would have written)."""
        inputs = self.opts.dry_run_inputs
        if not inputs or not self.opts.dry_run or not src.path or needs_staging(src):
            return src
        real = self.path(src.path)
        got = inputs.get(path_key(real))
        if got is None:
            return src
        copy = Path(got.copy)
        shown = self._shown(copy)
        if not copy.is_file():
            raise FileError(
                f"the dry-run copy '{shown}' made by task {got.task} earlier in this flow dry "
                "run is gone; run the flow dry run again"
            )
        note = (
            f"source {name}: read the dry-run copy '{shown}' made by task {got.task} earlier "
            "in this flow dry run"
        )
        entry = {"source": name, "path": str(real), "copy": str(copy), "task": got.task}
        entry["note"] = note
        info["dry_run_input"] = entry
        assert self.report is not None
        self.report.dry_run_inputs.append(entry)
        self.log(note)
        return src.model_copy(update={"path": str(copy)})

    def _shown(self, p: Path) -> str:
        """A path relative to the job's folder (as a job file would name it)."""
        try:
            return Path(os.path.relpath(p.resolve(), Path(self.base_dir).resolve())).as_posix()
        except (ValueError, OSError):
            return str(p)

    def _source_warning(self, name: str, message: str) -> None:
        assert self.report is not None
        msg = f"source {name}: {message}"
        if msg not in self.report.warnings:
            self.report.warnings.append(msg)
            self.log(f"warning: {msg}")
            self._ev("warning", f"source:{name}", message=message)

    def _infer_types(self, table: str, src: Any) -> None:
        """`infer_types` over the staged rows: a scan in batches, then an UPDATE per numeric
        column (the same rules as `files.apply_types`)."""
        assert self.db is not None
        declared = {k.lower() for k in (getattr(src, "types", None) or {})}
        cand = [c for c in self._columns(table) if c.lower() not in declared and c != FILE_COLUMN]
        if not cand:
            return
        kinds: list[Any] = [None] * len(cand)
        cur = self.db.execute(f"SELECT {', '.join(q(c) for c in cand)} FROM {q(table)}")
        while rows := cur.fetchmany(STAGE_ROWS):
            for j in range(len(cand)):
                if kinds[j] is not False:
                    kinds[j] = infer_kind((r[j] for r in rows), kinds[j])
        for c, k in zip(cand, kinds, strict=True):
            if k not in ("integer", "real"):
                continue
            typ = "INTEGER" if k == "integer" else "REAL"
            self.db.execute(
                f"UPDATE {q(table)} SET {q(c)} = CASE WHEN {q(c)} IS NULL OR "
                f"trim({q(c)}) = '' THEN NULL ELSE CAST(trim({q(c)}) AS {typ}) END"
            )
        self.db.commit()

    # streaming into the job database

    def _partial(self, name: str, node: str) -> dict[str, Any] | None:
        """The checkpoint an earlier attempt left mid-read (same definition, table kept)."""
        cp = self._cp(node)
        if not cp or cp.get("done") or not cp.get("rows"):
            return None
        if cp.get("hash") != self._node_hash(name.lower()) or not self._has_table(name):
            return None
        return cp

    def _continue(self, name: str, node: str, cp: dict[str, Any]) -> None:
        self._truncate(name, int(cp["rows"]))
        self.log(f"source {name}: continuing after {cp['rows']} rows")
        self._ev("warning", node, message=f"continuing after {cp['rows']} staged rows")

    def _restart(self, name: str) -> None:
        assert self.report is not None
        self.report.warnings.append(
            f"source {name}: an earlier attempt stopped part way; this source type is read "
            "again from the start"
        )

    def _truncate(self, table: str, rows: int) -> None:
        assert self.db is not None
        self.db.execute(f"DELETE FROM {q(table)} WHERE rowid > ?", (rows,))
        self.db.commit()

    def _stage_rows(
        self, table: str, cols: list[str], rows: list[dict[str, Any]], *, create: bool
    ) -> list[str]:
        """Append rows, creating the table or adding columns first seen in this batch
        (names match case-insensitively); returns the table's columns."""
        assert self.db is not None
        if create:
            uniq: dict[str, str] = {}
            for c in cols:
                uniq.setdefault(c.lower(), c)
            self._create(table, list(uniq.values()))
            known = dict(uniq)
        else:
            known = {c.lower(): c for c in self._columns(table)}
        rename: dict[str, str] = {}
        for c in cols:
            have = known.get(c.lower())
            if have is None:
                self.db.execute(f"ALTER TABLE {q(table)} ADD COLUMN {q(c)}")
                known[c.lower()] = c
            elif have != c:
                rename[c] = have
        if rename:
            rows = [{rename.get(k, k): v for k, v in r.items()} for r in rows]
        names = list(known.values())
        self._append(table, names, rows)
        self.db.commit()
        return names

    async def _stage_stream(
        self,
        name: str,
        node: str,
        batches: AsyncIterator[tuple[list[str], list[dict[str, Any]]]],
        *,
        resume_rows: int = 0,
        tail: tuple[str, ...] = (),
        position: Callable[[], dict[str, Any]] | None = None,
        total: int | None = None,
        estimate: Callable[[int], int | None] | None = None,
    ) -> int:
        """Stage (columns, rows) batches into `name` as they arrive: each batch is committed,
        `node` checkpoints the rows staged so far (plus `position()`, where to continue),
        and the run can pause or stop between batches. Columns may grow from batch to
        batch; `tail` columns are kept last. Memory holds one batch."""
        assert self.db is not None
        staged = resume_rows
        created = resume_rows > 0 and self._has_table(name)
        n = 0
        it = batches.__aiter__()
        try:
            while True:
                if n:
                    await self.gate(f"{node}/batch:{n + 1}")
                try:
                    cols, rows = await it.__anext__()
                except StopAsyncIteration:
                    break
                n += 1
                if not created and not cols:
                    continue
                names = self._stage_rows(name, cols, rows, create=not created)
                created = True
                staged += len(rows)
                cp: dict[str, Any] = {
                    "done": False,
                    "rows": staged,
                    "columns": names,
                    "hash": self._node_hash(name.lower()),
                }
                if position is not None:
                    cp.update(position())
                self._checkpoint(node, cp)
                guess = estimate(staged) if estimate is not None and total is None else None
                if guess is not None:
                    self._progress(node, staged, guess, phase="read", estimate=True)
                else:
                    self._progress(node, staged, total, phase="read")
        finally:
            aclose = getattr(it, "aclose", None)
            if aclose is not None:
                await aclose()
        if not created:
            self._create(name, [])
            self.db.commit()
        cols = self._columns(name)
        want = [c for c in cols if c not in tail] + [c for c in tail if c in cols]
        if want != cols:
            tmp = f"{name}__order"
            self.db.execute(f"DROP TABLE IF EXISTS {q(tmp)}")
            self.db.execute(
                f"CREATE TABLE {q(tmp)} AS SELECT {', '.join(q(c) for c in want)} "
                f"FROM {q(name)} ORDER BY rowid"
            )
            self.db.execute(f"DROP TABLE {q(name)}")
            self.db.execute(f"ALTER TABLE {q(tmp)} RENAME TO {q(name)}")
            self.db.commit()
        return staged

    async def _changes_source(
        self, name: str, src: DataverseChangesSource, info: dict[str, Any]
    ) -> int:
        """Changed rows (and deletions, in `<name>_deleted`) staged page by page; the delta
        link comes with the last page. A resumed run reads the changes again (the stored
        token only moves on when the job succeeds)."""
        rep = self.report
        assert rep is not None
        conn = self.conn(src.profile)
        meta = await self._entity(src.entity, conn)
        if meta is None:
            raise ValueError(f"no entity '{src.entity}'")
        if meta.change_tracking_enabled is False:
            raise ValueError(
                f"change tracking is not enabled on {meta.logical_name}; turn on 'Track "
                "changes' in the table's properties, or use a dataverse source"
            )
        if meta.change_tracking_enabled is None:
            rep.warnings.append(
                f"source {name}: the metadata doesn't say whether {meta.logical_name} tracks "
                "changes (cached before this was recorded); reading anyway"
            )
        key = delta_key(conn.name, self.job.job, name)
        shape = {"entity": meta.logical_name, "columns": sorted(c.lower() for c in src.columns)}
        link: str | None = None
        stored = None if self.opts.full else self.store.kv_get(key)
        if stored:
            try:
                saved = json.loads(stored)
            except ValueError:
                saved = {}
            if {k: saved.get(k) for k in shape} == shape and saved.get("link"):
                link = saved["link"]
            else:
                rep.warnings.append(
                    f"source {name}: the entity or columns changed since the last token; "
                    "reading everything"
                )
        node = f"source:{name}"
        if self._partial(name, node):
            self._restart(name)
        mode = "changes" if link else "full"
        try:
            pages_it = dvconn.iter_changes(conn.client, meta, src.columns, link).__aiter__()
            first = await pages_it.__anext__()
        except StopAsyncIteration:
            first = None
        except DataverseError as e:
            if not (link and dvconn.is_expired_token(e)):
                raise
            if src.on_expired == "error":
                raise ValueError(
                    f"the stored change token has expired ({e.message}); run with --full"
                ) from None
            rep.warnings.append(
                f"source {name}: the stored change token has expired; read everything "
                "(deletions since the last run are not reported)"
            )
            pages_it = dvconn.iter_changes(conn.client, meta, src.columns, None).__aiter__()
            first = await pages_it.__anext__()
            mode = "full (token expired)"
        except dvconn.ChangeTrackingError as e:
            raise ValueError(str(e)) from None
        deleted_table = name + DELETED_SUFFIX
        self._create(deleted_table, list(DELETED_COLUMNS))
        pages = deleted = 0
        delta: str | None = None

        async def batches() -> AsyncIterator[tuple[list[str], list[dict[str, Any]]]]:
            nonlocal pages, deleted, delta
            page = first
            while page is not None:
                pages += 1
                if page.deleted:
                    self._append(deleted_table, list(DELETED_COLUMNS), page.deleted)
                    deleted += len(page.deleted)
                delta = page.delta_link or delta
                yield page.columns, page.rows
                try:
                    page = await pages_it.__anext__()
                except StopAsyncIteration:
                    page = None

        staged = await self._stage_stream(name, node, batches())
        if delta:
            self._tokens[name] = (key, json.dumps({**shape, "link": delta}))
        else:
            rep.warnings.append(f"source {name}: no delta link came back; the next run reads all")
        info.update(entity=meta.logical_name, mode=mode, pages=pages, deleted=deleted)
        self.log(f"source {name}: {mode} read, {staged} rows, {deleted} deleted")
        return staged

    async def _audit_source(
        self, name: str, src: DataverseAuditSource, info: dict[str, Any]
    ) -> int:
        """Audit rows staged a page of audit records at a time (details fetched per page);
        a resumed run reads them again."""
        conn = self.conn(src.profile)
        node = f"source:{name}"
        if self._partial(name, node):
            self._restart(name)
        stats = dvconn.AuditResult(dvconn.AUDIT_COLUMNS, [])

        async def batches() -> AsyncIterator[tuple[list[str], list[dict[str, Any]]]]:
            async for rows in dvconn.iter_audit(
                conn.client,
                src.entity,
                since=self._var(src.since),
                until=self._var(src.until),
                operations=[AUDIT_OPERATIONS[o] for o in src.operations],
                attributes=src.attributes,
                details=src.details,
                concurrency=paced_concurrency(src, conn.profile.pacing),
                stats=stats,
            ):
                yield list(dvconn.AUDIT_COLUMNS), rows

        staged = await self._stage_stream(name, node, batches())
        info.update(entity=src.entity, audits=stats.audits, detail_requests=stats.detail_requests)
        return staged

    async def _metadata_source(
        self, src: DataverseMetadataSource, info: dict[str, Any]
    ) -> tuple[list[str], list[dict[str, Any]]]:
        conn = self.conn(src.profile)
        cols = dvconn.METADATA_COLUMNS[src.kind]
        if src.kind == "entities" and not src.entities:
            lister = getattr(self.metadata, "list_entities", None)
            if lister is not None:
                return cols, dvconn.metadata_rows("entities", lister())
            assert conn.cache is not None
            listed = await conn.cache.list_entities()
            rows = [
                {
                    **dict.fromkeys(cols),
                    "logical_name": n,
                    "entity_set_name": s,
                    "display_name": d,
                }
                for n, s, d in listed
            ]
            return cols, rows
        metas = []
        for e in src.entities:
            m = await self._entity(e, conn)
            if m is None:
                raise ValueError(f"no entity '{e}'")
            metas.append(m)
        info["entities"] = len(metas)
        return cols, dvconn.metadata_rows(src.kind, metas)

    async def _files_source(
        self, name: str, src: DataverseFilesSource, info: dict[str, Any]
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Download file / image columns or note attachments to `target` (listed only in a
        dry run); one row per file."""
        from d365tool.connectors import dvfiles
        from d365tool.connectors.storage import open_location

        conn = self.conn(src.profile)
        meta = await self._entity(src.entity, conn)
        if meta is None:
            raise ValueError(f"source {name}: no entity '{src.entity}'")
        try:
            cols = dvfiles.file_columns(meta, src.columns)
            records = await dvfiles.list_records(
                conn.client,
                meta,
                cols,
                filter=src.filter,
                fetchxml=self._var(src.fetchxml) if src.fetchxml else None,
                top=src.top,
            )
        except dvfiles.FilesError as e:
            raise ValueError(f"source {name}: {e}") from None
        save = exists = None
        if not self.opts.dry_run:
            why = writeguard.refuse_connections([src.connection])
            if why:
                raise ValueError(f"source {name}: {why}")
            fs, base = await asyncio.to_thread(
                open_location, self._var(src.target), src.connection, self.storage
            )

            def where(rel: str) -> str:
                return fs.join(base, rel) if base else rel

            async def save(local: Path, rel: str) -> str:
                path = where(rel)
                await asyncio.to_thread(fs.upload, local, path)
                return fs.url(path)

            async def exists(rel: str) -> bool:
                return await asyncio.to_thread(fs.exists, where(rel))

        node = f"source:{name}"
        res = await dvfiles.download_files(
            conn.client,
            meta,
            records,
            cols,
            save=save,
            exists=exists,
            template=src.path_template,
            overwrite=src.overwrite,
            concurrency=paced_concurrency(src, conn.profile.pacing),
            gate=lambda: self.gate(node),
        )
        failed = sum(1 for r in res.rows if r["status"] == "failed")
        info.update(
            entity=meta.logical_name,
            records=res.records,
            files=len(res.rows),
            bytes=res.bytes,
            failed=failed,
        )
        if failed:
            self.report.warnings.append(  # type: ignore[union-attr]
                f"source {name}: {failed} file(s) failed to download (see the error column)"
            )
        return list(dvfiles.FILES_COLUMNS), res.rows

    async def _dataverse_source(self, name: str, src: DataverseSource, info: dict[str, Any]) -> int:
        """Stream the source into its table page by page; returns the rows staged.

        After each page the rows are committed and `source:<name>` records the paging
        position (request text index, page number, paging cookie), so a resumed run
        continues with the next page instead of reading the source again."""
        conn = self.conn(src.profile)
        node = f"source:{name}"
        # Rows to stop after when the requested top is above Dataverse's 5000-per-request cap.
        limit: int | None = None
        # The query's own sort (and TOP), re-applied to the staged rows when Dataverse can't
        # page it; the sort values are staged in hidden columns until then.
        paging: fetchpaging.PagingPlan | None = None
        if src.fetchxml:
            raw = ET.fromstring(src.fetchxml)
            names = {e.get("name", "") for e in raw.iter() if e.tag in ("entity", "link-entity")}
            metas = {n.lower(): await self._entity(n, conn) for n in names if n}
            paging = fetchpaging.plan_paging(src.fetchxml, lambda n: metas.get(n.lower()))
            root, shape = dvsource.prepare_fetch(
                paging.fetchxml if paging else src.fetchxml,
                lambda n: metas.get(n.lower()),
                self._wanted,
            )
            if root.get("top", "").isdigit() and int(root.get("top", "0")) > 5000:
                limit = int(root.attrib.pop("top"))
        else:
            assert src.sql is not None
            provider = self.metadata
            if provider is None:
                from d365tool.query_runner import load_metadata, table_names

                assert conn.cache is not None
                await load_metadata(conn.cache, table_names(src.sql))
                provider = conn.cache.provider()
            try:
                tq = translate(src.sql, provider)
            except SqlTranslationError as e:
                raise ValueError(f"source {name}: {e}") from None

            def lookup(n: str) -> EntityMeta | None:
                try:
                    return provider.get_entity(n)
                except KeyError:
                    return None

            paging = fetchpaging.plan_paging(tq.fetchxml, lookup, tq.top)
            root = ET.fromstring(paging.fetchxml if paging else tq.fetchxml)
            if tq.top is not None and "top" not in root.attrib and paging is None:
                limit = tq.top
            shape = dvsource.FetchShape(
                tq.entity, [dvsource.FetchColumn(c.name, (c.fetch_key,)) for c in tq.columns]
            )
        meta = await self._entity(shape.entity, conn)
        if meta is None:
            raise ValueError(f"source {name}: no entity '{shape.entity}'")
        info["entity"] = meta.logical_name
        sort_cols: list[str] = []
        if paging is not None:
            sort_cols = [f"{_SORT_PREFIX}{i}" for i in range(len(paging.sort))]
            self._ev("warning", node, message=paging.warning)
            if paging.top is not None:
                self.report.warnings.append(f"source {name}: {paging.warning}")  # type: ignore[union-attr]
        if src.key_filter:
            kf = src.key_filter
            table = self._resolve_table(kf.from_)
            col = {c.lower(): c for c in self._columns(table)}.get(kf.column.lower())
            if col is None:
                raise ValueError(f"source {name}: key_filter column '{kf.column}' not in {table}")
            assert self.db is not None
            vals = (r[0] for r in self.db.execute(f"SELECT {q(col)} FROM {q(table)}"))
            keys = dvsource.distinct_keys(vals)
            info["keys"] = len(keys)
            info["key_requests"] = (len(keys) + kf.batch_size - 1) // kf.batch_size
            texts = [
                dvsource.add_in_filter(root, kf.attribute, keys[i : i + kf.batch_size])
                for i in range(0, len(keys), kf.batch_size)
            ]
        else:
            texts = [ET.tostring(root, encoding="unicode")]
        columns = dvsource.order_columns(list(shape.columns), src.columns)
        start = {"text": 0, "page": 1, "cookie": None, "rows": 0}
        cp = self._cp(node)
        if cp and not cp.get("done") and cp.get("hash") == self._node_hash(name.lower()):
            if self._has_table(name) and cp.get("page"):
                start = {k: cp.get(k) for k in start}
                start["page"] = int(cp["page"]) + 1
                known = {c.name.lower() for c in columns}
                columns += [
                    dvsource.FetchColumn(n, tuple(k))
                    for n, k in cp.get("columns") or []
                    if n.lower() not in known
                ]
                if cp.get("last"):
                    start["text"] = int(cp["text"]) + 1
                    start["page"], start["cookie"] = 1, None
                assert self.db is not None
                self.db.execute(f"DELETE FROM {q(name)} WHERE rowid > ?", (int(cp["rows"]),))
                self.db.commit()
                self.log(
                    f"source {name}: continuing after {cp['rows']} rows "
                    f"(request {int(start['text']) + 1}, page {start['page']})"
                )
                self._ev("warning", node, message=f"continuing after {cp['rows']} staged rows")
            else:
                self.report.warnings.append(  # type: ignore[union-attr]
                    f"source {name}: the earlier attempt left no paging position; read again"
                )
        total = None
        if self.opts.count_rows and not src.key_filter and "top" not in root.attrib:
            total = await _count_rows(conn.client, meta, root)
            if total is not None and limit is not None:
                total = min(total, limit)
            if total is not None:
                info["estimated_rows"] = total
        staged = int(start["rows"] or 0)
        if staged == 0:
            self._create(name, [c.name for c in columns] + sort_cols)
            assert self.db is not None
            self.db.commit()
        pages = 0
        headers = {"Prefer": 'odata.include-annotations="*"'}
        for ti in range(int(start["text"] or 0), len(texts)):
            tree = ET.fromstring(texts[ti])
            page = int(start["page"]) if ti == start["text"] else 1
            cookie = start["cookie"] if ti == start["text"] else None
            while True:
                await self.gate(node if pages == 0 else f"{node}/page:{pages + 1}")
                params = _page_params(tree, page, cookie)
                data = await self._outage_retry(
                    conn.client,
                    f"{node} page {page}",
                    lambda params=params: conn.client.get(meta.entity_set_name, params, headers),
                )
                pages += 1
                recs = data.get("value", [])
                if total is None and len(texts) == 1:
                    total = _annotated_count(data, limit)
                if limit is not None:
                    recs = recs[: max(0, limit - staged)]
                if shape.all_attributes:
                    known = {c.name.lower() for c in columns}
                    new = [
                        c
                        for c in dvsource.all_attribute_columns(recs)
                        if c.name.lower() not in known
                    ]
                    for c in new:
                        assert self.db is not None
                        self.db.execute(f"ALTER TABLE {q(name)} ADD COLUMN {q(c.name)}")
                    columns += new
                cols = [c.name for c in columns]
                rows = [dvsource.record_row(r, columns) for r in recs]
                if paging is not None:
                    cols += sort_cols
                    for row, rec in zip(rows, recs, strict=True):
                        row.update(zip(sort_cols, paging.values(rec), strict=True))
                self._append(name, cols, rows)
                assert self.db is not None
                self.db.commit()
                staged += len(recs)
                more = bool(data.get(MORE_RECORDS_KEY)) and "top" not in tree.attrib
                if limit is not None and staged >= limit:
                    more = False
                elif not more and fetchpaging.stopped_at_legacy_limit(
                    staged,
                    len(recs),
                    fetchpaging.page_size_of(tree),
                    False,
                    data.get(PAGING_COOKIE_KEY) or cookie,
                ):
                    raise ValueError(
                        f"source {name}: Dataverse stopped returning rows at {staged:,} (its "
                        "50,000-record limit for page-numbered queries); the source would be "
                        "incomplete"
                    )
                if more:
                    cookie = _extract_cookie(data.get(PAGING_COOKIE_KEY))
                self._checkpoint(
                    node,
                    {
                        "done": False,
                        "rows": staged,
                        "text": ti,
                        "page": page,
                        "cookie": cookie if more else None,
                        "last": not more,
                        "columns": [[c.name, list(c.keys)] for c in columns],
                        "hash": self._node_hash(name.lower()),
                    },
                )
                self._progress(node, staged, total, phase="read", force=not more)
                if not more:
                    break
                page += 1
        info["pages"] = pages
        if paging is not None:
            self._sort_staged(name, paging)
            staged = self._count(name)
        if src.columns:
            self._declared_order(name, src.columns)
        return staged

    def _declared_order(self, table: str, declared: list[str]) -> None:
        """Put a staged table's columns in the order the source's `columns:` lists them
        (others after); rewritten only when they aren't already (e.g. all-attributes)."""
        assert self.db is not None
        have = self._columns(table)
        want = dvsource.declared_order(have, declared)
        if want == have:
            return
        tmp = f"{table}__order"
        self.db.execute(f"DROP TABLE IF EXISTS {q(tmp)}")
        self.db.execute(
            f"CREATE TABLE {q(tmp)} AS SELECT {', '.join(q(c) for c in want)} "
            f"FROM {q(table)} ORDER BY rowid"
        )
        self.db.execute(f"DROP TABLE {q(table)}")
        self.db.execute(f"ALTER TABLE {q(tmp)} RENAME TO {q(table)}")
        self.db.commit()

    def _sort_staged(self, table: str, plan: fetchpaging.PagingPlan) -> None:
        """Rewrite a staged table in the query's original order (de-duplicated for DISTINCT),
        keep its TOP rows and drop the hidden sort columns."""
        assert self.db is not None
        have = self._columns(table)
        hidden = [f"{_SORT_PREFIX}{i}" for i in range(len(plan.sort))]
        if not all(h in have for h in hidden):
            return
        visible = ", ".join(q(c) for c in have if not c.startswith(_SORT_PREFIX))
        group = ""
        if plan.distinct:
            group = " GROUP BY " + ", ".join(f"{q(c)} COLLATE NOCASE" for c in have)
        terms = ", ".join(
            f"{q(h)} COLLATE NOCASE{' DESC' if k.descending else ''}"
            for h, k in zip(hidden, plan.sort, strict=True)
        )
        if group:
            terms = f"{terms}, MIN(rowid)" if terms else "MIN(rowid)"
        order = f" ORDER BY {terms}" if terms else ""
        top = f" LIMIT {int(plan.top)}" if plan.top is not None else ""
        tmp = f"{table}__sorted"
        self.db.execute(f"DROP TABLE IF EXISTS {q(tmp)}")
        self.db.execute(
            f"CREATE TABLE {q(tmp)} AS SELECT {visible} FROM {q(table)}{group}{order}{top}"
        )
        self.db.execute(f"DROP TABLE {q(table)}")
        self.db.execute(f"ALTER TABLE {q(tmp)} RENAME TO {q(table)}")
        self.db.commit()

    def _resolve_table(self, name: str) -> str:
        assert self.db is not None
        row = self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND lower(name)=?", (name.lower(),)
        ).fetchone()
        if row is None:
            raise ValueError(f"table '{name}' doesn't exist yet")
        return str(row[0])

    def _stopping(self) -> bool:
        """A stop was requested (polled while a script step runs)."""
        try:
            return self.control.state in (RunState.STOPPING, RunState.STOPPED)
        except Exception:  # noqa: BLE001 - a store hiccup must not fail the script
            return False

    def _pausing(self) -> bool:
        """A pause was requested (polled while a script step runs)."""
        try:
            return self.control.state in (RunState.PAUSING, RunState.PAUSED)
        except Exception:  # noqa: BLE001
            return False

    def _script_inputs(self, step: Any) -> list[str]:
        return [table_ref(i) for i in step.script.inputs]

    def _script_checkpoint(self, step: Any, key: str, position: dict[str, Any]) -> None:
        """Commit a paused or stopped script's output so far and record where it got to."""
        assert self.db is not None
        self.db.commit()
        self._checkpoint(
            key,
            {
                **position,
                "inputs": self._content_hash(self._script_inputs(step)),
                "hash": self._node_hash(step.name.lower()),
            },
        )

    def _script_restart_note(self, node: str, what: str, note: str) -> None:
        """Say plainly (run log and run view) that a paused / stopped script starts over."""
        msg = f"{node}: {what}; {note or 'the script starts over when the run continues'}"
        self.log(msg)
        self._ev("warning", node, message=msg)

    def _script_resume(self, step: Any, key: str) -> dict[str, Any] | None:
        """Where an earlier attempt's script stopped, if its definition and inputs are the
        same (the output tables are checked when the script starts)."""
        cp = self._cp(key)
        if not cp or cp.get("done") or cp.get("hash") != self._node_hash(step.name.lower()):
            return None
        try:
            if cp.get("inputs") != self._content_hash(self._script_inputs(step)):
                return None
        except (ValueError, sqlite3.Error):
            return None
        return {"input": cp.get("input"), "tables": cp.get("tables")}

    def _check_set_columns(self, node: str, step: Any) -> None:
        """Warn when a UNION / INTERSECT / EXCEPT over `*` combines tables whose columns
        differ in name or order (they are combined by position)."""
        from d365tool.jobs.sqlcheck import star_set_mismatches

        assert self.db is not None and self.report is not None
        try:
            found = star_set_mismatches(step.sql, self.db, self.vars)
        except Exception as e:  # noqa: BLE001 - a lint must never stop the run
            self.log(f"{node}: set operations not checked: {type(e).__name__}: {e}")
            return
        for m in found:
            msg = f"step {step.name}: {m.message(columns=True)}"
            self.report.warnings.append(msg)
            self.log(f"warning: {msg}")
            self._ev("warning", node, message=msg)

    async def _step(self, step: Any) -> None:
        assert self.db is not None and self.report is not None
        node = f"step:{step.name}"
        low = step.name.lower()
        done = self._done(low)
        if done is not None and all(self._has_table(t) for t in done.get("tables", {})):
            if self._content_hash(list(done.get("tables", {}))) == done.get("content"):
                self.report.steps.update(done.get("tables", {}))
                self.vars.update(done.get("vars") or {})
                self.report.vars.update(self.vars)
                self._skipped(low, done)
                self._run_checks(node, step.name, step.checks)
                return
            self.log(f"{node}: its tables changed since the earlier attempt; running it again")
        self._redone.add(low)
        await self.gate(node)
        self._ev("node_started", node)
        quality.before_step(self.db, self.store, self.job, step)
        if step.sql is not None:
            self._check_set_columns(node, step)
        script_key = f"{node}/script"
        resume = self._script_resume(step, script_key) if step.script is not None else None
        if resume is not None:
            self.log(f"{node}: continuing after {resume['input']} input rows")
        while True:
            control = ScriptControl(
                stop=self._stopping,
                pause=self._pausing,
                checkpoint=lambda pos: self._script_checkpoint(step, script_key, pos),
                resume=resume,
                progress=lambda done, total: self._progress(node, done, total, phase="run"),
            )
            try:
                counts = execute_step(
                    self.db,
                    step,
                    self.vars,
                    base_dir=self.base_dir,
                    log=self.log,
                    stop=self._stopping,
                    script_control=control,
                )
                break
            except ScriptPaused as e:
                self.db.rollback()
                resume = e.position
                at = resume["input"] if resume else 0
                if resume:
                    self.log(f"{node}: paused after {at} input rows")
                else:
                    self._script_restart_note(node, "paused", e.note)
                await self.gate(f"{node}/row:{at}")
                self.log(
                    f"{node}: resuming after {at} input rows"
                    if resume
                    else f"{node}: running the script again from the start"
                )
            except ScriptStopped as e:
                self.db.rollback()
                if e.position is None:
                    self._script_restart_note(node, "stopped", e.note)
                await self.gate(node)
                self.report.errors.append(f"step {step.name}: the script was stopped")
                raise _Stop from None
            except (StepError, NeedColumns) as e:
                self.report.errors.append(f"step {step.name}: {e}")
                self.log(f"error in step {step.name}: {e}")
                raise _Stop from None
        if step.script is not None and self.control.get_checkpoint(script_key):
            self._checkpoint(script_key, {"done": True})
        self.db.commit()
        quality.after_step(
            self.db,
            step,
            self.report.profiles,
            base_dir=self.base_dir,
            run_dir=self.run_dir,
            dry_run=self.opts.dry_run,
            log=self.log,
        )
        self.report.vars.update(self.vars)
        for table, n in counts.items():
            self.report.steps[table] = n
            self.log(
                f"step {step.name}: {table}: {n} rows"
                if table != step.name
                else f"step {step.name}: {n} rows"
            )
        changed = {k: v for k, v in self.vars.items() if self._vars0.get(k) != v}
        self._checkpoint(
            node,
            {
                "done": True,
                "rows": counts.get(step.name, sum(counts.values())),
                "tables": counts,
                "content": self._content_hash(list(counts)),
                "vars": changed,
                "hash": self._node_hash(low),
            },
        )
        self._ev("node_finished", node, rows=counts.get(step.name))
        self._run_checks(node, step.name, step.checks)

    def _content_hash(self, tables: list[str]) -> str:
        """Hash of tables' rows, read with a cursor (detects a staging table changed since
        a checkpoint)."""
        assert self.db is not None
        h = hashlib.sha256()
        for t in sorted(tables):
            real = self._resolve_table(t)
            cur = self.db.execute(f"SELECT * FROM {q(real)} ORDER BY rowid")
            h.update(repr([c[0] for c in cur.description]).encode())
            while True:
                rows = cur.fetchmany(STAGE_ROWS)
                if not rows:
                    break
                h.update(repr(rows).encode())
        return h.hexdigest()[:32]

    # checks

    def _run_checks(self, node: str, table: str, checks: list[Check]) -> None:
        """Run a source's or step's checks; job-level ones run once their tables exist."""
        for c in checks:
            self._check(node, c.table or table, c)

    def _run_due_checks(self, final: bool = False) -> None:
        if not self._pending_checks:
            return
        due = []
        for c in self._pending_checks:
            if final or all(self._has_table(t) for t in check_tables(c, c.table)):
                due.append(c)
        for c in due:
            self._pending_checks.remove(c)
            self._check("job", c.table, c)

    def _check(self, node: str, table: str | None, check: Check) -> None:
        assert self.db is not None and self.report is not None
        res = run_check(
            self.db,
            check,
            node=node,
            table=table,
            vars=self.vars,
            sample_dir=self.run_dir / "checks",
        )
        self.report.checks.append(res)
        kind = "check_passed" if res.passed else "check_failed"
        self._ev(
            kind,
            f"check:{table or node}",
            rows=res.failing or None,
            message=f"{res.check}: {res.message}",
            data=res.model_dump(),
        )
        where = f"check {res.check} on {table or 'the job'}"
        if res.passed:
            self.log(f"{where}: passed ({res.message})")
            return
        if res.severity == "warn":
            self.report.warnings.append(f"{where}: {res.message}")
            self.log(f"warning: {where}: {res.message}")
            return
        msg = f"{where}: {res.message}" + (
            f" (sample: {res.sample_file})" if res.sample_file else ""
        )
        self.report.errors.append(msg)
        self.log(f"error: {msg}")
        if not self.opts.dry_run:
            raise _Stop

    def _select(
        self, table: str, when: str | None, exprs: dict[str, str] | None = None
    ) -> tuple[list[str], list[dict[str, Any]]]:
        assert self.db is not None
        extra = "".join(f", ({e}) AS {q(c)}" for c, e in (exprs or {}).items())
        where = f" WHERE ({when})" if when else ""
        sql = f"SELECT *{extra} FROM {q(table)}{where} ORDER BY rowid"
        cur = self.db.execute(sql, self.vars)
        names = [c[0] for c in cur.description]
        return names, [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

    def _chunks(
        self, table: str, when: str | None, exprs: dict[str, str] | None, size: int
    ) -> tuple[list[str], int, Iterator[list[dict[str, Any]]]]:
        """(column names, rows selected, chunks of rows) read with a cursor; at least one
        (possibly empty) chunk. The cursor opens with the first chunk and closes with the
        last, so chunks that are never read (a resume reusing its plans) leave no statement
        open: SQLite refuses to drop a table while one is."""
        assert self.db is not None
        db = self.db
        extra = "".join(f", ({e}) AS {q(c)}" for c, e in (exprs or {}).items())
        where = f" WHERE ({when})" if when else ""
        sql = f"SELECT *{extra} FROM {q(table)}{where} ORDER BY rowid"
        total = int(db.execute(f"SELECT count(*) FROM {q(table)}{where}", self.vars).fetchone()[0])
        probe = db.execute(sql + " LIMIT 0", self.vars)
        names = [c[0] for c in probe.description]
        probe.close()
        params = dict(self.vars)

        def gen() -> Iterator[list[dict[str, Any]]]:
            cur = db.execute(sql, params)
            try:
                first = True
                while True:
                    got = cur.fetchmany(max(1, size))
                    if not got:
                        if first:
                            yield []
                        return
                    first = False
                    yield [dict(zip(names, r, strict=True)) for r in got]
            finally:
                cur.close()

        it = gen()
        # Closed by `_finish` before the staging database if a failure left it open.
        self._cursors.append(it)
        return names, total, it

    # destinations

    async def _destination(self, i: int) -> None:
        d = self.job.destinations[i]
        rep = self.report
        assert rep is not None
        low = f"dest[{i}]"
        nid = self._node_id(low)
        label = destination_label(self.job, i)
        done = self._done(low)
        if done is not None and (not d.name or self._has_table(d.name)):
            prev = DestinationReport.model_validate(done["report"])
            rep.destinations.append(prev)
            self._failed_rows += int(done.get("failed_rows", 0))
            # Later destinations number their placeholder ids after this one's.
            self._placeholders += prev.placeholders_made
            rep.change_files += [f for f in (prev.change_file, prev.rejected_file) if f]
            if prev.change_file:
                self._change_names.add(Path(prev.change_file).stem.lower())
            self._skipped(low, done)
            return
        if self._done_in_retried(i):
            return
        self._redone.add(low)
        await self.gate(nid)
        self._ev("node_started", nid, data={"file": True} if isinstance(d, FileDestination) else {})
        failed_before = self._failed_rows
        if isinstance(d, FileDestination):
            target = target_label(d, self.path) if d.connection else d.path
            dr = DestinationReport(index=i, label=label, type=d.type, target=target)
        elif isinstance(d, DbDestination):
            dr = DestinationReport(index=i, label=label, type=d.type, target=d.table, action=d.mode)
        elif isinstance(d, EmailDestination):
            dr = DestinationReport(
                index=i, label=label, type="email", target=", ".join(d.to), action=d.mode
            )
        elif isinstance(d, HttpDestination):
            dr = DestinationReport(index=i, label=label, type="http", target=d.url, action=d.method)
        elif isinstance(d, SqlServerDestination):
            dr = DestinationReport(
                index=i, label=label, type="sqlserver", target=d.table, action=d.mode
            )
        elif isinstance(d, ODataDestination):
            dr = DestinationReport(
                index=i, label=label, type=d.type, target=d.entity, action=d.action
            )
        else:
            dr = DestinationReport(
                index=i, label=label, type="dataverse", target=d.entity, action=d.action
            )
        rep.destinations.append(dr)
        dr.output_table = d.name
        dr.description = getattr(d, "description", None)
        dr.exception_list = isinstance(d, FileDestination) and lists_exceptions(d)
        table = self._resolve_table(d.from_)
        cols = self._columns(table)
        if not d.enabled:
            dr.status = "disabled"
            self.log(f"{label}: disabled, skipped")
            extra = list(HTTP_OUTPUT_COLUMNS) if isinstance(d, HttpDestination) else []
            if isinstance(d, ODataDestination):
                self._odata_outputs(d, cols, [], [])
            else:
                self._outputs(d, cols + extra, [], [])
            self._dest_done(low, dr, 0)
            return
        dr.rows_in = self._count(table)
        self._connection_writes(d, dr)
        if isinstance(d, FileDestination | SqlServerDestination | DbDestination):
            await self._write_guards(d, dr, table, cols)
        try:
            if isinstance(d, FileDestination):
                self._file_destination(d, dr, table, cols)
            elif isinstance(d, HttpDestination):
                await self._http_destination(d, dr, table)
            elif isinstance(d, SqlServerDestination):
                await self._sqlserver_destination(d, dr, table)
            elif isinstance(d, DbDestination):
                await self._db_destination(d, dr, table)
            elif isinstance(d, EmailDestination):
                await self._email_destination(d, dr, table)
            elif isinstance(d, ODataDestination):
                await self._odata_destination(i, d, dr, table, cols)
            else:
                await self._dataverse_destination(i, d, dr, table, cols)
        finally:
            try:
                self._revert_outside(d, dr)
            except Exception as e:  # noqa: BLE001 - capturing never stops a run
                self._revert_warn(dr, f"could not note what was sent ({e})")
        plan_only = self.plan_only(d)
        if self.local_only and plan_only and not isinstance(d, DataverseDestination):
            if not isinstance(d, ODataDestination):
                self._not_local(d, dr)
        if not isinstance(d, DataverseDestination | EmailDestination):
            done_like = sum(dr.counts.values()) if plan_only else dr.written
            if isinstance(d, ODataDestination):
                # A real run counts invalid rows in `failed`; a dry run only in `invalid`.
                rejected = dr.invalid if plan_only else dr.failed
            else:
                rejected = dr.failed + dr.invalid
            held = dr.held_by_guard if getattr(d, "guards", None) else None
            self._reconcile(dr, done_like, dr.unchanged, dr.skipped, rejected, held=held)
        self._dest_done(low, dr, self._failed_rows - failed_before)

    def _connection_writes(self, d: Any, dr: DestinationReport) -> None:
        """A destination that sends through a read-only data connection: a real run fails
        it before anything is sent; a dry run says a real run would."""
        names = writeguard.read_only_connections(writeguard.write_connections(d))
        if not names:
            return
        if not self.plan_only(d):
            self._fail(dr, writeguard.read_only_refusal(names[0]), stop=True)
        if self.opts.dry_run:
            for n in names:
                dr.warnings.append(writeguard.connection_note(n))

    def _dest_done(self, low: str, dr: DestinationReport, failed_rows: int) -> None:
        nid = self._node_id(low)
        d = self.job.destinations[int(low[5:-1])]
        self._checkpoint(
            nid,
            {
                "done": True,
                "rows": dr.rows_selected,
                "report": dr.model_dump(mode="json"),
                "failed_rows": failed_rows,
                "hash": self._node_hash(low),
            },
        )
        self._ev(
            "node_finished",
            nid,
            rows=dr.written,
            data={
                "status": dr.status,
                "planned": sum(dr.counts.values()),
                "written": dr.written,
                "failed": dr.failed,
                "skipped": dr.skipped + dr.unchanged,
                "invalid": dr.invalid,
                "planned_only": self.plan_only(d),
            },
        )

    def _reconcile(
        self,
        dr: DestinationReport,
        written: int,
        unchanged: int,
        skipped: int,
        rejected: int,
        not_sent: int = 0,
        extra: dict[str, int] | None = None,
        held: int | None = None,
    ) -> None:
        """Every input row must be accounted for: input = filtered (by `when`) + written +
        unchanged + skipped + rejected (+ not sent, only when the destination stopped)
        (+ held by guards, when it has guards). A mismatch is a run error."""
        if dr.status not in ("ok", "completed_with_errors", "planned"):
            return
        filtered = dr.rows_in - dr.rows_selected
        dr.reconciliation = {
            "input": dr.rows_in,
            "filtered": filtered,
            "written": written,
            "unchanged": unchanged,
            "skipped": skipped,
            "rejected": rejected,
            "not_sent": not_sent,
            **({HELD: held} if held is not None else {}),
            **(extra or {}),
        }
        accounted = written + unchanged + skipped + rejected + not_sent + (held or 0)
        problems = []
        if filtered < 0:
            problems.append(f"{dr.rows_selected} rows selected from {dr.rows_in}")
        if accounted != dr.rows_selected:
            problems.append(
                f"{dr.rows_selected} rows selected but {accounted} accounted for "
                f"(written {written}, unchanged {unchanged}, skipped {skipped}, rejected "
                f"{rejected}, not sent {not_sent}"
                + (f", held by guards {held}" if held is not None else "")
                + ")"
            )
        elif not_sent:
            problems.append(f"{not_sent} rows were never sent")
        if (
            extra
            and "expected_outcomes" in extra
            and extra.get("stored_outcomes", accounted) != extra["expected_outcomes"]
        ):
            problems.append(
                f"{extra.get('stored_outcomes')} outcomes stored for "
                f"{extra.get('expected_outcomes')} rows sent to the write engine"
            )
        dr.reconciled = not problems
        if problems:
            msg = "reconciliation failed: " + "; ".join(problems)
            dr.errors.append(msg)
            assert self.report is not None
            self.report.errors.append(f"{dr.label}: {msg}")
            self.log(f"error: {dr.label}: {msg}")

    def _fail(self, dr: DestinationReport, msg: str, *, stop: bool) -> None:
        assert self.report is not None
        dr.errors.append(msg)
        dr.status = "error"
        self.report.errors.append(f"{dr.label}: {msg}")
        self.log(f"error: {dr.label}: {msg}")
        if stop:
            raise _Stop

    async def _dataverse_destination(
        self, i: int, d: DataverseDestination, dr: DestinationReport, table: str, cols: list[str]
    ) -> None:
        """Plan the input in chunks, then execute the chunk plans, then build the outputs.

        Nothing is written until every chunk is planned, so invalid rows (errors: fail),
        max_errors and --strict still refuse the whole destination before any write."""
        dry = self.plan_only(d)
        conn = self.conn(d.profile)
        low = f"dest[{i}]"
        nid = self._node_id(low)
        try:
            wm = build_write_mapping(
                d,
                cols,
                job=f"{i + 1:02d}-{safe_name(dr.label, strict=True, max_len=60)}",
                max_records=self.opts.max_records,
            )
        except MappingError as e:
            self._outputs(d, cols, [], [])
            self._fail(dr, str(e), stop=True)
            return
        guard_error = self._guard_config(d, dr, cols)
        if guard_error:
            self._outputs(d, cols, [], [])
            self._fail(dr, guard_error, stop=True)
        # The number columns' precision and range (a cache from before they were kept is
        # read again), for the planning's range checks and the precision check.
        await self._fresh_numbers(d, dr, conn)
        try:
            names, total, chunks = self._chunks(table, d.when, wm.expressions, self.opts.chunk_rows)
        except sqlite3.Error as e:
            self._outputs(d, cols, [], [])
            self._fail(dr, f"when/expression: {e}", stop=True)
            return
        write_cols = names + [c for c in (*wm.constants, *wm.copies) if c not in names]
        input_cols = [c for c in names if c not in wm.synthetic]
        dr.rows_selected = total
        # A local-only run never switches business logic off, so it doesn't warn about it.
        off = set(option_warnings(d)[1]) if self.local_only else set()
        dr.warnings += [w for w in wm.warnings if w not in off]
        assert self.report is not None
        seed = f"{self.report.run_id}:{nid}" if not dry and d.options.deterministic_ids else None
        pcp = self._cp(f"{nid}/plan")
        plans: list[dict[str, Any]] = []
        # Plans of an earlier attempt are reused only if nothing they were made from was
        # redone in this one; otherwise the input is planned again with the same ids
        # (rows already created keep the values they were created with).
        if (
            pcp
            and pcp.get("hash") == self._node_hash(low)
            and not self.job._deps().get(low, set()) & self._redone
            and all(conn.store.get_plan(c["plan_id"]) for c in pcp["chunks"])
        ):
            plans = pcp["chunks"]
            saved = DestinationReport.model_validate(pcp["report"])
            for f in (
                "counts",
                "invalid",
                "unchanged",
                "skipped",
                "first_invalid",
                "samples",
                "warnings",
                "null_keys",
                "placeholder_rows",
                "plan_id",
                "chunks",
                "value_stats",
                "guards",
                "held_by_guard",
                "guard_clamped",
                "guard_stop",
            ):
                setattr(dr, f, getattr(saved, f))
            self.log(f"{dr.label}: reusing the {len(plans)} chunk plan(s) of the earlier attempt")
        elif self._applying:
            # The reviewed dry run's plans, as they were reviewed (or a retry's failed rows).
            try:
                plans = self._reviewed_plans(i, d, dr, conn, nid)
            except _Stop:
                self._outputs(d, input_cols, [], [])
                raise
            await self._guard_stop(d, dr, conn, wm, plans, input_cols, dry)
            self._checkpoint(
                f"{nid}/plan",
                {
                    "chunks": plans,
                    "report": dr.model_dump(mode="json"),
                    "hash": self._node_hash(low),
                },
            )
        else:
            offset = 0
            # Duplicate input rows are found across chunks with a key table in the job
            # database, so on_duplicate_input is exact for any input size.
            keys = (
                InputKeys(self.db, f"_input_keys_{i}")
                if self.db is not None and total > self.opts.chunk_rows
                else None
            )
            for n, rows in enumerate(chunks):
                if n:
                    await self.gate(f"{nid}/plan:{n}")
                for r in rows:
                    for c, v in wm.constants.items():
                        r[c] = v
                    for c, src in wm.copies.items():
                        r[c] = r[src]
                dr.placeholder_rows += sum(
                    1 for r in rows if any(is_placeholder(v) for v in r.values())
                )
                if wm.key_column:
                    dr.null_keys += sum(1 for r in rows if is_empty(r.get(wm.key_column)))
                try:
                    plan = await plan_write(
                        rows,
                        wm.spec,
                        store=conn.store,
                        profile_name=conn.name,
                        client=conn.client,
                        columns=write_cols,
                        metadata=self.metadata,
                        base_dir=self.base_dir,
                        lookup_cache=conn.lookup_cache,
                        id_seed=seed,
                        row_offset=offset,
                        ttl_seconds=JOB_PLAN_TTL,
                        input_keys=keys,
                        chunk=n,
                    )
                except (WriteSpecError, UnknownEntityError) as e:
                    err = ("error", None, None, None, str(e))
                    self._outputs(d, input_cols, rows, [err] * len(rows))
                    self._fail(dr, str(e), stop=not self.opts.dry_run)
                    return
                plans.append(
                    {
                        "plan_id": plan.id,
                        "rows": len(rows),
                        "offset": offset,
                        "total": plan.total,
                        "invalid": plan.invalid_count,
                        "unchanged": plan.unchanged_count,
                        "skipped": plan.skipped_count - plan.unchanged_count,
                    }
                )
                for k, v in plan.counts.items():
                    if v:
                        dr.counts[k] = dr.counts.get(k, 0) + v
                dr.invalid += plan.invalid_count
                dr.unchanged += plan.unchanged_count
                dr.skipped += plan.skipped_count - plan.unchanged_count
                for x in plan.invalid:
                    if len(dr.first_invalid) < SHOW_INVALID:
                        dr.first_invalid.append({**x.model_dump(), "row": x.row + offset})
                dr.samples += plan.samples[: max(0, SHOW_SAMPLES - len(dr.samples))]
                counted = set(stats_warnings(plan.stats))
                dr.warnings += [
                    w for w in plan.warnings if w not in dr.warnings and w not in counted
                ]
                for k, v in plan.stats.items():
                    dr.value_stats[k] = dr.value_stats.get(k, 0) + v
                dr.plan_id = dr.plan_id or plan.id
                offset += len(rows)
                self._progress(nid, offset, total, phase="plan", force=offset >= total)
            if keys is not None:
                for n, issues in keys.retractions().items():
                    dropped = retract_rows(conn.store, plans[n]["plan_id"], issues)
                    gone = sum(dropped.values())
                    plans[n]["total"] -= gone
                    plans[n]["skipped"] += gone
                    dr.skipped += gone
                    for op, k in dropped.items():
                        dr.counts[op] = dr.counts.get(op, 0) - k
                        if not dr.counts[op]:
                            del dr.counts[op]
                keys.drop()
            dr.chunks = len(plans)
            cap = wm.spec.options.max_records
            planned = sum(p["total"] for p in plans)
            if cap is not None and planned > cap:
                self._outputs(d, input_cols, [], [])
                self._fail(
                    dr,
                    f"{planned} records exceeds max_records={cap}; split the input or raise "
                    "the cap",
                    stop=not self.opts.dry_run,
                )
                return
            await self._guard_stop(d, dr, conn, wm, plans, input_cols, dry)
            if not dry and self.job.write_if_unchanged:
                await self._stamp_versions(d, dr, conn, wm, plans, input_cols)
            if not dry:
                self._checkpoint(
                    f"{nid}/plan",
                    {
                        "chunks": plans,
                        "report": dr.model_dump(mode="json"),
                        "hash": self._node_hash(low),
                    },
                )
        # Numbers with more decimals than their column keeps (stops a real run by default).
        await self._precision_check(d, dr, conn, wm, plans, input_cols, dry)
        for w in stats_warnings(dr.value_stats):
            if w not in dr.warnings:
                dr.warnings.append(w)
        if dr.placeholder_rows:
            msg = (
                f"{dr.placeholder_rows} rows carry dry-run placeholder ids from an earlier "
                "destination"
            )
            if msg not in dr.warnings:
                dr.warnings.append(msg)
        strict_error = None
        if wm.key_column and dr.null_keys:
            msg = (
                f"{dr.null_keys} of {total} rows have no {d.match.primary_key} "
                f"(column '{wm.key_column}'); this upsert will CREATE new records for them"
            )
            if self.opts.strict:
                strict_error = msg + " (--strict)"
            elif msg not in dr.warnings:
                dr.warnings.append(msg)
        for w in dr.warnings:
            self.log(f"warning: {dr.label}: {w}")
        if strict_error and not self.opts.dry_run:
            self._outputs(d, input_cols, [], [])
            self._fail(dr, strict_error, stop=True)
        if strict_error:
            self._fail(dr, strict_error, stop=False)
        self.log(
            f"{dr.label}: {total} rows -> "
            + ", ".join(f"{k} {v}" for k, v in dr.counts.items())
            + f", invalid {dr.invalid}, skipped {dr.skipped}"
            + (f" ({len(plans)} chunks)" if len(plans) > 1 else "")
        )
        if dry:
            dr.status = "planned"
            if not self.local_only:
                await self._logic_preview(d, dr, conn)
            if dr.invalid and wm.spec.errors.mode == "fail" and not self.writes_changes:
                dr.warnings.append(
                    f"{dr.invalid} invalid rows and errors mode is 'fail': a real run stops here"
                )
            tallies = await self._dv_outputs_changes(d, dr, conn, wm, plans, input_cols, None)
            self._reconcile_dv(dr, tallies, plans, {})
            self._review_dest(i, dr, conn)
            return
        max_errors = wm.spec.errors.max_errors
        refuse = None
        if max_errors is not None and dr.invalid > max_errors:
            refuse = (
                f"{dr.invalid} invalid rows exceeds max_errors={max_errors}; nothing written here"
            )
        elif dr.invalid and wm.spec.errors.mode == "fail":
            first = dr.first_invalid[0]
            refuse = (
                f"{dr.invalid} invalid rows; nothing written here (errors: fail). "
                f"First: row {first['row']} {first['code']}: {first['message']}"
            )
        if refuse:
            await self._dv_outputs_changes(d, dr, conn, wm, plans, input_cols, {})
            self._fail(dr, refuse, stop=True)
        folder = self.run_dir / (wm.spec.job or "dataverse")
        self.log(f"{dr.label}: {self._pace(conn, wm.spec.options)}")
        results: dict[int, RunResult] = {}
        self._register_recheck(d, dr, conn, wm, nid)
        self._revert_wm[dr.index] = wm
        async with self._logic_off(d, dr, conn):
            stop_why = await self._write_chunks(
                d, dr, conn, nid, plans, folder, total, input_cols, results
            )
        if results:
            first = results[min(results)]
            dr.write_run_id = first.run_id
            dr.log_dir = first.log_dir
            counts: dict[str, int] = {}
            for res in results.values():
                for name, op in RESULT_OPS.items():
                    if res.counts.get(name):
                        counts[op] = counts.get(op, 0) + res.counts[name]
            dr.counts = counts
            # Rows a guard held back are logged as skipped; they are counted apart.
            dr.skipped = sum(r.counts.get("skipped", 0) for r in results.values()) - sum(
                int(p.get("held") or 0) for n, p in enumerate(plans) if n in results
            )
            dr.unchanged = sum(r.counts.get("unchanged", 0) for r in results.values())
            dr.skipped += sum(p["skipped"] for n, p in enumerate(plans) if n not in results)
            dr.unchanged += sum(p["unchanged"] for n, p in enumerate(plans) if n not in results)
            dr.written = sum(r.written for r in results.values())
            statuses = {r.status for r in results.values()}
            dr.status = (
                "failed"
                if stop_why
                else "completed_with_errors"
                if "completed_with_errors" in statuses
                else "ok"
            )
        else:
            dr.status = "ok"
            dr.counts = {}
        tallies = await self._dv_outputs_changes(d, dr, conn, wm, plans, input_cols, results)
        dr.failed = tallies.get("failed", 0)
        if d.errors.mode == "ignore":
            if dr.failed:
                dr.warnings.append(f"{dr.failed} failed rows ignored (errors: ignore)")
            if dr.status == "completed_with_errors":
                dr.status = "ok"
        else:
            self._failed_rows += dr.failed
            if dr.failed and dr.status == "ok":
                dr.status = "completed_with_errors"
        await self._changed_rows(d, dr, conn, wm, plans, results, tallies)
        self.log(f"{dr.label}: {dr.status}; written {dr.written}, failed {dr.failed}")
        self._reconcile_dv(dr, tallies, plans, results)
        if d.options.verify_writes and results and not stop_why:
            await self._read_back(d, dr, conn, wm, plans, results)
        if d.verify is not None and not stop_why:
            await self._verify(d, dr, conn, plans, results)
        if stop_why:
            self._fail(dr, stop_why, stop=True)

    async def _write_chunks(
        self,
        d: DataverseDestination,
        dr: DestinationReport,
        conn: Conn,
        nid: str,
        plans: list[dict[str, Any]],
        folder: Path,
        total: int,
        input_cols: list[str],
        results: dict[int, RunResult],
    ) -> str | None:
        """Execute the chunk plans in order, filling `results`; why it stopped early, if so."""
        max_errors = d.errors.max_errors
        failed_total = 0
        stop_why = None
        base = 0
        for n, ch in enumerate(plans):
            if not ch["total"]:
                base += ch["rows"]
                continue
            key = f"{nid}/chunk:{n}"
            cp = self._cp(key)
            res = None
            if cp and cp.get("done") and cp.get("plan_id") == ch["plan_id"]:
                res = _write_result(conn.store, cp["write_run_id"])
            if res is None and max_errors is not None and failed_total + ch["invalid"] > max_errors:
                stop_why = (
                    f"stopped: {failed_total + ch['invalid']} failed rows exceeds "
                    f"max_errors={max_errors}"
                )
                break
            if res is None:
                await self._capture_safely(
                    dr, self._revert_before_chunk(d, dr, conn, n, ch["plan_id"])
                )
                try:
                    res = await self._execute_chunk(
                        conn, nid, n, ch, folder, base, total, failed_total
                    )
                except WriteGuardError as e:
                    await self._dv_outputs(d, dr, conn, plans, input_cols, results)
                    self._fail(dr, str(e), stop=True)
                    return None
                self._checkpoint(
                    key,
                    {
                        "done": True,
                        "plan_id": ch["plan_id"],
                        "write_run_id": res.run_id,
                        "status": res.status,
                    },
                )
            results[n] = res
            await self._capture_safely(dr, self._revert_after_chunk(dr, conn, n, res.run_id))
            dr.write_run_ids.append(res.run_id)
            base += ch["rows"]
            failed_total += res.counts.get("failed", 0)
            if res.status == "failed":
                stop_why = (
                    "stopped on the first failed record (errors: fail)"
                    if d.errors.mode == "fail"
                    else f"stopped: {failed_total} failed rows exceeds max_errors="
                    f"{d.errors.max_errors}"
                )
                break
            if max_errors is not None and failed_total > max_errors:
                stop_why = f"stopped: {failed_total} failed rows exceeds max_errors={max_errors}"
                break
        return stop_why

    async def _logic_preview(
        self, d: DataverseDestination, dr: DestinationReport, conn: Conn
    ) -> None:
        """Dry run: report what disable_plugins / _workflows / _auditing would switch off."""
        o = d.options
        if not (o.disable_plugins or o.disable_workflows or o.disable_auditing):
            return
        try:
            toggles, warns = await logic.find_toggles(
                conn.client,
                d.entity,
                d.action,
                plugins=o.disable_plugins,
                workflows=o.disable_workflows,
                auditing=o.disable_auditing,
            )
        except DataverseError as e:
            dr.warnings.append(f"could not read what would be switched off: {e.message}")
            return
        dr.logic_off = [t.label for t in toggles]
        dr.warnings += warns
        dr.warnings.append(f"would switch off while writing: {logic.describe(toggles)}")

    async def _restore_left_off(self, conn: Conn) -> None:
        """Switch back on what an earlier load on this connection left switched off."""
        if conn.name.lower() in self._logic_checked:
            return
        self._logic_checked.add(conn.name.lower())
        if not conn.store.open_logic_toggles():
            return
        res = await logic.restore_open(conn.client, conn.store)
        assert self.report is not None
        for x in res.restored:
            self.log(f"switched {x} back on (left off by an earlier load)")
        for x in res.failed:
            msg = (
                f"could not switch {x} back on; run `d365 runs restore-logic --profile {conn.name}`"
            )
            self.report.warnings.append(msg)
            self.log(f"error: {msg}")
        for x in res.held:
            self.log(f"warning: {x} is switched off by a load that may still be running")

    @asynccontextmanager
    async def _logic_off(
        self, d: DataverseDestination, dr: DestinationReport, conn: Conn
    ) -> AsyncIterator[None]:
        """Switch the destination's plug-in steps / workflows / auditing off around the
        writes, and back on however the writes end."""
        await self._restore_left_off(conn)
        o = d.options
        if not (o.disable_plugins or o.disable_workflows or o.disable_auditing):
            yield
            return
        if not conn.profile.allow_writes:
            self._fail(
                dr,
                f"Profile '{conn.name}' is read-only; switching business logic off needs "
                "`allow_writes: true`",
                stop=True,
            )
        try:
            toggles, warns = await logic.find_toggles(
                conn.client,
                d.entity,
                d.action,
                plugins=o.disable_plugins,
                workflows=o.disable_workflows,
                auditing=o.disable_auditing,
            )
        except DataverseError as e:
            self._fail(dr, f"could not read what to switch off: {e.message}", stop=True)
            raise
        dr.warnings += warns
        assert self.report is not None
        sw: logic.Switched | None = None
        try:
            async with logic.switched_off(
                conn.client,
                conn.store,
                toggles,
                owner=f"job {self.job.job}, run {self.report.run_id}, {dr.label}",
                run_id=self.report.run_id,
            ) as sw:
                dr.logic_off = [t.label for t in sw.off]
                self.log(f"{dr.label}: switched off {logic.describe(sw.off)}")
                yield
        except logic.LogicSwitchError as e:
            self._fail(dr, str(e), stop=True)
        finally:
            back = [t for t in sw.off if t.label not in sw.gone] if sw is not None else []
            if back:
                self.log(f"{dr.label}: switched back on {logic.describe(back)}")
            for x in sw.gone if sw is not None else []:
                self.log(f"warning: {dr.label}: {x} {logic.GONE_NOTE}")
            for x in sw.restore_failed if sw is not None else []:
                msg = (
                    f"could not switch {x} back on; run `d365 runs restore-logic --profile "
                    f"{conn.name}`"
                )
                dr.warnings.append(msg)
                self.log(f"error: {dr.label}: {msg}")

    async def _execute_chunk(
        self,
        conn: Conn,
        nid: str,
        n: int,
        ch: dict[str, Any],
        folder: Path,
        base: int,
        total: int,
        failed_before: int = 0,
    ) -> RunResult:
        async def gate(b: int) -> None:
            await self.gate(f"{nid}/chunk:{n}/batch:{b}")

        def progress(done: int, _: int) -> None:
            self._progress(nid, base + done, total, phase="write")

        plan_row = conn.store.get_plan(ch["plan_id"])
        wr_id = plan_row["executed_run_id"] if plan_row else None
        if wr_id is None:
            return await execute_plan(
                ch["plan_id"],
                client=conn.client,
                store=conn.store,
                profile_name=conn.name,
                profile=conn.profile,
                log_root=self.run_dir,
                log_dir=folder,
                gate=gate,
                on_progress=progress,
                failed_before=failed_before,
                recheck=self._rechecks.get(nid),
            )
        wr = conn.store.get_run(wr_id)
        if wr is not None and wr["status"] in ("ok", "completed_with_errors", "failed"):
            got = _write_result(conn.store, wr_id)
            if got is not None:
                return got
        self.log(f"{nid}: chunk {n}: continuing write run {wr_id}")
        self._ev("warning", nid, message=f"continuing write run {wr_id} (chunk {n})")
        return await resume_run(
            wr_id,
            client=conn.client,
            store=conn.store,
            profile_name=conn.name,
            profile=conn.profile,
            gate=gate,
            on_progress=progress,
            failed_before=failed_before,
            recheck=self._rechecks.get(nid),
        )

    def _reconcile_dv(
        self,
        dr: DestinationReport,
        tallies: dict[str, int],
        plans: list[dict[str, Any]],
        results: dict[int, RunResult],
    ) -> None:
        dry = self.opts.dry_run or self.local_only
        if dry:
            written = sum(v for k, v in tallies.items() if k.startswith("would_"))
        else:
            written = sum(tallies.get(k, 0) for k in WRITTEN_RESULTS)
        rejected = tallies.get("failed", 0) + tallies.get("invalid", 0) + tallies.get("error", 0)
        # Not written because the record changed since it was read (counted with rejected).
        rejected += tallies.get(CHANGED, 0)
        extra: dict[str, int] = {}
        if tallies.get(CHANGED):
            extra[CHANGED] = tallies[CHANGED]
        complete = [n for n, r in results.items() if r.status in ("ok", "completed_with_errors")]
        if complete:
            extra |= {
                "expected_outcomes": sum(plans[n]["rows"] for n in complete),
                "stored_outcomes": sum(sum(results[n].counts.values()) for n in complete),
            }
        self._reconcile(
            dr,
            written,
            tallies.get("unchanged", 0),
            tallies.get("skipped", 0),
            rejected,
            tallies.get("not_sent", 0),
            extra,
            held=tallies.get(HELD, 0) if dr.guards or tallies.get(HELD) else None,
        )

    def _change_paths(self, dr: DestinationReport) -> tuple[Path, Path]:
        suffix = DRY_RUN_SUFFIX if self.changes_kind == "dry" else ""
        return _change_paths(self.changes_dir, self.job.job, dr.label, self._change_names, suffix)

    async def _dv_outputs_changes(
        self,
        d: DataverseDestination,
        dr: DestinationReport,
        conn: Conn,
        wm: Any,
        plans: list[dict[str, Any]],
        input_cols: list[str],
        results: dict[int, RunResult] | None,
    ) -> dict[str, int]:
        """`_dv_outputs`, plus the change file when the run writes change files."""
        changes = None
        reader = None
        if self.changes_kind:
            changes = await self._dv_changes(d, dr, conn, wm, input_cols)
            if results is None and changes.compare is not None:
                try:
                    reader = self._current_reader(d, dr, conn, wm)
                except Exception as e:  # noqa: BLE001 - the review shows the new values only
                    self.log(f"warning: {dr.label}: can't compare with current values: {e}")
        try:
            tallies = await self._dv_outputs(
                d, dr, conn, plans, input_cols, results, changes, reader
            )
        except BaseException:
            if changes is not None:
                changes.discard()
            raise
        if changes is not None:
            self._changes_done(d, dr, changes, d.errors.mode)
        return tallies

    async def _dv_changes(
        self,
        d: DataverseDestination,
        dr: DestinationReport,
        conn: Conn,
        wm: Any,
        input_cols: list[str],
    ) -> DataverseChanges:
        meta = await self._entity(d.entity, conn)
        match = wm.spec.match
        path, rejected = self._change_paths(dr)
        # Before -> after: planned only (dry and local-only runs), not on a real run's file,
        # which is written after the records changed.
        compare = None
        sets: dict[str, str] = {}
        # A create-only destination has no current records to compare with.
        dry = self.changes_kind in ("dry", "local")
        if meta is not None and self.job.compare and dry and d.action != "create":
            compare = column_attrs(meta)
            sets = await self._lookup_sets(meta, list(wm.spec.columns.values()), conn)
        return DataverseChanges(
            path,
            rejected,
            entity=d.entity,
            primary_id=meta.primary_id_attribute if meta else f"{d.entity.lower()}id",
            match_keys=list(match.alternate_key or match.fields or []),
            mapping=dict(wm.spec.columns),
            input_columns=input_cols,
            choices={
                a.logical_name
                for a in (meta.attributes.values() if meta else ())
                if a.attribute_type.lower() in CHOICE_TYPES
            },
            sent=self.changes_kind == "sent",
            compare=compare,
            sets=sets,
            primary_name=meta.primary_name_attribute if meta else None,
            context=self._review_columns(d, dr, input_cols),
            guarded=bool(d.guards),
        )

    def _review_columns(self, d: Any, dr: DestinationReport, input_cols: list[str]) -> list[str]:
        """A destination's `review_columns` that its input has (a warning for the others)."""
        low = {c.lower() for c in input_cols}
        missing = [c for c in d.review_columns if c.lower() not in low]
        if missing:
            msg = f"review_columns not in '{d.from_}': {', '.join(missing)}"
            dr.warnings.append(msg)
            self.log(f"warning: {dr.label}: {msg}")
        return [c for c in d.review_columns if c.lower() in low]

    async def _lookup_sets(self, meta: EntityMeta, mapped: list[str], conn: Conn) -> dict[str, str]:
        """Target table -> entity set, for the mapped lookups (metadata already read)."""
        out: dict[str, str] = {}
        for name in mapped:
            a = meta.attribute(name.split(":", 1)[0])
            for t in a.targets if a is not None and a.is_lookup else []:
                if t.lower() in out:
                    continue
                try:
                    tm = await self._entity(t, conn)
                except Exception:  # noqa: BLE001 - the review shows the table name instead
                    tm = None
                if tm is not None:
                    out[t.lower()] = tm.entity_set_name
        return out

    def _current_reader(
        self,
        d: DataverseDestination,
        dr: DestinationReport,
        conn: Conn,
        wm: Any,
        *,
        progress: bool = True,
    ) -> CurrentValues:
        """Reads the current values (and versions, for the change check) of the records a
        destination's chunks change."""
        meta = self.metadata.get_entity(d.entity) if self.metadata is not None else None
        if meta is None and conn.cache is not None:
            meta = conn.cache.provider().get_entity(d.entity)
        assert meta is not None
        attrs = []
        for target in wm.spec.columns.values():
            a = meta.attribute(target.split(":", 1)[0])
            if a is not None and a.is_valid_for_read and a.attribute_type != "PartyList":
                attrs.append(a)
        if d.action in ("update", "upsert") or d.options.ignore_unchanged:
            attrs += [a for k in STATE_ATTRS if (a := meta.attribute(k)) is not None]
        match = wm.spec.match
        client = conn.client

        async def fetch(entity_set: str, xml: str) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            async for page in client.fetchxml(entity_set, xml):
                out.extend(page)
            return out

        nid = self._node_id(f"dest[{dr.index}]")

        def report(done: int, total: int) -> None:
            self._progress(nid, done, total, phase="compare", force=done >= total)

        concurrency = conn.profile.pacing.max_parallel if conn.profile.pacing else None
        return CurrentValues(
            meta,
            attrs,
            fetch,
            key_attrs=list(match.alternate_key or []) if not match.fields else [],
            concurrency=min(READ_CONCURRENCY, concurrency or READ_CONCURRENCY),
            on_progress=report if progress else None,
            versions=True,
        )

    def _changes_done(
        self, d: Any, dr: DestinationReport, changes: ChangeFile, errors_mode: str
    ) -> None:
        """Write a destination's change files and keep a copy in the run folder. In a
        local-only run its invalid rows count as failed rows (as in a real run) unless
        `errors: ignore`."""
        assert self.report is not None
        n, bad = changes.close()
        dr.change_file, dr.change_rows = str(changes.changes.path), n
        dr.change_keys = list(changes.keys)
        dr.change_context = [h for h, _ in changes.context]
        if isinstance(changes, DataverseChanges) and changes.compare is not None:
            dr.changed_rows, dr.unchanged_rows = changes.changed_rows, changes.unchanged_rows
        self.report.change_files.append(dr.change_file)
        what = {"dry": ", proposed", "sent": ", sent"}.get(self.changes_kind or "", "")
        self.log(f"{dr.label}: change file {dr.change_file} ({n} rows{what})")
        self._keep_copy(changes.changes.path)
        if bad:
            dr.rejected_file, dr.rejected_rows = str(changes.rejected.path), bad
            self.report.change_files.append(dr.rejected_file)
            self.log(f"{dr.label}: rejected rows {dr.rejected_file} ({bad} rows)")
            self._keep_copy(changes.rejected.path)
        if self.changes_kind != "local":
            return
        if dr.invalid:
            dr.failed = dr.invalid
            if errors_mode == "ignore":
                dr.warnings.append(f"{dr.invalid} invalid rows ignored (errors: ignore)")
            else:
                self._failed_rows += dr.invalid
                dr.status = "completed_with_errors"

    def _keep_copy(self, path: Path) -> None:
        """A copy of a change file in the run folder; later runs overwrite the one in
        `changes_folder`, not this one."""
        try:
            folder = self.run_dir / CHANGES_DIR
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, folder / path.name)
        except OSError as e:
            self.log(f"warning: could not keep a copy of {path} in the run folder: {e}")

    async def _dv_outputs(
        self,
        d: DataverseDestination,
        dr: DestinationReport,
        conn: Conn,
        plans: list[dict[str, Any]],
        input_cols: list[str],
        results: dict[int, RunResult] | None,
        changes: DataverseChanges | None = None,
        reader: CurrentValues | None = None,
    ) -> dict[str, int]:
        """Per-row outcomes, chunk by chunk, into `<name>`, `<name>_errors` and the errors
        file (and the change file); returns how many rows ended in each
        result. `results` None: a dry run."""
        dry = results is None
        tallies: dict[str, int] = {}
        out = self._outputs_begin(d, input_cols)
        err_started = False
        took = 0.0
        if not dry:
            reader = None
        for n, ch in enumerate(plans):
            data = load_plan_data(conn.store, ch["plan_id"])
            rows: list[dict[str, Any]] = data["rows"]
            outcome: list[tuple[str, Any, Any, Any, Any]] = [
                ("filtered", None, None, None, None) for _ in rows
            ]
            for raw in data["invalid"]:
                outcome[raw["row"] - 1] = ("invalid", None, None, raw["code"], raw["message"])
            for raw in data["skipped"]:
                if raw["code"] == "UNCHANGED":
                    outcome[raw["row"] - 1] = ("unchanged", raw.get("record_id"), 0, None, None)
                elif raw["code"] in GUARD_CODES:
                    outcome[raw["row"] - 1] = (
                        HELD,
                        raw.get("record_id"),
                        None,
                        raw["code"],
                        raw["message"],
                    )
                else:
                    outcome[raw["row"] - 1] = ("skipped", None, None, raw["code"], raw["message"])
            for rec in data["records"]:
                op, rid = rec["op"], rec.get("record_id")
                is_new = 1 if op == "create" else 0 if op == "update" else None
                res_name = f"would_{op}" if dry else "not_sent"
                outcome[rec["row"] - 1] = (res_name, rid, is_new, None, None)
            res = results.get(n) if results else None
            if res is not None:
                for op in conn.store.write_ops(res.run_id):
                    k = op["row_index"] - 1
                    r = op["result"]
                    code, msg = (None, None)
                    if r in ("failed", CHANGED):
                        code, msg = _split_code(op["message"])
                        code = code or (f"HTTP{op['http_status']}" if op["http_status"] else None)
                    outcome[k] = (
                        r,
                        op["record_id"],
                        {"created": 1, "updated": 0}.get(r),
                        code,
                        msg,
                    )
                for row in held_rows(data):
                    if outcome[row - 1][0] == "skipped":
                        outcome[row - 1] = (HELD, *outcome[row - 1][1:])
            if dry:
                for k, (r, rid, _, code, msg) in enumerate(outcome):
                    if r in PLACEHOLDER_OPS and rid is None:
                        self._placeholders += 1
                        dr.placeholders_made += 1
                        outcome[k] = (r, placeholder(self._placeholders), 1, code, msg)
            current = None
            cached = self._guard_current.pop((dr.index, n), None)
            if reader is not None and cached is not None:
                current = cached
                dr.compared = True
            elif reader is not None:
                t0 = time.monotonic()
                try:
                    current = await reader.read(data["records"])
                    dr.compared = True
                except CompareError as e:
                    reader = None
                    dr.compared = False
                    msg = (
                        f"could not read the current values ({e}); the review shows new values only"
                    )
                    dr.warnings.append(msg)
                    self.log(f"warning: {dr.label}: {msg}")
                took += time.monotonic() - t0
            if changes is not None:
                changes.add(
                    rows,
                    outcome,
                    [*data["records"], *(data.get("held") or [])],
                    current,
                    guards=guard_notes(data),
                    stored=stored_values(data),
                )
            if dry:
                self._review_chunk(dr.index, n, ch, conn, data, current)
            del current
            if not dry:
                outcome = [("failed", *o[1:]) if o[0] == "invalid" else o for o in outcome]
            for o in outcome:
                tallies[o[0]] = tallies.get(o[0], 0) + 1
            self._outputs_add(out, rows, outcome)
            if not dry and d.errors.file and any(o[0] == "failed" for o in outcome):
                self._errors_file(d, input_cols, rows, outcome, append=err_started)
                err_started = True
            del data, rows, outcome
        self._outputs_end(out)
        if dr.compared and reader is not None:
            dr.compare_seconds = round(took, 3)
        if dr.compared and reader is not None and reader.requests:
            self.log(
                f"{dr.label}: compared with the current records in {took:.1f}s "
                f"({reader.requests} read request{'s' * (reader.requests != 1)})"
            )
        return tallies

    def _outputs(
        self,
        d: AnyDestination,
        cols: list[str],
        rows: list[dict[str, Any]],
        outcome: list[tuple[str, Any, Any, Any, Any]],
    ) -> None:
        """Materialise `<name>` (and `<name>_errors`) for later steps."""
        if not d.name:
            return
        if not isinstance(d, DataverseDestination):
            self._table(d.name, cols, rows)
            return
        out = self._outputs_begin(d, cols)
        self._outputs_add(out, rows, outcome)
        self._outputs_end(out)

    def _outputs_begin(self, d: DataverseDestination, cols: list[str]) -> dict[str, Any] | None:
        """Create a Dataverse destination's `<name>` and `<name>_errors` tables (empty)."""
        if not d.name:
            return None
        rid_col, new_col = (d.output.record_id, d.output.is_new) if d.output else DEFAULT_OUTPUT
        extras = [rid_col, new_col, *RESULT_COLUMNS]
        low = {e.lower() for e in extras}
        base = [c for c in cols if c.lower() not in low]
        ecols = [c for c in cols if c not in ERROR_COLUMNS] + list(ERROR_COLUMNS)
        out = {
            "name": d.name,
            "cols": cols,
            "base": base,
            "rid": rid_col,
            "new": new_col,
            "all": base + extras,
            "ecols": ecols,
        }
        self._create(d.name, out["all"])
        self._create(d.name + "_errors", ecols)
        return out

    def _outputs_add(
        self,
        out: dict[str, Any] | None,
        rows: list[dict[str, Any]],
        outcome: list[tuple[str, Any, Any, Any, Any]],
    ) -> None:
        if out is None:
            return
        out_rows, err_rows = [], []
        cols = out["cols"]
        for r, (res, rid, is_new, code, msg) in zip(rows, outcome, strict=False):
            row = {c: r.get(c) for c in out["base"]}
            error = f"{code}: {msg}" if code and msg else msg
            row.update({out["rid"]: rid, out["new"]: is_new, "_result": res, "_error": error})
            out_rows.append(row)
            if res in ("failed", "invalid", "error"):
                err = {c: r.get(c) for c in cols if c not in ERROR_COLUMNS}
                err.update(dict(zip(ERROR_COLUMNS, (code, None, msg), strict=True)))
                err_rows.append(err)
        self._append(out["name"], out["all"], out_rows)
        self._append(out["name"] + "_errors", out["ecols"], err_rows)

    def _outputs_end(self, out: dict[str, Any] | None) -> None:
        assert self.db is not None
        self.db.commit()

    def _errors_file(
        self,
        d: DataverseDestination,
        cols: list[str],
        rows: list[dict[str, Any]],
        outcome: list[tuple[str, Any, Any, Any, Any]],
        append: bool = False,
    ) -> None:
        assert d.errors.file
        ecols = [*cols, *ERROR_COLUMNS]
        data = [
            [r.get(c) for c in cols] + [code, None, msg]
            for r, (res, _, _, code, msg) in zip(rows, outcome, strict=False)
            if res == "failed"
        ]
        write_csv(
            self.path(d.errors.file),
            ecols,
            data,
            mode="append" if append else "overwrite",
            header=True,
            delimiter=",",
            encoding="utf-8",
        )

    async def _verify(
        self,
        d: DataverseDestination,
        dr: DestinationReport,
        conn: Conn,
        plans: list[dict[str, Any]],
        results: dict[int, RunResult],
    ) -> None:
        """Read back what was written: every written id exists (deleted ones don't), and a
        sample of records holds the values sent."""
        v = d.verify
        assert v is not None
        meta = await self._entity(d.entity, conn)
        if meta is None:
            return
        es = meta.entity_set_name
        present_ids: list[str] = []
        gone_ids: list[str] = []
        sample: list[tuple[str, dict[str, Any]]] = []
        found = missing = still_there = 0
        diffs: list[dict[str, Any]] = []
        for n in sorted(results):
            res = results[n]
            data = load_plan_data(conn.store, plans[n]["plan_id"])
            bodies = {r["row"]: r.get("body") or {} for r in data["records"]}
            for op in conn.store.write_ops(res.run_id):
                rid = op["record_id"]
                if not rid or op["result"] not in WRITTEN_RESULTS:
                    continue
                if op["result"] == "deleted":
                    gone_ids.append(rid)
                elif op["result"] in ("created", "updated", "upserted"):
                    present_ids.append(rid)
                    if len(sample) < v.sample:
                        sample.append((rid, bodies.get(op["row_index"], {})))
            if v.count:
                got = await _count_ids(conn.client, meta, present_ids)
                found += got
                missing += len(set(present_ids)) - got
                still_there += await _count_ids(conn.client, meta, gone_ids)
            present_ids, gone_ids = [], []
        for rid, body in sample:
            attrs = [k for k in body if "@" not in k and not k.startswith("_")]
            if not attrs:
                continue
            try:
                got_rec = await conn.client.get(f"{es}({rid})", {"$select": ",".join(attrs)})
            except DataverseError as e:
                diffs.append({"id": rid, "attribute": "*", "written": "", "read": e.message[:200]})
                continue
            for a in attrs:
                if not _same_value(body[a], got_rec.get(a)) and len(diffs) < SHOW_INVALID:
                    diffs.append(
                        {"id": rid, "attribute": a, "written": body[a], "read": got_rec.get(a)}
                    )
        dr.verify = {
            "present": found,
            "missing": missing,
            "deleted_still_there": still_there,
            "sampled": len(sample),
            "differences": diffs,
        }
        problems = []
        if missing:
            problems.append(f"{missing} written records not found")
        if still_there:
            problems.append(f"{still_there} deleted records still there")
        if diffs:
            problems.append(f"{len(diffs)} differences in {len(sample)} sampled records")
        self._ev(
            "check_failed" if problems else "check_passed",
            f"dest:{d.name or dr.index}",
            message="verify: " + ("; ".join(problems) or "ok"),
            data=dr.verify,
        )
        if not problems:
            self.log(f"{dr.label}: verified ({found} records found, {len(sample)} sampled)")
            return
        msg = "verify: " + "; ".join(problems)
        if v.severity == "warn":
            dr.warnings.append(msg)
            self.log(f"warning: {dr.label}: {msg}")
        else:
            self._fail(dr, msg, stop=False)

    def _file_destination(
        self, d: FileDestination, dr: DestinationReport, table: str, cols: list[str]
    ) -> None:
        """Rows go from the job table to the file in batches (see `files.write_*_batches`
        for each format's memory bound)."""
        try:
            total = self._count_where(table, d.when)
        except sqlite3.Error as e:
            self._fail(dr, f"when: {e}", stop=True)
            return
        dr.rows_selected = total
        header, sources = self._header(d, dr, cols)
        staged = needs_staging(d)
        target: Any = target_label(d, self.path) if staged else self.path(d.path)
        verb = "append" if d.mode == "append" else "write"
        dr.action = verb
        guards = self._row_guards.get(dr.index)
        held = guards.held if guards is not None else 0
        dr.counts = {verb: total - held} if total - held else {}

        nid = self._node_id(f"dest[{dr.index}]")
        phase = "plan" if self.plan_only(d) else "write"

        def batches() -> Iterator[list[tuple[Any, ...]]]:
            done = 0
            for rows in self._guarded_tuples(guards, header, self._rows_of(table, d.when, sources)):
                yield rows
                done += len(rows)
                self._progress(nid, done, total - held, phase=phase)

        if self.plan_only(d):
            dr.status = "planned"
            preview = self.run_dir / "files" / member_name(d)
            # In a flow dry run a later task may read the copy: with no rows it is the empty
            # file a real run would leave.
            empty = (
                not total - held
                and self.opts.dry_run_inputs is not None
                and d.dry_run_copy
                and d.mode != "append"
                and not d.skip_if_empty
            )
            if total - held or empty:
                self._write_file(d, preview, header, batches, mode="overwrite")
            if total - held:
                dr.warnings.append(f"preview of the rows: {preview}")
                dr.output_file, dr.output_preview = str(preview), True
            self._dry_run_copy(d, dr, preview if total - held or empty else None)
            self.log(f"{dr.label}: would {verb} {total - held} rows to {target}")
        elif not total - held and (d.skip_if_empty or d.mode == "append"):
            dr.status = "ok"
        else:
            kept = self._revert_file_before(d, dr)
            try:
                with file_target(
                    d, self.path, self.base_dir, self.storage, append=d.mode == "append"
                ) as local:
                    dr.warnings += self._write_file(d, local, header, batches, mode=d.mode)
            except (FileError, StorageError) as e:
                self._revert_file_after(dr, kept, ok=False)
                self._copy_output(d, table)
                self._fail(dr, str(e), stop=True)
            self._revert_file_after(dr, kept, ok=True)
            dr.written = total - held
            dr.status = "ok"
            if not staged:
                dr.output_file = str(target)
            self.log(f"{dr.label}: {verb} {total - held} rows to {target}")
        self._copy_output(d, table)

    def _dry_run_copy(
        self, d: FileDestination, dr: DestinationReport, preview: Path | None
    ) -> None:
        """`dry_run_copy`: the preview also goes next to the real file as '<name> (dry run)'; with
        no rows a stale copy from an earlier dry run is removed."""
        from d365tool.connectors.storage import is_remote

        if not d.dry_run_copy or self.local_only:
            return
        if d.connection or is_remote(d.path) or d.compression or d.path.endswith((".zip", ".gz")):
            dr.warnings.append("dry_run_copy: only for local, uncompressed files; no copy made")
            return
        real = self.path(d.path)
        copy = real.with_name(f"{real.stem} (dry run){real.suffix}")
        if preview is None:
            if copy.exists():
                copy.unlink()
            return
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(preview, copy)
        dr.dry_run_copy, dr.real_path = str(copy), str(real)
        dr.warnings.append(f"dry-run copy: {copy}")
        if d.mode == "append" and self.opts.dry_run_inputs is not None:
            dr.warnings.append(
                "dry-run copy: holds only the rows this dry run would append, so later tasks "
                "of the flow dry run read the real file"
            )
        self.log(f"{dr.label}: dry-run copy written to {copy}")

    def _write_file(
        self,
        d: FileDestination,
        path: Path,
        header: list[str],
        batches: Callable[[], Iterator[list[tuple[Any, ...]]]],
        mode: str,
    ) -> list[str]:
        if isinstance(d, XmlDestination):
            from d365tool.connectors.xmlfile import write_xml_batches

            return write_xml_batches(
                path,
                header,
                batches(),
                root=d.root,
                record=d.record,
                attributes=d.attributes,
                encoding=d.encoding,
            )
        if d.type == "xlsx":
            return write_xlsx_batches(path, d.sheet, header, batches(), mode=mode, header=d.header)
        if d.type == "parquet":
            from d365tool.connectors.parquet import ParquetError, write_parquet_batches

            try:
                return write_parquet_batches(path, header, batches, mode=mode)
            except ParquetError as e:
                raise FileError(str(e)) from None
        return write_csv_batches(
            path,
            header,
            batches(),
            mode=mode,
            header=d.header,
            delimiter=d.delimiter,
            encoding=d.encoding,
            quoting=d.quoting,
        )

    def _count_where(self, table: str, when: str | None) -> int:
        assert self.db is not None
        where = f" WHERE ({when})" if when else ""
        return int(
            self.db.execute(f"SELECT count(*) FROM {q(table)}{where}", self.vars).fetchone()[0]
        )

    def _rows_of(
        self, table: str, when: str | None, cols: list[str], size: int | None = None
    ) -> Iterator[list[tuple[Any, ...]]]:
        """Batches of value tuples (`cols`, in rowid order) read with a cursor."""
        assert self.db is not None
        where = f" WHERE ({when})" if when else ""
        sel = ", ".join(q(c) for c in cols) or "NULL"
        cur = self.db.execute(f"SELECT {sel} FROM {q(table)}{where} ORDER BY rowid", self.vars)
        size = max(1, size or self.opts.chunk_rows)
        while True:
            got = cur.fetchmany(size)
            if not got:
                return
            yield got if cols else [() for _ in got]

    def _header(
        self, d: Any, dr: DestinationReport, names: list[str]
    ) -> tuple[list[str], list[str]]:
        """(output names, source columns) per the destination's `columns`."""
        if not d.columns:
            return list(names), list(names)
        low = {c.lower(): c for c in names}
        missing = [s for s in d.columns.values() if s.lower() not in low]
        if missing:
            self._fail(dr, f"column(s) not in '{d.from_}': {', '.join(missing)}", stop=True)
        return list(d.columns), [low[s.lower()] for s in d.columns.values()]

    def _copy_output(self, d: Any, table: str) -> None:
        """`<name>`: the destination's input rows (after `when`), copied inside SQLite."""
        if not d.name:
            return
        assert self.db is not None
        where = f" WHERE ({d.when})" if d.when else ""
        tmp = f"{d.name}__copy"
        self.db.execute(f"DROP TABLE IF EXISTS {q(tmp)}")
        self.db.execute(
            f"CREATE TABLE {q(tmp)} AS SELECT * FROM {q(table)}{where} ORDER BY rowid", self.vars
        )
        self.db.execute(f"DROP TABLE IF EXISTS {q(d.name)}")
        self.db.execute(f"ALTER TABLE {q(tmp)} RENAME TO {q(d.name)}")
        self.db.commit()

    async def _http_destination(
        self, d: HttpDestination, dr: DestinationReport, table: str
    ) -> None:
        """Rows are read and sent a chunk at a time (a whole number of requests per chunk),
        with their outcomes appended to `<name>` as they come back."""
        try:
            total = self._count_where(table, d.when)
        except sqlite3.Error as e:
            self._fail(dr, f"when: {e}", stop=True)
            return
        dr.rows_selected = total
        names = self._columns(table)
        header, sources = self._header(d, dr, names)
        pos = {c: i for i, c in enumerate(names)}
        idx = [pos[s] for s in sources]
        out_cols = [c for c in names if c not in HTTP_OUTPUT_COLUMNS] + list(HTTP_OUTPUT_COLUMNS)
        if d.name:
            self._create(d.name, out_cols)
        per = max(1, d.batch_size)
        size = per * max(1, self.opts.chunk_rows // per)
        requests = total if per == 1 else -(-total // per)

        def outputs(
            rows: list[tuple[Any, ...]],
            results: list[tuple[str, int | None, str | None]],
            replies: list[str | None] | None = None,
        ) -> None:
            if not d.name:
                return
            replies = replies or [None] * len(rows)
            self._append(
                d.name,
                out_cols,
                [
                    {
                        **dict(zip(names, r, strict=True)),
                        "_result": res,
                        "_status": st,
                        "_error": err,
                        "_response": reply,
                    }
                    for r, (res, st, err), reply in zip(rows, results, replies, strict=True)
                ],
            )

        def objs(rows: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
            return [dict(zip(header, (r[i] for i in idx), strict=True)) for r in rows]

        def full(rows: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
            return [dict(zip(names, r, strict=True)) for r in rows]

        missing = [c for c in url_columns(d.url) if c not in names]
        if missing:
            self._fail(dr, f"url: no column {', '.join(missing)} in '{d.from_}'", stop=True)
            return

        nid = self._node_id(f"dest[{dr.index}]")
        if self.plan_only(d):
            dr.status = "planned"
            dr.counts = {"send": total} if total else {}
            first = True
            for rows in self._rows_of(table, d.when, names, size):
                if first and rows:
                    fname = safe_name(dr.label, strict=True, max_len=60)
                    preview = self.run_dir / "files" / f"{fname}.json"
                    preview.parent.mkdir(parents=True, exist_ok=True)
                    sample = [b for _, b in httpconn.payloads(d, objs(rows))[:SHOW_SAMPLES]]
                    preview.write_text(json.dumps(sample, indent=2, default=str), encoding="utf-8")
                    dr.warnings.append(f"preview of the first requests: {preview}")
                first = False
                outputs(rows, [("would_send", None, None)] * len(rows))
            self._commit()
            self.log(f"{dr.label}: would send {total} rows in {requests} requests")
            return
        target = d
        if d.url.startswith(httpconn.ENV_VAR_PREFIX):
            name = d.url[len(httpconn.ENV_VAR_PREFIX) :].strip()
            try:
                resolved = await self._environment_variable(name)
            except DataverseError as e:
                self._fail(dr, f"{d.url}: {e}", stop=True)
                return
            if not resolved:
                self._fail(dr, f"{d.url}: the environment variable has no value", stop=True)
                return
            target = d.model_copy(update={"url": resolved})
        sent = failed = made = done = 0
        first_error: str | None = None
        stop = False
        for rows in self._rows_of(table, d.when, names, size):
            if stop:
                outputs(rows, [("not_sent", None, None)] * len(rows))
                continue
            if done:
                await self.gate(f"{nid}/rows:{done}")
            res = await httpconn.send_http(
                target, objs(rows), tokens=self.http_tokens, url_rows=full(rows)
            )
            if target is not d:
                httpconn.redact_url(res.rows, target.url, d.url)
            sent += res.sent
            failed += res.failed
            made += res.requests
            done += len(rows)
            outputs(rows, res.rows, res.responses or None)
            self._commit()
            if res.failed and first_error is None:
                first_error = next(e for r, _, e in res.rows if r == "failed")
            if res.failed and d.errors == "fail":
                stop = True
            self._progress(nid, done, total, phase="write", failed=failed)
        self._commit()
        dr.counts = {"send": sent} if sent else {}
        dr.written = sent
        dr.failed = failed
        self.log(f"{dr.label}: sent {sent} rows in {made} requests, failed {failed}")
        if failed and d.errors == "fail":
            self._fail(dr, f"request failed: {first_error}", stop=True)
        if failed:
            dr.warnings.append(f"{failed} rows failed (errors: ignore)")
        dr.status = "ok"

    async def _environment_variable(self, schema_name: str) -> str | None:
        """An environment variable's current value (else its default) in the job's
        environment; read when it is used and kept in memory only."""
        safe = schema_name.replace("'", "''")
        doc = await self.client.get(
            "environmentvariabledefinitions",
            params={
                "$select": "schemaname,defaultvalue",
                "$filter": f"schemaname eq '{safe}'",
                "$expand": "environmentvariabledefinition_environmentvariablevalue($select=value)",
            },
        )
        rows = doc.get("value") or []
        if not rows:
            raise DataverseError(f"no environment variable named {schema_name!r}")
        values = rows[0].get("environmentvariabledefinition_environmentvariablevalue") or []
        current = next((v.get("value") for v in values if v.get("value")), None)
        return current or rows[0].get("defaultvalue")

    def _commit(self) -> None:
        assert self.db is not None
        self.db.commit()

    async def _rows_destination(
        self,
        d: SqlServerDestination | DbDestination,
        dr: DestinationReport,
        table: str,
        open_writer: Callable[[list[str]], tuple[Any, Any]],
        error: type[Exception],
    ) -> None:
        """Insert / upsert into a database table in one transaction, fed a batch at a time
        from the job table: memory holds one chunk; a failure or a stop rolls it all back."""
        try:
            total = self._count_where(table, d.when)
        except sqlite3.Error as e:
            self._fail(dr, f"when: {e}", stop=True)
            return
        dr.rows_selected = total
        header, sources = self._header(d, dr, self._columns(table))
        verb = "upsert" if d.mode == "upsert" else "insert"
        if d.mode == "upsert":
            low = {h.lower() for h in header}
            missing = [k for k in d.keys if k.lower() not in low]
            if missing:
                self._fail(dr, f"key column(s) not written: {', '.join(missing)}", stop=True)
        guards = self._row_guards.get(dr.index)
        held = guards.held if guards is not None else 0
        dr.counts = {verb: total - held} if total - held else {}
        if self.plan_only(d):
            dr.status = "planned"
            if d.mode == "truncate_insert":
                dr.warnings.append(f"a real run empties {d.table} first")
            self.log(f"{dr.label}: would {verb} {total - held} rows into {d.table}")
            self._copy_output(d, table)
            return
        nid = self._node_id(f"dest[{dr.index}]")
        if total or d.mode == "truncate_insert":
            conn = writer = None
            try:
                conn, writer = await asyncio.to_thread(open_writer, header)
                done = 0
                for rows in self._guarded_tuples(
                    guards, header, self._rows_of(table, d.when, sources)
                ):
                    if done:
                        await self.gate(f"{nid}/rows:{done}")
                    await asyncio.to_thread(writer.write, rows)
                    done += len(rows)
                    self._progress(nid, done, total - held, phase="write")
                dr.written = await asyncio.to_thread(writer.commit)
            except error as e:
                self._copy_output(d, table)
                self._fail(dr, str(e), stop=True)
            except BaseException:
                if writer is not None:
                    await asyncio.to_thread(writer.rollback)
                raise
            finally:
                if writer is not None:
                    writer.close()
                if conn is not None:
                    conn.close()
        dr.status = "ok"
        self.log(f"{dr.label}: {verb} {dr.written} rows into {d.table}")
        self._copy_output(d, table)

    async def _sqlserver_destination(
        self, d: SqlServerDestination, dr: DestinationReport, table: str
    ) -> None:
        token = None if self.plan_only(d) else await self._sql_token(d)

        def open_writer(header: list[str]) -> tuple[Any, Any]:
            conn = sqlserver.connect(d, token)
            try:
                return conn, sqlserver.RowWriter(
                    conn,
                    table=d.table,
                    columns=header,
                    mode=d.mode,
                    keys=d.keys,
                    batch_size=paced_batch_size(d, connection_pacing(d.connection)),
                )
            except BaseException:
                conn.close()
                raise

        await self._rows_destination(d, dr, table, open_writer, sqlserver.SqlServerError)

    async def _db_destination(self, d: DbDestination, dr: DestinationReport, table: str) -> None:
        def open_writer(header: list[str]) -> tuple[Any, Any]:
            conn = sqldb.connect(d)
            try:
                return conn, sqldb.RowWriter(
                    conn,
                    d.type,
                    table=d.table,
                    columns=header,
                    mode=d.mode,
                    keys=d.keys,
                    batch_size=paced_batch_size(d, connection_pacing(d.connection)),
                )
            except BaseException:
                conn.close()
                raise

        await self._rows_destination(d, dr, table, open_writer, sqldb.DbError)

    async def _email_destination(
        self, d: EmailDestination, dr: DestinationReport, table: str
    ) -> None:
        from d365tool.connectors import email as mail

        try:
            total = self._count_where(table, d.when)
        except sqlite3.Error as e:
            self._fail(dr, f"when: {e}", stop=True)
            return
        dr.rows_selected = total
        names = self._columns(table)
        header, sources = self._header(d, dr, names)
        try:
            messages = self._email_messages(d, table, total, names, header, sources)
        except mail.EmailError as e:
            self._fail(dr, str(e), stop=True)
            return
        dr.counts = {"email": len(messages)} if messages else {}
        if self.plan_only(d):
            dr.status = "planned"
            for m in messages[:SHOW_SAMPLES]:
                dr.samples.append({"to": ", ".join(m.recipients()), "subject": m.subject})
            if messages:
                fname = safe_name(dr.label, strict=True, max_len=60)
                preview = self.run_dir / "files" / f"{fname}.emails.json"
                preview.parent.mkdir(parents=True, exist_ok=True)
                listing = [
                    {
                        "to": m.to,
                        "cc": m.cc,
                        "bcc": m.bcc,
                        "subject": m.subject,
                        "attachments": [a[0] for a in m.attachments],
                    }
                    for m in messages
                ]
                preview.write_text(json.dumps(listing, indent=2), encoding="utf-8")
                dr.warnings.append(f"messages it would send: {preview}")
            self.log(f"{dr.label}: would send {len(messages)} emails")
            self._copy_output(d, table)
            return
        if messages:
            try:
                settings = mail.smtp_settings(d.connection)
                sender = d.sender or settings.sender
                if not sender:
                    raise mail.EmailError(
                        "no sender: set `sender` or the connection's from_address"
                    )
                results = await asyncio.to_thread(
                    mail.send, settings, sender, messages, stop_on_error=d.errors == "fail"
                )
            except (mail.EmailError, ConfigError) as e:
                self._copy_output(d, table)
                self._fail(dr, str(e), stop=True)
                return
            sent = sum(1 for r in results if r is None)
            dr.written = sent
            dr.failed = len(results) - sent
            dr.counts = {"email": sent} if sent else {}
            first = next((r for r in results if r is not None), None)
            self.log(f"{dr.label}: sent {sent} emails, failed {dr.failed}")
            if first and d.errors == "fail":
                self._copy_output(d, table)
                self._fail(dr, f"email failed: {first}", stop=True)
            elif first:
                dr.warnings.append(f"{dr.failed} emails failed (errors: ignore): {first}")
        dr.status = "ok"
        self._copy_output(d, table)

    def _email_messages(
        self,
        d: EmailDestination,
        table: str,
        total: int,
        names: list[str],
        header: list[str],
        sources: list[str],
    ) -> list[Any]:
        """Per-row messages (at most `max_messages`, checked before any is built) or one
        summary message whose attachment is written from the rows in batches."""
        from d365tool.connectors import email as mail

        def addrs(values: list[str], ctx: dict[str, Any]) -> list[str]:
            out: list[str] = []
            for v in values:
                text = mail.render(v, ctx)
                out += [a.strip() for a in text.replace(";", ",").split(",") if a.strip()]
            return out

        if d.mode == "per_row":
            if total > d.max_messages:
                raise mail.EmailError(
                    f"{total} rows would send {total} messages, more than "
                    f"max_messages ({d.max_messages})"
                )
            out = []
            today = date.today().isoformat()
            for rows in self._rows_of(table, d.when, names):
                for values in rows:
                    ctx = {
                        "job": self.job.job,
                        "date": today,
                        **dict(zip(names, values, strict=True)),
                    }
                    to = addrs(d.to, ctx)
                    if not to:
                        continue
                    out.append(
                        mail.Message(
                            to=to,
                            cc=addrs(d.cc, ctx),
                            bcc=addrs(d.bcc, ctx),
                            subject=mail.render(d.subject, ctx),
                            body=mail.render(d.body, ctx),
                            html=d.html,
                        )
                    )
            return out
        if not total and d.skip_if_empty:
            return []
        ctx = {"job": self.job.job, "date": date.today().isoformat(), "rows": total}
        msg = mail.Message(
            to=addrs(d.to, ctx),
            cc=addrs(d.cc, ctx),
            bcc=addrs(d.bcc, ctx),
            subject=mail.render(d.subject, ctx),
            body=mail.render(d.body, ctx),
            html=d.html,
        )
        if d.attach != "none":
            msg.attachments.append(
                self._attachment(d, header, lambda: self._rows_of(table, d.when, sources))
            )
        return [msg]

    def _attachment(
        self,
        d: EmailDestination,
        header: list[str],
        batches: Callable[[], Iterator[list[tuple[Any, ...]]]],
    ) -> tuple[str, bytes, str]:
        """The rows as a CSV / Excel attachment, written to a temporary file batch by
        batch (the finished file is read into the message)."""
        import tempfile

        ext = d.attach
        name = d.attachment_name or f"{d.from_}.{ext}"
        with tempfile.TemporaryDirectory(prefix="d365-mail-", ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / f"attachment.{ext}"
            if ext == "xlsx":
                write_xlsx_batches(path, None, header, batches(), mode="overwrite", header=True)
                mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            else:
                write_csv_batches(
                    path,
                    header,
                    batches(),
                    mode="overwrite",
                    header=True,
                    delimiter=",",
                    encoding="utf-8",
                )
                mime = "text/csv"
            return name, path.read_bytes(), mime

    def _odata_outputs(
        self,
        d: ODataDestination,
        cols: list[str],
        rows: list[dict[str, Any]],
        results: list[odatawrite.RowResult],
        *,
        create: bool = True,
    ) -> None:
        """`<name>` (input columns plus _result, _status, _key, _error) and `<name>_errors`;
        `create=False` appends to the tables made by an earlier call."""
        if not d.name:
            return
        base = [c for c in cols if c not in ODATA_OUTPUT_COLUMNS]
        out, errs = [], []
        for r, res in zip(rows, results, strict=True):
            out.append(
                {
                    **{c: r.get(c) for c in base},
                    "_result": res.result,
                    "_status": res.status,
                    "_key": res.key,
                    "_error": res.error,
                }
            )
            if res.result in ("failed", "invalid"):
                err = {c: r.get(c) for c in cols if c not in ERROR_COLUMNS}
                err.update(
                    dict(zip(ERROR_COLUMNS, (_odata_code(res), None, res.error), strict=True))
                )
                errs.append(err)
        ecols = [c for c in cols if c not in ERROR_COLUMNS] + list(ERROR_COLUMNS)
        if create:
            self._create(d.name, base + list(ODATA_OUTPUT_COLUMNS))
            self._create(d.name + ERRORS_SUFFIX, ecols)
        self._append(d.name, base + list(ODATA_OUTPUT_COLUMNS), out)
        self._append(d.name + ERRORS_SUFFIX, ecols, errs)
        self._commit()

    async def _odata_destination(
        self, i: int, d: ODataDestination, dr: DestinationReport, table: str, cols: list[str]
    ) -> None:
        """Write a chunk of rows at a time. When `errors: fail` or `max_errors` apply, every
        chunk is validated first (no requests), so invalid rows anywhere still stop the
        destination before anything is sent and `max_errors` counts them up front."""
        from d365tool.write.logs import RunLogs

        dry = self.plan_only(d)
        oc = self.odata_conn(d.profile, d.type, dr.label)
        client = oc.client
        try:
            client, entity = await bcwrite.target(oc.client, oc.cache, d)
        except UnknownEntityError as e:
            self._odata_outputs(d, cols, [], [])
            self._fail(dr, str(e.args[0]) if e.args else f"no entity '{d.entity}'", stop=True)
            return
        self._guard(client)
        changes: ODataChanges | None = None
        if self.changes_kind:
            path, rejected = self._change_paths(dr)
            changes = ODataChanges(
                path,
                rejected,
                table=entity.name,
                keys=list(d.keys or entity.keys),
                columns=list(d.columns),
                input_columns=self._columns(table),
                sent=self.changes_kind == "sent",
                action=d.action,
                context=self._review_columns(d, dr, self._columns(table)),
                guarded=bool(d.guards),
            )
        dr.target = entity.name
        try:
            total = self._count_where(table, d.when)
        except sqlite3.Error as e:
            self._odata_outputs(d, cols, [], [])
            self._fail(dr, f"when: {e}", stop=True)
            return
        names = self._columns(table)
        dr.rows_selected = total
        low = {c.lower(): c for c in names}
        if d.columns:
            missing = [c for c in d.columns.values() if c.lower() not in low]
            if missing:
                self._fail(dr, f"column(s) not in '{d.from_}': {', '.join(missing)}", stop=True)
            mapping = {f: low[c.lower()] for f, c in d.columns.items()}
        else:
            mapping = {
                p.name: low[p.name.lower()] for p in entity.properties if p.name.lower() in low
            }
            if not mapping:
                self._copy_odata_input(d, table, names)
                self._fail(
                    dr,
                    f"no column of '{d.from_}' is named like a field of "
                    f"{entity.name}; map them with `columns`",
                    stop=True,
                )
        etag_col = None
        if d.etag_column:
            etag_col = low.get(d.etag_column.lower())
            if etag_col is None:
                self._fail(dr, f"etag_column '{d.etag_column}' not in '{d.from_}'", stop=True)
        keyset = {k.lower() for k in (d.keys or entity.keys)} if d.action == "delete" else None
        company = oc.profile.company if oc.profile.kind == ProfileKind.FO else None
        guards: RowGuards | None = None
        if d.guards:
            guard_error = self._guard_config(d, dr, names)
            if guard_error is None:
                read_was = None
                if d.action in ("update", "upsert"):
                    read_was = self._odata_was(client, entity, d, mapping, company)
                guards, guard_error = await self._guard_rows(d, dr, table, mapping, read_was)
            if guard_error and dry:
                self._fail(dr, guard_error, stop=False)
            elif guard_error:
                if changes is not None:
                    changes.discard()
                self._copy_odata_input(d, table, names)
                self._fail(dr, guard_error, stop=True)
        selected: dict[str, tuple[list[str], list[dict[str, Any]]]] = {}

        def select_once(t: str) -> tuple[list[str], list[dict[str, Any]]]:
            # Tables a bc writer reads (document lines) are read once per destination.
            if t.lower() not in selected:
                selected[t.lower()] = self._select(t, None)
            return selected[t.lower()]

        def chunks() -> Iterator[tuple[int, list[dict[str, Any]]]]:
            # (index of the chunk's first row, rows), clamped values set.
            base = 0
            for got in self._rows_of(table, d.when, names):
                rows = [dict(zip(names, r, strict=True)) for r in got]
                if guards is not None:
                    for k, r in enumerate(rows):
                        guards.clamp(base + k, r)
                yield base, rows
                base += len(rows)

        def unheld(base: int, rows: list[dict[str, Any]]) -> list[int]:
            if guards is None:
                return list(range(len(rows)))
            return [k for k in range(len(rows)) if not guards.hold(base + k)]

        def with_held(
            base: int, rows: list[dict[str, Any]], keep: list[int], got: list[Any]
        ) -> list[Any]:
            """Results for every row: the sent rows' and the held rows'."""
            if guards is None or len(keep) == len(rows):
                return got
            out: list[Any] = [None] * len(rows)
            for j, k in enumerate(keep):
                out[k] = got[j]
            for k in range(len(rows)):
                if out[k] is None:
                    review = guards.hold(base + k) == "review"
                    values = {f: rows[k].get(c) for f, c in mapping.items()} if review else None
                    out[k] = held_result(guards, base + k, values)
            return out

        async def write_chunk(
            rows: list[dict[str, Any]], *, dry_run: bool, max_errors: int | None, on_result: Any
        ) -> odatawrite.WriteOutcome:
            data = [{f: r.get(c) for f, c in mapping.items()} for r in rows]
            if keyset is not None:
                data = [{f: v for f, v in x.items() if f.lower() in keyset} for x in data]
            etags = [r.get(etag_col) for r in rows] if etag_col else None
            write = odatawrite.write_rows
            if bcwrite.uses_bc_features(d):
                write = bcwrite.writer_for(d, rows, oc.cache, select_once)
            return await write(
                client,
                entity,
                data,
                action=d.action,
                keys=d.keys,
                batch_size=paced_batch_size(d, oc.profile.pacing, client.max_batch),
                errors=d.errors.mode,
                max_errors=max_errors,
                company=company,
                etags=etags,
                dry_run=dry_run,
                on_result=on_result,
            )

        max_errors = d.errors.max_errors
        invalid_by_chunk: list[int] = []
        first_bad: odatawrite.RowResult | None = None
        if not dry and (d.errors.mode == "fail" or max_errors is not None):
            try:
                for base, rows in chunks():
                    send = [rows[k] for k in unheld(base, rows)]
                    got = await write_chunk(send, dry_run=True, max_errors=None, on_result=None)
                    bad = [r for r in got.rows if r.result == "invalid"]
                    invalid_by_chunk.append(len(bad))
                    first_bad = first_bad or (bad[0] if bad else None)
            except odatawrite.ODataWriteError as e:
                self._copy_odata_input(d, table, names)
                self._fail(dr, str(e), stop=True)
                return
        refuse = not dry and d.errors.mode == "fail" and sum(invalid_by_chunk) > 0
        logs = None
        if not dry:
            folder = self.run_dir / f"{i + 1:02d}-{safe_name(dr.label, strict=True, max_len=60)}"
            logs = RunLogs(
                folder, self.report.run_id if self.report else 0, oc.name, entity.name, names
            )
            dr.log_dir = str(folder)
        current: list[dict[str, Any]] = []

        def logged(op: Any, res: odatawrite.RowResult) -> None:
            if logs is None:
                return
            logs.op(
                op.action,
                odatawrite.key_text(op.keys) if op.keys else "",
                res.key,
                res.result,
                res.status,
                res.retries,
                res.duration_ms,
                res.error or "",
            )
            if res.result == "failed":
                logs.rejected(current[op.row], _odata_code(res) or "", res.error or "")

        counts: dict[str, int] = {}
        requests = 0
        stopped = False
        failed_sent = 0
        err_started = False
        nid = self._node_id(f"dest[{i}]")
        done = 0
        created = False
        first_failed: odatawrite.RowResult | None = None
        revertible = not bcwrite.uses_bc_features(d)
        rd = None if dry else self._revert_odata_target(d, dr, oc, entity, supported=revertible)
        try:
            for n, (base, rows) in enumerate(chunks()):
                keep = unheld(base, rows)
                send = [rows[k] for k in keep]
                current = send
                before: list[dict[str, Any] | None] | None = None
                sent_now = False
                if done and not dry:
                    await self.gate(f"{nid}/rows:{done}")
                over = (
                    not dry
                    and max_errors is not None
                    and failed_sent + sum(invalid_by_chunk) > max_errors
                )
                if refuse or stopped or over:
                    # Nothing more is sent: invalid rows say so, the rest are not sent.
                    got = await write_chunk(send, dry_run=True, max_errors=None, on_result=None)
                    results = [
                        r
                        if r.result == "invalid"
                        else odatawrite.RowResult("not_sent", values=r.values)
                        for r in got.rows
                    ]
                    stopped = True
                else:
                    budget = None
                    if max_errors is not None:
                        others = sum(invalid_by_chunk) - invalid_by_chunk[n]
                        budget = max_errors - failed_sent - others
                    sent_now = True
                    if rd is not None and revertible and d.action != "create":
                        try:
                            before = await self._revert_odata_before(
                                client,
                                entity,
                                d,
                                [{f: r.get(c) for f, c in mapping.items()} for r in send],
                                company,
                            )
                        except Exception as e:  # noqa: BLE001 - the run goes on; noted
                            rd.mark_incomplete(
                                dr.index, f"the values before writing couldn't be read ({e})"
                            )
                            self._revert_warn(
                                dr,
                                f"could not read the records' values before writing ({e}); "
                                "this destination can't be reverted",
                            )
                            rd = None
                    outcome = await write_chunk(
                        send, dry_run=dry, max_errors=budget, on_result=logged
                    )
                    results = outcome.rows
                    requests += outcome.requests
                    stopped = outcome.stopped
                    failed_sent += sum(1 for r in results if r.result == "failed")
                results = with_held(base, rows, keep, results)
                if rd is not None and revertible and sent_now:
                    try:
                        self._revert_odata_after(rd, dr, entity, n, base, before, results, keep)
                    except Exception as e:  # noqa: BLE001 - capturing never stops a run
                        self._revert_warn(dr, f"could not keep revert data ({e})")
                if logs is not None:
                    for k, res in enumerate(results):
                        if res.result == "invalid":
                            logs.op(d.action, "", None, "invalid", None, 0, 0, res.error or "")
                            logs.rejected(rows[k], "INVALID", res.error or "")
                for r in results:
                    counts[r.result] = counts.get(r.result, 0) + 1
                first_bad = first_bad or next((r for r in results if r.result == "invalid"), None)
                first_failed = first_failed or next(
                    (r for r in results if r.result == "failed"), None
                )
                if changes is not None:
                    notes = (
                        [guards.note(base + k) for k in range(len(rows))]
                        if guards is not None
                        else None
                    )
                    changes.add(rows, results, notes)
                self._odata_outputs(d, names, rows, results, create=not created)
                created = True
                if not dry and d.errors.file:
                    bad_rows = [
                        [r.get(c) for c in names] + [_odata_code(res), None, res.error]
                        for r, res in zip(rows, results, strict=True)
                        if res.result in ("failed", "invalid")
                    ]
                    if bad_rows:
                        write_csv(
                            self.path(d.errors.file),
                            [*names, *ERROR_COLUMNS],
                            bad_rows,
                            mode="append" if err_started else "overwrite",
                            header=True,
                            delimiter=",",
                            encoding="utf-8",
                        )
                        err_started = True
                done += len(rows)
                if not dry:
                    bad = counts.get("failed", 0) + counts.get("invalid", 0)
                    self._progress(nid, done, total, phase="write", failed=bad)
        except odatawrite.ODataWriteError as e:
            if changes is not None:
                changes.discard()
            if not created:
                self._copy_odata_input(d, table, names)
            self._fail(dr, str(e), stop=True)
            return
        except BaseException:
            if changes is not None:
                changes.discard()
            raise
        finally:
            if logs is not None:
                logs.close()
        if not created:
            self._odata_outputs(d, names, [], [])
        if changes is not None and not dry:
            self._changes_done(d, dr, changes, d.errors.mode)
        dr.invalid = counts.get("invalid", 0)
        if dry:
            dr.status = "planned"
            dr.counts = {
                k.removeprefix("would_"): v for k, v in counts.items() if k.startswith("would_")
            }
            if changes is not None:
                self._changes_done(d, dr, changes, d.errors.mode)
            elif dr.invalid and d.errors.mode == "fail":
                dr.warnings.append(
                    f"{dr.invalid} invalid rows and errors mode is 'fail': a real run stops here"
                )
            self.log(
                f"{dr.label}: would {d.action} {sum(dr.counts.values())} rows, invalid {dr.invalid}"
            )
            return
        dr.counts = {
            op: counts[res]
            for res, op in (
                ("created", "create"),
                ("updated", "update"),
                ("deleted", "delete"),
                ("invoked", "invoke"),
            )
            if counts.get(res)
        }
        dr.written = sum(dr.counts.values())
        dr.failed = counts.get("failed", 0) + dr.invalid
        dr.status = "ok"
        self.log(f"{dr.label}: written {dr.written}, failed {dr.failed}, {requests} requests")
        if d.errors.mode == "ignore":
            if dr.failed:
                dr.warnings.append(f"{dr.failed} failed rows ignored (errors: ignore)")
            return
        self._failed_rows += dr.failed
        if dr.failed:
            dr.status = "completed_with_errors"
        if stopped:
            if d.errors.mode == "fail" and first_bad and not dr.written:
                why = (
                    f"{dr.invalid} invalid rows; nothing written here (errors: fail). First: "
                    f"{first_bad.error}"
                )
            elif d.errors.mode == "fail":
                first = first_failed
                why = "stopped on the first failed record (errors: fail)" + (
                    f": {first.error}" if first else ""
                )
            else:
                why = f"stopped: {dr.failed} failed rows exceeds max_errors={d.errors.max_errors}"
            self._fail(dr, why, stop=True)

    def _copy_odata_input(self, d: ODataDestination, table: str, names: list[str]) -> None:
        """`<name>` / `<name>_errors` when the destination fails before any row is sent."""
        if not d.name:
            return
        self._odata_outputs(d, names, [], [])
        base = [c for c in names if c not in ODATA_OUTPUT_COLUMNS]
        for rows in self._rows_of(table, d.when, names):
            self._append(d.name, base, [dict(zip(names, r, strict=True)) for r in rows])
        self._commit()

    async def _post(self) -> None:
        """Run the job's file actions (or, in a dry run, list what they would do)."""
        from d365tool.connectors.storage.transfer import TransferError, run_action

        rep = self.report
        assert rep is not None
        if self._post_done_before():
            return
        for i, a in enumerate(self.job.post):
            node = f"post:{i}"
            done = self._cp(node)
            if done and done.get("done"):
                rep.post += done.get("lines", [])
                rep.skipped_nodes.append(node)
                self._ev("node_skipped", node, message="done in an earlier attempt")
                continue
            await self.gate(node)
            self._ev("node_started", node)
            try:
                lines = await asyncio.to_thread(
                    run_action, a, self.storage, self.path, dry_run=self.opts.dry_run
                )
            except (TransferError, StorageError, FileError, OSError) as e:
                raise FileError(f"post {a.action}: {e}") from None
            for line in lines:
                rep.post.append(line)
                self.log(f"post: {line}")
                if not self.opts.dry_run:
                    self._revert_sent(None, "file action", str(a.action), line)
            self._checkpoint(node, {"done": True, "lines": lines})
            self._ev("node_finished", node)


class _Sink:
    """The run's `trace.Sink`: forwards to its journal while it is open."""

    def __init__(self, runner: JobRunner):
        self.runner = runner

    def record(self, kind: str, **fields: Any) -> None:
        j = self.runner.journal
        if j is not None:
            j.record(kind, **fields)

    def wait_begin(self, what: str) -> int:
        j = self.runner.journal
        return j.wait_begin(what) if j is not None else 0

    def wait_end(self, token: int) -> None:
        j = self.runner.journal
        if j is not None:
            j.wait_end(token)


# Exceptions that point at a defect rather than at bad input or an unavailable service.
_UNEXPECTED = (
    KeyError,
    TypeError,
    AttributeError,
    AssertionError,
    IndexError,
    NameError,
    ZeroDivisionError,
    NotImplementedError,
    RecursionError,
)


def _error_line(where: str, e: BaseException) -> str:
    """The report's one-line message for an exception that ended the run."""
    if isinstance(e, _UNEXPECTED):
        return f"{where}: unexpected {type(e).__name__}: {e} (traceback in run.log)"
    return f"{where}: {e}" if str(e) else f"{where}: {type(e).__name__}"


def _error_data(e: BaseException) -> dict[str, Any]:
    f = exception_fields(e)
    return {k: f[k] for k in ("error", "status", "code", "request_id") if k in f}


class _Relist(Exception):
    """A resumed file source no longer lists the same files."""


_END = object()


async def _in_thread(gen: Iterator[Any]) -> AsyncIterator[Any]:
    """A blocking generator stepped in a worker thread (so the event loop stays free).

    When the consumer is cancelled while a step is running in its thread, the generator is
    closed (its files closed, its temporary copies removed) once that step has finished:
    closing a generator that is still executing would fail."""
    busy = threading.Lock()

    def step() -> Any:
        with busy:
            return next(gen, _END)

    def close() -> None:
        with busy:
            closer = getattr(gen, "close", None)
            if closer is not None:
                closer()

    try:
        while True:
            item = await asyncio.to_thread(step)
            if item is _END:
                return
            yield item
    finally:
        await finish(asyncio.to_thread(close))


def _items_hash(items: list[str]) -> str:
    return hashlib.sha256("\n".join(items).encode()).hexdigest()[:16]


def _write_result(store: Store, write_run_id: int) -> RunResult | None:
    wr = store.get_write_run(write_run_id)
    if wr is None or not wr["summary_json"]:
        return None
    return RunResult.model_validate_json(wr["summary_json"])


async def _count_ids(client: DataverseClient, meta: EntityMeta, ids: list[str]) -> int:
    """How many of these record ids exist, by FetchXML aggregate counts."""
    want = sorted({i.lower() for i in ids})
    n = 0
    for start in range(0, len(want), 200):
        values = "".join(f"<value>{i}</value>" for i in want[start : start + 200])
        fx = (
            f'<fetch aggregate="true"><entity name="{meta.logical_name}">'
            f'<attribute name="{meta.primary_id_attribute}" aggregate="count" alias="n"/>'
            f'<filter><condition attribute="{meta.primary_id_attribute}" operator="in">'
            f"{values}</condition></filter></entity></fetch>"
        )
        data = await client.get(meta.entity_set_name, {"fetchXml": fx})
        n += int((data.get("value") or [{}])[0].get("n") or 0)
    return n


def _same_value(sent: Any, read: Any) -> bool:
    if is_empty(sent) or is_empty(read):
        return is_empty(sent) and is_empty(read)
    if isinstance(sent, bool) or isinstance(read, bool):
        return bool(sent) == bool(read)
    try:
        return abs(float(sent) - float(read)) < 1e-6
    except (TypeError, ValueError):
        pass
    a, b = str(sent).strip(), str(read).strip()
    if a.lower() == b.lower():
        return True
    try:
        da = datetime.fromisoformat(a.replace("Z", "+00:00"))
        db = datetime.fromisoformat(b.replace("Z", "+00:00"))
    except ValueError:
        return False
    if (da.tzinfo is None) != (db.tzinfo is None):
        da, db = da.replace(tzinfo=None), db.replace(tzinfo=None)
    return da == db or da.date() == db.date() and (da.time() == dtime() or db.time() == dtime())


def _page_params(tree: ET.Element, page: int, cookie: str | None) -> dict[str, Any]:
    root = ET.fromstring(ET.tostring(tree, encoding="unicode"))
    if "top" not in root.attrib:
        root.set("page", str(page))
        if cookie:
            root.set("paging-cookie", cookie)
        elif "paging-cookie" in root.attrib:
            del root.attrib["paging-cookie"]
    return {"fetchXml": ET.tostring(root, encoding="unicode")}


class _RowGuess:
    """Rows of a text file source estimated from its size and the bytes per row seen so
    far (a sample of each batch); progress events mark such totals as estimates."""

    SAMPLE = 200

    def __init__(self, size: int):
        self.size = size
        self.rows = 0
        self.bytes = 0

    def seen(self, rows: list[dict[str, Any]]) -> None:
        for r in rows[: self.SAMPLE]:
            self.bytes += len(r) + sum(
                len(str(v)) for k, v in r.items() if v is not None and k != FILE_COLUMN
            )
        self.rows += min(len(rows), self.SAMPLE)

    def __call__(self, staged: int) -> int | None:
        if not self.rows or not self.bytes:
            return None
        return max(staged, round(self.size * self.rows / self.bytes))


def _file_rows_hint(
    src: Any, resolve: Callable[[str], Path], base: Path
) -> tuple[int | None, _RowGuess | None]:
    """(exact rows, estimator) of a local file source for progress totals: Parquet files
    say how many rows they hold; CSV and JSON Lines are estimated from their size."""
    from d365tool.jobs.files import expand_files
    from d365tool.jobs.models import CsvSource, JsonSource, ParquetSource

    if needs_staging(src):
        return None, None
    try:
        paths = [resolve(src.path)] if src.path else expand_files(src.files or "", base)
        if isinstance(src, ParquetSource):
            import pyarrow.parquet as pq

            return sum(pq.read_metadata(p).num_rows for p in paths), None
        where = str(src.path or src.files or "").lower()
        lines = getattr(src, "lines", None)
        jsonl = lines is True or (lines is None and where.endswith((".jsonl", ".ndjson")))
        if isinstance(src, CsvSource) or (isinstance(src, JsonSource) and jsonl):
            size = sum(p.stat().st_size for p in paths)
            return None, _RowGuess(size) if size else None
    except Exception:  # noqa: BLE001 - only a progress hint
        return None, None
    return None, None


def _annotated_count(data: dict[str, Any], limit: int | None) -> int | None:
    """The total a Dataverse page states (`returntotalrecordcount`), when it is exact."""
    n = data.get("@Microsoft.Dynamics.CRM.totalrecordcount")
    if not isinstance(n, int) or n < 0:
        return None
    if data.get("@Microsoft.Dynamics.CRM.totalrecordcountlimitexceeded"):
        return None
    return min(n, limit) if limit is not None else n


async def _count_rows(client: DataverseClient, meta: EntityMeta, root: ET.Element) -> int | None:
    """Rows a FetchXML query returns, by an aggregate count; None when the service can't
    say (more than its aggregate limit, or an unsupported query)."""
    tree = ET.fromstring(ET.tostring(root, encoding="unicode"))
    entity = tree.find("entity")
    if entity is None:
        return None
    for node in [entity, *entity.iter("link-entity")]:
        for tag in ("attribute", "all-attributes", "order"):
            for el in node.findall(tag):
                node.remove(el)
    for a in ("page", "paging-cookie", "count", "top"):
        tree.attrib.pop(a, None)
    tree.set("aggregate", "true")
    ET.SubElement(
        entity,
        "attribute",
        {"name": meta.primary_id_attribute, "aggregate": "count", "alias": "n"},
    )
    try:
        data = await client.get(
            meta.entity_set_name, {"fetchXml": ET.tostring(tree, encoding="unicode")}
        )
        return int((data.get("value") or [{}])[0].get("n"))
    except (DataverseError, TypeError, ValueError):
        return None


def _reconciled_line(rep: JobReport) -> str:
    flag = rep.reconciled
    if flag is None:
        return ""
    return "; reconciled" if flag else "; NOT reconciled"


def _tune(db: sqlite3.Connection) -> None:
    """Staging database settings for bulk loads (it can be rebuilt, so durability of the
    last transaction on power loss matters less than speed)."""
    for pragma in (
        "journal_mode=WAL",
        "synchronous=NORMAL",
        "cache_size=-65536",
        "temp_store=FILE",
        "automatic_index=ON",
    ):
        db.execute(f"PRAGMA {pragma}")


def _odata_code(res: odatawrite.RowResult) -> str | None:
    if res.result == "invalid":
        return "INVALID"
    if res.error and ":" in res.error:
        head = res.error.split(":", 1)[0].strip()
        if head and " " not in head and len(head) <= 40:
            return head
    return f"HTTP{res.status}" if res.status else None


def _write_destinations_csv(path: Path, rep: JobReport) -> None:
    cols = [
        "index",
        "destination",
        "type",
        "target",
        "action",
        "status",
        "rows_selected",
        "create",
        "update",
        "upsert",
        "delete",
        "append",
        "write",
        "send",
        "insert",
        "invalid",
        "skipped",
        "unchanged",
        "failed",
        "written",
        "null_keys",
        "placeholders_made",
        "placeholder_rows",
        "errors",
    ]
    with atomic_output(path) as tmp, tmp.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for d in rep.destinations:
            w.writerow(
                {
                    "index": d.index,
                    "destination": d.label,
                    "type": d.type,
                    "target": d.target,
                    "action": d.action or "",
                    "status": d.status,
                    "rows_selected": d.rows_selected,
                    **{k: d.counts.get(k, 0) for k in ("create", "update", "upsert", "delete")},
                    **{k: d.counts.get(k, 0) for k in ("append", "write", "send", "insert")},
                    "invalid": d.invalid,
                    "skipped": d.skipped,
                    "unchanged": d.unchanged,
                    "failed": d.failed,
                    "written": d.written,
                    "null_keys": d.null_keys,
                    "placeholders_made": d.placeholders_made,
                    "placeholder_rows": d.placeholder_rows,
                    "errors": "; ".join(d.errors),
                }
            )


async def run_job(
    job: Job,
    *,
    profile_name: str,
    profile: Profile,
    store: Store,
    client: DataverseClient,
    options: RunOptions | None = None,
    metadata: MetadataProvider | None = None,
    on_event: Callable[[str], None] | None = None,
    connect: ConnectFn | None = None,
    odata_connect: ODataConnectFn | None = None,
    control: RunControl | None = None,
    resume_from: int | None = None,
    on_runner: Callable[[JobRunner], None] | None = None,
) -> JobReport:
    """Run (or dry-run) a job. Raises JobRefused before starting when it must not run.

    `connect` opens other profiles named by `profile:` overrides (default: the configured
    profiles). `on_event` gets each log line.

    `control` (see `jobs.execution`) is gated before every unit of work and receives the
    run's events and checkpoints. Default: a `StoreRunControl` in `store` for a real run
    (so `d365 runs pause|stop ID` and the UI can drive it and read `run_events`), and an
    in-memory `LocalRunControl` for a dry run. A control passed in whose `run_id` is a job
    run in `store` (e.g. `StoreRunControl.start(store, "job", job.job)`) makes that the
    run's id; the report's `run_id` is the id used. The runner records the final state on
    a `StoreRunControl` it owns (`finish`), and leaves it INTERRUPTED if cancelled.

    `resume_from`: continue that stopped, failed or interrupted run of this job: same run
    id, run folder and staging database (`<log_dir>/job.sqlite`); done nodes are skipped
    (`node_skipped`), a partly read Dataverse source continues from its paging cookie,
    committed write batches aren't sent again. Refused (JobRefused) when the job changed in
    work already done, unless `options.force`.

    The returned report's `status` is ok, completed_with_errors, failed, planned (dry run)
    or stopped (resumable).

    `on_runner` gets the runner before it starts (e.g. to `request_stop` it on SIGTERM)."""
    runner = JobRunner(
        job,
        profile_name=profile_name,
        profile=profile,
        store=store,
        client=client,
        options=options,
        metadata=metadata,
        on_event=on_event,
        connect=connect,
        odata_connect=odata_connect,
        control=control,
        resume_from=resume_from,
    )
    if on_runner is not None:
        on_runner(runner)
    return await runner.run()
