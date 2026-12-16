"""SQLite store: metadata cache, run history, key-value state."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from d365tool.config import store_path

MIGRATIONS: list[str] = [
    """
    CREATE TABLE metadata_cache (
        logical_name TEXT PRIMARY KEY,
        entity_set_name TEXT NOT NULL,
        meta_json TEXT NOT NULL,
        fetched_at REAL NOT NULL
    );
    CREATE INDEX metadata_cache_set ON metadata_cache(entity_set_name);
    CREATE TABLE entity_list (
        logical_name TEXT PRIMARY KEY,
        entity_set_name TEXT NOT NULL,
        display_name TEXT,
        fetched_at REAL NOT NULL
    );
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        target TEXT,
        status TEXT NOT NULL DEFAULT 'running',
        started_at REAL NOT NULL,
        finished_at REAL,
        rows_read INTEGER NOT NULL DEFAULT 0,
        rows_written INTEGER NOT NULL DEFAULT 0,
        rows_failed INTEGER NOT NULL DEFAULT 0,
        detail TEXT
    );
    CREATE TABLE kv (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at REAL NOT NULL
    );
    """,
    """
    CREATE TABLE mcp_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        profile TEXT,
        tool TEXT NOT NULL,
        args_json TEXT NOT NULL,
        outcome TEXT NOT NULL,
        result_size INTEGER,
        duration_ms INTEGER,
        error TEXT
    );
    CREATE INDEX mcp_audit_ts ON mcp_audit(ts);
    """,
    """
    CREATE TABLE write_plans (
        id TEXT PRIMARY KEY,
        profile TEXT NOT NULL,
        entity TEXT NOT NULL,
        action TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        executed_run_id INTEGER,
        plan_json TEXT NOT NULL,
        records BLOB NOT NULL
    );
    CREATE INDEX write_plans_created ON write_plans(created_at);
    CREATE TABLE write_runs (
        run_id INTEGER PRIMARY KEY REFERENCES runs(id),
        plan_id TEXT NOT NULL,
        profile TEXT NOT NULL,
        entity TEXT NOT NULL,
        action TEXT NOT NULL,
        log_dir TEXT NOT NULL,
        total_batches INTEGER NOT NULL,
        summary_json TEXT
    );
    CREATE TABLE write_checkpoints (
        run_id INTEGER NOT NULL,
        batch_index INTEGER NOT NULL,
        completed_at REAL NOT NULL,
        succeeded INTEGER NOT NULL,
        failed INTEGER NOT NULL,
        PRIMARY KEY (run_id, batch_index)
    );
    CREATE TABLE write_ops (
        run_id INTEGER NOT NULL,
        row_index INTEGER NOT NULL,
        batch_index INTEGER,
        action TEXT NOT NULL,
        match_key TEXT,
        record_id TEXT,
        result TEXT NOT NULL,
        http_status INTEGER,
        message TEXT,
        PRIMARY KEY (run_id, row_index)
    );
    CREATE INDEX write_ops_result ON write_ops(run_id, result);
    """,
    """
    CREATE TABLE run_control (
        run_id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL DEFAULT 'job',
        state TEXT NOT NULL,
        step_once INTEGER NOT NULL DEFAULT 0,
        breakpoints TEXT NOT NULL DEFAULT '[]',
        pid INTEGER,
        host TEXT,
        heartbeat REAL,
        detail TEXT,
        updated_at REAL NOT NULL
    );
    CREATE INDEX run_control_state ON run_control(state);
    CREATE TABLE run_checkpoints (
        run_id INTEGER NOT NULL,
        key TEXT NOT NULL,
        data TEXT NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (run_id, key)
    );
    CREATE TABLE run_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER NOT NULL,
        ts REAL NOT NULL,
        kind TEXT NOT NULL,
        node TEXT,
        rows INTEGER,
        total INTEGER,
        message TEXT,
        data TEXT
    );
    CREATE INDEX run_events_run ON run_events(run_id, id);
    """,
    """
    ALTER TABLE mcp_audit ADD COLUMN client TEXT;
    ALTER TABLE mcp_audit ADD COLUMN rows_returned INTEGER;
    CREATE INDEX mcp_audit_tool ON mcp_audit(tool);
    CREATE TABLE mcp_plans (
        plan_id TEXT PRIMARY KEY,
        profile TEXT NOT NULL,
        entity TEXT NOT NULL,
        action TEXT NOT NULL,
        total INTEGER NOT NULL DEFAULT 0,
        summary_json TEXT NOT NULL,
        client TEXT,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        status TEXT NOT NULL,
        requested_at REAL,
        decided_at REAL,
        decided_by TEXT,
        run_id INTEGER,
        result_json TEXT,
        error TEXT
    );
    CREATE INDEX mcp_plans_status ON mcp_plans(status);
    """,
    # net_changes snapshots: per scope (job:step) the key, key values and hash of each row.
    """
    CREATE TABLE snapshots (
        scope TEXT PRIMARY KEY,
        saved_at REAL NOT NULL,
        rows INTEGER NOT NULL,
        run_id INTEGER
    );
    CREATE TABLE snapshot_rows (
        scope TEXT NOT NULL,
        key TEXT NOT NULL,
        vals TEXT,
        hash TEXT NOT NULL,
        PRIMARY KEY (scope, key)
    ) WITHOUT ROWID;
    """,
    # Plug-in steps, workflows and entity auditing a load switched off, so they are switched
    # back on even after a crash (`write.logic`). restored_at is set once it's back on.
    """
    CREATE TABLE logic_toggles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner TEXT NOT NULL,
        run_id INTEGER,
        kind TEXT NOT NULL,
        entity TEXT NOT NULL,
        object_id TEXT NOT NULL,
        name TEXT NOT NULL,
        host TEXT,
        pid INTEGER,
        disabled_at REAL NOT NULL,
        restored_at REAL,
        error TEXT
    );
    CREATE INDEX logic_toggles_open ON logic_toggles(restored_at);
    """,
]
SCHEMA_VERSION = len(MIGRATIONS)


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def _migrate(self) -> None:
        self.conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        for _ in range(2):
            current = self.schema_version()
            if current > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Store schema {current} is newer than this tool "
                    f"({SCHEMA_VERSION}); upgrade d365tool."
                )
            try:
                with self.tx() as c:
                    current = self.schema_version()
                    for i in range(current, SCHEMA_VERSION):
                        for stmt in _split(MIGRATIONS[i]):
                            c.execute(stmt)
                        c.execute("DELETE FROM schema_version")
                        c.execute("INSERT INTO schema_version(version) VALUES (?)", (i + 1,))
                return
            except sqlite3.OperationalError:
                # Another process migrated concurrently; re-check once.
                if self.schema_version() < SCHEMA_VERSION:
                    raise

    def schema_version(self) -> int:
        row = self.conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        return int(row[0] or 0)

    def integrity_check(self) -> str:
        return str(self.conn.execute("PRAGMA integrity_check").fetchone()[0])

    def journal_mode(self) -> str:
        return str(self.conn.execute("PRAGMA journal_mode").fetchone()[0])

    # metadata cache

    def get_meta_json(self, logical_name: str, ttl: float | None) -> str | None:
        row = self.conn.execute(
            "SELECT meta_json, fetched_at FROM metadata_cache WHERE logical_name=?",
            (logical_name.lower(),),
        ).fetchone()
        if row is None or (ttl is not None and time.time() - row["fetched_at"] > ttl):
            return None
        return row["meta_json"]

    def put_meta_json(self, logical_name: str, entity_set_name: str, meta_json: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO metadata_cache VALUES (?,?,?,?)",
                (logical_name.lower(), entity_set_name, meta_json, time.time()),
            )

    def find_meta_json_by_set(self, entity_set_name: str) -> str | None:
        row = self.conn.execute(
            "SELECT meta_json FROM metadata_cache WHERE lower(entity_set_name)=?",
            (entity_set_name.lower(),),
        ).fetchone()
        return row["meta_json"] if row else None

    def put_entity_list(self, rows: list[tuple[str, str, str | None]]) -> None:
        now = time.time()
        with self.tx() as c:
            c.execute("DELETE FROM entity_list")
            c.executemany(
                "INSERT INTO entity_list VALUES (?,?,?,?)", [(a, b, d, now) for a, b, d in rows]
            )

    def get_entity_list(self, ttl: float | None) -> list[tuple[str, str, str | None]] | None:
        row = self.conn.execute("SELECT MIN(fetched_at) FROM entity_list").fetchone()
        if row[0] is None or (ttl is not None and time.time() - row[0] > ttl):
            return None
        return [
            (r[0], r[1], r[2])
            for r in self.conn.execute(
                "SELECT logical_name, entity_set_name, display_name FROM entity_list ORDER BY 1"
            )
        ]

    def clear_caches(self) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM metadata_cache")
            c.execute("DELETE FROM entity_list")

    # run history

    def start_run(self, kind: str, target: str | None = None) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO runs(kind, target, started_at) VALUES (?,?,?)",
                (kind, target, time.time()),
            )
            return int(cur.lastrowid or 0)

    def finish_run(
        self,
        run_id: int,
        status: str,
        rows_read: int = 0,
        rows_written: int = 0,
        rows_failed: int = 0,
        detail: str | None = None,
    ) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE runs SET status=?, finished_at=?, rows_read=?, rows_written=?,"
                " rows_failed=?, detail=? WHERE id=?",
                (status, time.time(), rows_read, rows_written, rows_failed, detail, run_id),
            )

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self.conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
        ]

    # MCP audit

    def log_mcp_call(
        self,
        tool: str,
        args_json: str,
        outcome: str,
        *,
        profile: str | None = None,
        result_size: int | None = None,
        duration_ms: int | None = None,
        error: str | None = None,
        client: str | None = None,
        rows_returned: int | None = None,
    ) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO mcp_audit(ts, profile, tool, args_json, outcome, result_size,"
                " duration_ms, error, client, rows_returned) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    time.time(),
                    profile,
                    tool,
                    args_json,
                    outcome,
                    result_size,
                    duration_ms,
                    error,
                    client,
                    rows_returned,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_mcp_audit(self, limit: int = 50) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self.conn.execute("SELECT * FROM mcp_audit ORDER BY id DESC LIMIT ?", (limit,))
        ]

    def set_mcp_call_extra(
        self, call_id: int, *, client: str | None, rows_returned: int | None
    ) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE mcp_audit SET client=?, rows_returned=? WHERE id=?",
                (client, rows_returned, call_id),
            )

    @staticmethod
    def _audit_where(filters: dict[str, Any]) -> tuple[str, list[Any]]:
        conds: list[str] = []
        params: list[Any] = []
        for col in ("profile", "tool", "outcome", "client"):
            if filters.get(col):
                conds.append(f"{col}=?")
                params.append(filters[col])
        if filters.get("since") is not None:
            conds.append("ts>=?")
            params.append(filters["since"])
        if filters.get("until") is not None:
            conds.append("ts<?")
            params.append(filters["until"])
        if filters.get("after_id"):
            conds.append("id>?")
            params.append(filters["after_id"])
        if filters.get("text"):
            like = "%" + str(filters["text"]).lower() + "%"
            conds.append(
                "(lower(args_json) LIKE ? OR lower(coalesce(error, '')) LIKE ?"
                " OR lower(tool) LIKE ? OR lower(coalesce(client, '')) LIKE ?)"
            )
            params += [like] * 4
        return (" WHERE " + " AND ".join(conds)) if conds else "", params

    def query_mcp_audit(
        self, filters: dict[str, Any] | None = None, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Audit rows matching `filters` (profile, tool, outcome, client, since, until, text,
        after_id), newest first."""
        where, params = self._audit_where(filters or {})
        return [
            dict(r)
            for r in self.conn.execute(
                f"SELECT * FROM mcp_audit{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            )
        ]

    def count_mcp_audit(self, filters: dict[str, Any] | None = None) -> int:
        where, params = self._audit_where(filters or {})
        return int(
            self.conn.execute(f"SELECT COUNT(*) FROM mcp_audit{where}", params).fetchone()[0]
        )

    def get_mcp_call(self, call_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM mcp_audit WHERE id=?", (call_id,)).fetchone()
        return dict(row) if row else None

    def mcp_audit_values(self, column: str) -> list[str]:
        if column not in ("profile", "tool", "outcome", "client"):
            raise ValueError(column)
        return [
            r[0]
            for r in self.conn.execute(
                f"SELECT DISTINCT {column} FROM mcp_audit WHERE {column} IS NOT NULL ORDER BY 1"
            )
        ]

    def prune_mcp_audit(self, older_than: float) -> int:
        with self.tx() as c:
            return c.execute("DELETE FROM mcp_audit WHERE ts < ?", (older_than,)).rowcount

    # MCP write plans and approvals

    def put_mcp_plan(self, row: dict[str, Any]) -> None:
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        with self.tx() as c:
            c.execute(
                f"INSERT OR REPLACE INTO mcp_plans({cols}) VALUES ({marks})", tuple(row.values())
            )

    def get_mcp_plan(self, plan_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM mcp_plans WHERE plan_id=?", (plan_id,)).fetchone()
        return dict(row) if row else None

    def update_mcp_plan(self, plan_id: str, *, expect: tuple[str, ...] = (), **fields: Any) -> bool:
        """Update a plan row; with `expect`, only while its status is one of those."""
        sets = ", ".join(f"{k}=?" for k in fields)
        sql = f"UPDATE mcp_plans SET {sets} WHERE plan_id=?"
        params: list[Any] = [*fields.values(), plan_id]
        if expect:
            sql += f" AND status IN ({','.join('?' for _ in expect)})"
            params += list(expect)
        with self.tx() as c:
            return c.execute(sql, params).rowcount == 1

    def list_mcp_plans(
        self, statuses: tuple[str, ...] = (), limit: int = 50
    ) -> list[dict[str, Any]]:
        where, params = "", []
        if statuses:
            where = f" WHERE status IN ({','.join('?' for _ in statuses)})"
            params = list(statuses)
        return [
            dict(r)
            for r in self.conn.execute(
                f"SELECT * FROM mcp_plans{where} ORDER BY created_at DESC LIMIT ?",
                (*params, limit),
            )
        ]

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def reopen_run(self, run_id: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE runs SET status='running', finished_at=NULL WHERE id=?", (run_id,))

    # write plans, runs and checkpoints

    def put_plan(
        self,
        plan_id: str,
        profile: str,
        entity: str,
        action: str,
        created_at: float,
        expires_at: float,
        plan_json: str,
        records: bytes,
    ) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO write_plans(id, profile, entity, action, created_at, expires_at,"
                " plan_json, records) VALUES (?,?,?,?,?,?,?,?)",
                (plan_id, profile, entity, action, created_at, expires_at, plan_json, records),
            )

    def update_plan(self, plan_id: str, plan_json: str, records: bytes) -> None:
        """Replace an unexecuted plan's summary and records."""
        with self.tx() as c:
            c.execute(
                "UPDATE write_plans SET plan_json=?, records=? "
                "WHERE id=? AND executed_run_id IS NULL",
                (plan_json, records, plan_id),
            )

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM write_plans WHERE id=?", (plan_id,)).fetchone()
        return dict(row) if row else None

    def claim_plan(self, plan_id: str, run_id: int) -> bool:
        """Mark a plan executed; False if another run already claimed it."""
        with self.tx() as c:
            cur = c.execute(
                "UPDATE write_plans SET executed_run_id=? WHERE id=? AND executed_run_id IS NULL",
                (run_id, plan_id),
            )
            return cur.rowcount == 1

    def prune_plans(self, older_than: float) -> int:
        with self.tx() as c:
            cur = c.execute(
                "DELETE FROM write_plans WHERE expires_at < ? AND executed_run_id IS NULL",
                (older_than,),
            )
            return cur.rowcount

    def start_write_run(
        self,
        run_id: int,
        plan_id: str,
        profile: str,
        entity: str,
        action: str,
        log_dir: str,
        total_batches: int,
    ) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO write_runs(run_id, plan_id, profile, entity, action, log_dir,"
                " total_batches) VALUES (?,?,?,?,?,?,?)",
                (run_id, plan_id, profile, entity, action, log_dir, total_batches),
            )

    def get_write_run(self, run_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM write_runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def set_write_summary(self, run_id: int, summary_json: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE write_runs SET summary_json=? WHERE run_id=?", (summary_json, run_id))

    def commit_batch(
        self, run_id: int, batch_index: int | None, ops: list[tuple[Any, ...]]
    ) -> None:
        """Store per-record outcomes and the batch checkpoint in one transaction.

        Each op is (row_index, action, match_key, record_id, result, http_status, message).
        A None batch_index records pre-validation outcomes without a checkpoint.
        """
        succeeded = sum(1 for o in ops if o[4] not in ("failed",))
        with self.tx() as c:
            c.executemany(
                "INSERT OR REPLACE INTO write_ops(run_id, row_index, batch_index, action,"
                " match_key, record_id, result, http_status, message)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                [(run_id, o[0], batch_index, *o[1:]) for o in ops],
            )
            if batch_index is not None:
                c.execute(
                    "INSERT OR REPLACE INTO write_checkpoints VALUES (?,?,?,?,?)",
                    (run_id, batch_index, time.time(), succeeded, len(ops) - succeeded),
                )

    def completed_batches(self, run_id: int) -> set[int]:
        return {
            int(r[0])
            for r in self.conn.execute(
                "SELECT batch_index FROM write_checkpoints WHERE run_id=?", (run_id,)
            )
        }

    def write_result_counts(self, run_id: int) -> dict[str, int]:
        return {
            r[0]: int(r[1])
            for r in self.conn.execute(
                "SELECT result, COUNT(*) FROM write_ops WHERE run_id=? GROUP BY result",
                (run_id,),
            )
        }

    def write_ops(self, run_id: int) -> list[dict[str, Any]]:
        """Per-row outcomes of a load run, by input row (1-based)."""
        return [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM write_ops WHERE run_id=? ORDER BY row_index", (run_id,)
            )
        ]

    def list_runs_of_kind(self, kind: str, limit: int = 20) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM runs WHERE kind=? ORDER BY id DESC LIMIT ?", (kind, limit)
            )
        ]

    # run control (state, commands, heartbeat), checkpoints and events; see jobs.control

    def control_init(
        self,
        run_id: int,
        *,
        kind: str,
        state: str,
        pid: int | None,
        host: str | None,
        detail: str | None = None,
        breakpoints: str | None = None,
    ) -> None:
        now = time.time()
        with self.tx() as c:
            c.execute(
                "INSERT INTO run_control(run_id, kind, state, pid, host, heartbeat, detail,"
                " breakpoints, updated_at) VALUES (?,?,?,?,?,?,?,coalesce(?, '[]'),?)"
                " ON CONFLICT(run_id) DO UPDATE SET state=excluded.state, pid=excluded.pid,"
                " host=excluded.host, heartbeat=excluded.heartbeat, step_once=0,"
                " detail=coalesce(excluded.detail, run_control.detail),"
                " breakpoints=coalesce(?, run_control.breakpoints),"
                " updated_at=excluded.updated_at",
                (run_id, kind, state, pid, host, now, detail, breakpoints, now, breakpoints),
            )

    def control_get(self, run_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM run_control WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def control_update(self, run_id: int, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(
                f"UPDATE run_control SET {sets}, updated_at=? WHERE run_id=?",
                (*fields.values(), time.time(), run_id),
            )

    def put_checkpoint(self, run_id: int, key: str, data: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO run_checkpoints VALUES (?,?,?,?)",
                (run_id, key, data, time.time()),
            )

    def get_checkpoint(self, run_id: int, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT data FROM run_checkpoints WHERE run_id=? AND key=?", (run_id, key)
        ).fetchone()
        return row["data"] if row else None

    def checkpoints(self, run_id: int, prefix: str = "") -> dict[str, str]:
        return {
            r["key"]: r["data"]
            for r in self.conn.execute(
                "SELECT key, data FROM run_checkpoints WHERE run_id=? AND substr(key, 1, ?)=?"
                " ORDER BY key",
                (run_id, len(prefix), prefix),
            )
        }

    def delete_checkpoints(self, run_id: int, prefix: str) -> None:
        with self.tx() as c:
            c.execute(
                "DELETE FROM run_checkpoints WHERE run_id=? AND substr(key, 1, ?)=?",
                (run_id, len(prefix), prefix),
            )

    def add_events(self, rows: list[tuple[Any, ...]]) -> None:
        """Append events: (run_id, ts, kind, node, rows, total, message, data_json)."""
        if not rows:
            return
        with self.tx() as c:
            c.executemany(
                "INSERT INTO run_events(run_id, ts, kind, node, rows, total, message, data)"
                " VALUES (?,?,?,?,?,?,?,?)",
                rows,
            )

    def run_events(self, run_id: int, since: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        """Events of a run with id > `since`, oldest first (poll with the last id seen)."""
        return [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM run_events WHERE run_id=? AND id>? ORDER BY id LIMIT ?",
                (run_id, since, limit),
            )
        ]

    def active_controls(self) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM run_control WHERE state IN"
                " ('queued', 'running', 'pausing', 'paused', 'stopping')"
            )
        ]

    def set_run_detail(self, run_id: int, detail: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE runs SET detail=? WHERE id=?", (detail, run_id))

    def set_run_status(self, run_id: int, status: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE runs SET status=? WHERE id=?", (status, run_id))

    # key-value (delta tokens etc.)

    def kv_get(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def kv_set(self, key: str, value: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO kv VALUES (?,?,?)", (key, value, time.time()))

    def kv_delete(self, key: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM kv WHERE key=?", (key,))

    # net_changes snapshots

    def snapshot_info(self, scope: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM snapshots WHERE scope=?", (scope,)).fetchone()
        return dict(row) if row else None

    def iter_snapshot(
        self, scope: str, batch: int = 10_000
    ) -> Iterator[list[tuple[str, str | None, str]]]:
        """The rows of a snapshot as (key, vals, hash), in batches."""
        cur = self.conn.execute(
            "SELECT key, vals, hash FROM snapshot_rows WHERE scope=? ORDER BY key", (scope,)
        )
        while True:
            rows = cur.fetchmany(batch)
            if not rows:
                return
            yield [tuple(r) for r in rows]  # type: ignore[misc]

    def save_snapshot(
        self,
        scope: str,
        batches: Iterable[Sequence[tuple[Any, Any, Any]]],
        run_id: int | None = None,
    ) -> int:
        """Replace a snapshot with the given (key, vals, hash) rows; returns the row count."""
        n = 0
        with self.tx() as c:
            c.execute("DELETE FROM snapshot_rows WHERE scope=?", (scope,))
            for rows in batches:
                c.executemany(
                    "INSERT OR REPLACE INTO snapshot_rows VALUES (?,?,?,?)",
                    ((scope, k, v, h) for k, v, h in rows),
                )
                n += len(rows)
            c.execute(
                "INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?)",
                (scope, time.time(), n, run_id),
            )
        return n

    def delete_snapshot(self, scope: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM snapshot_rows WHERE scope=?", (scope,))
            c.execute("DELETE FROM snapshots WHERE scope=?", (scope,))

    # switched-off business logic (write.logic)

    def add_logic_toggle(
        self,
        *,
        owner: str,
        run_id: int | None,
        kind: str,
        entity: str,
        object_id: str,
        name: str,
        host: str,
        pid: int,
    ) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO logic_toggles (owner, run_id, kind, entity, object_id, name, host, "
                "pid, disabled_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (owner, run_id, kind, entity, object_id, name, host, pid, time.time()),
            )
            return int(cur.lastrowid or 0)

    def finish_logic_toggle(self, toggle_id: int, error: str | None = None) -> None:
        """Mark a toggle restored, or record why restoring it failed (it stays open)."""
        with self.tx() as c:
            if error is None:
                c.execute(
                    "UPDATE logic_toggles SET restored_at=?, error=NULL WHERE id=?",
                    (time.time(), toggle_id),
                )
            else:
                c.execute("UPDATE logic_toggles SET error=? WHERE id=?", (error, toggle_id))

    def open_logic_toggles(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM logic_toggles WHERE restored_at IS NULL ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]


def _split(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]


def open_store(profile_name: str) -> Store:
    return Store(store_path(profile_name))


MCP_STORE = "mcp"


def mcp_store_path() -> Path:
    from d365tool.config import data_dir

    return data_dir() / "mcp" / f"{MCP_STORE}.sqlite"


def open_mcp_store() -> Store:
    """The app-wide MCP store: the call log (`mcp_audit`) and MCP write plans / approvals."""
    path = mcp_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return Store(path)
