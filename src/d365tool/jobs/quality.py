"""What the runner does around the data-quality steps.

- `before_step`: a net_changes step gets its previous snapshot from the store, in the table
  `_d365snap_<step>` of the staging database;
- `after_step`: a profile step's profile goes into the run report (and, except in a dry
  run, its `file`); a copy is written to the run folder as `profile_<step>.json`;
- `save_snapshots`: when the run succeeds, each net_changes step's new snapshot
  (`<step>__snapshot`) replaces the stored one, so the next run compares with it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from d365tool.jobs.models import Job, Step
from d365tool.jobs.transforms import NetChanges, Profile

BATCH = 10_000


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def snapshot_scope(job: Job, step: Step) -> str:
    t = step.transform
    name = t.snapshot if isinstance(t, NetChanges) and t.snapshot else step.name
    return f"{job.job}:{name}"


def before_step(db: sqlite3.Connection, store: Any, job: Job, step: Step) -> int | None:
    """Load a net_changes step's previous snapshot; returns its rows (None: not that step)."""
    if not isinstance(step.transform, NetChanges):
        return None
    from d365tool.jobs.compile import compile_transform  # noqa: F401 - loads compile first
    from d365tool.jobs.compile_quality import snapshot_table

    table = _q(snapshot_table(step.name))
    db.execute(f"DROP TABLE IF EXISTS {table}")
    db.execute(f"CREATE TABLE {table} (_key TEXT PRIMARY KEY, _vals TEXT, _hash TEXT)")
    n = 0
    for rows in store.iter_snapshot(snapshot_scope(job, step), BATCH):
        db.executemany(f"INSERT OR REPLACE INTO {table} VALUES (?, ?, ?)", rows)
        n += len(rows)
    db.commit()
    return n


def after_step(
    db: sqlite3.Connection,
    step: Step,
    profiles: dict[str, Any],
    *,
    base_dir: Path,
    run_dir: Path | None,
    dry_run: bool,
    log: Callable[[str], None] | None = None,
) -> None:
    """Record a profile step's profile in `profiles` and write its files."""
    t = step.transform
    if not isinstance(t, Profile):
        return
    from d365tool.jobs.profiling import from_tables, summary_lines, write_profile
    from d365tool.jobs.transforms import table_ref

    profile = from_tables(db, step.name, table_ref(t.input))
    profiles[step.name] = profile
    if run_dir is not None and run_dir.is_dir():
        write_profile(profile, run_dir / f"profile_{step.name}.json")
    if t.file and not dry_run:
        from d365tool.oscompat import user_path

        path = user_path(t.file, base_dir)
        write_profile(profile, path)
        if log:
            log(f"step {step.name}: profile written to {path}")
    if log:
        for line in summary_lines(profile, 20):
            log(f"step {step.name}: {line}")


def _batches(db: sqlite3.Connection, table: str) -> Iterator[list[tuple[Any, ...]]]:
    cur = db.execute(f"SELECT _key, _vals, _hash FROM {_q(table)}")
    while True:
        rows = cur.fetchmany(BATCH)
        if not rows:
            return
        yield [tuple(r) for r in rows]


def save_snapshots(
    db: sqlite3.Connection,
    store: Any,
    job: Job,
    run_id: int | None,
    log: Callable[[str], None] | None = None,
) -> dict[str, int]:
    """Store the new snapshot of every net_changes step that ran; returns rows per step."""
    out: dict[str, int] = {}
    for step in job.steps:
        if not isinstance(step.transform, NetChanges):
            continue
        table = step.name + "__snapshot"
        found = db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND lower(name) = ?",
            (table.lower(),),
        ).fetchone()
        if found is None:
            continue
        try:
            n = store.save_snapshot(snapshot_scope(job, step), _batches(db, found[0]), run_id)
        except sqlite3.Error as e:
            # The stored snapshot stays as it was: the next run finds these changes again.
            if log:
                log(f"step {step.name}: snapshot not saved: {e}")
            continue
        out[step.name] = n
        if log:
            log(f"step {step.name}: snapshot saved ({n} rows)")
    return out
