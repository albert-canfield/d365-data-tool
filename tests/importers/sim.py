"""Run a job's SQL in SQLite with stand-in sources and destinations (no Dataverse)."""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any

from d365tool.jobs import DataverseDestination, Job
from d365tool.jobs.models import ERROR_COLUMNS
from d365tool.jobs.sqlfuncs import register
from d365tool.jobs.steps import execute_step


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def simulate(
    job: Job, data: dict[str, list[dict[str, Any]]] | None = None
) -> tuple[sqlite3.Connection, list[tuple[int, list[dict[str, Any]]]]]:
    """Execute in `execution_order()`; destinations record the rows they would write."""
    data = data or {}
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    register(con)
    written: list[tuple[int, list[dict[str, Any]]]] = []
    params = dict(job.vars)
    for node in job.execution_order():
        if node in job.sources:
            src = job.sources[node]
            rows = data.get(node, [])
            cols = list(src.columns) or (list(rows[0]) if rows else ["_"])
            con.execute(f"CREATE TABLE {node} ({', '.join(q(c) for c in cols)})")
            for r in rows:
                con.execute(
                    f"INSERT INTO {node} VALUES ({', '.join('?' for _ in cols)})",
                    [r.get(c) for c in cols],
                )
        elif node.startswith("dest["):
            i = int(node[5:-1])
            d = job.destinations[i]
            where = f" WHERE {d.when}" if d.when else ""
            rows = [dict(r) for r in con.execute(f"SELECT * FROM {q(d.from_)}{where}", params)]
            out = []
            for r in rows:
                item = {}
                for target, src in d.columns.items():
                    assert isinstance(src, str), "simulator handles plain mappings only"
                    item[target] = r[src]
                out.append(item)
            written.append((i, out))
            if d.name:
                extra: list[str] = []
                if isinstance(d, DataverseDestination) and d.output:
                    extra = [d.output.record_id, d.output.is_new]
                base = (
                    list(rows[0])
                    if rows
                    else [c[1] for c in con.execute(f"PRAGMA table_info({d.from_})")]
                )
                cols = base + extra
                con.execute(f"CREATE TABLE {d.name} ({', '.join(q(c) for c in cols)})")
                for r in rows:
                    vals = list(r.values()) + ([str(uuid.uuid4()), 1] if extra else [])
                    con.execute(
                        f"INSERT INTO {d.name} VALUES ({', '.join('?' for _ in cols)})", vals
                    )
                if isinstance(d, DataverseDestination) and d.errors.mode == "redirect":
                    ecols = base + list(ERROR_COLUMNS)
                    con.execute(f"CREATE TABLE {d.name}_errors ({', '.join(q(c) for c in ecols)})")
        else:
            step = next(s for s in job.steps if s.name.lower() == node)
            if step.sql is not None:
                con.execute(f"CREATE TABLE {q(step.name)} AS {step.sql}", params)
            elif step.script is not None and step.script.language != "python":
                # C# / VB.NET steps need .NET: the simulator only makes their (empty) tables.
                sc = step.script
                cols = list(sc.columns) or (
                    [c[1] for c in con.execute(f"PRAGMA table_info({q(sc.inputs[0])})")]
                    if sc.inputs
                    else ["_"]
                )
                con.execute(f"CREATE TABLE {q(step.name)} ({', '.join(q(c) for c in cols)})")
            else:
                execute_step(con, step, params, base_dir=Path.cwd())
    return con, written
