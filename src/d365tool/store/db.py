"""SQLite store: metadata cache, run history, key-value state."""

from __future__ import annotations

import errno
import logging
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from d365tool import __version__
from d365tool.config import store_path
from d365tool.oscompat import replace_file, unlink_file
from d365tool.store import notices
from d365tool.store.errors import (
    FULL,
    IO_ERROR,
    READ_ONLY,
    RELEASES_URL,
    SCHEMA_UNREADABLE,
    StoreError,
    StoreLocked,
    StoreTooNew,
    StoreUnavailable,
)
from d365tool.store.versions import version_key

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
APP_VERSION = __version__
# kv keys: the version of the app that last opened the store, and the newest that ever did.
KV_LAST_APP = "app.last_version"
KV_NEWEST_APP = "app.newest_version"
BUSY_TIMEOUT_S = 30.0
BUSY_RETRIES = (0.05, 0.1, 0.2, 0.4)
QUICK_BUSY_S = 0.05
STAMP_BUSY_MS = 250

log = logging.getLogger("d365tool.store")


class Store:
    """One SQLite store. Opening it migrates it to this version's schema.

    Raises `StoreTooNew` (never touching the file) when a newer version saved it,
    `StoreLocked` when another process holds it longer than `busy_timeout`, and
    `StoreUnavailable` when the disk is full or the folder is read-only. A file that is not
    a database (damaged) is moved aside to `<name>.corrupt-<time>.sqlite` and a fresh store
    is started; `recovered_from` is then the moved file.
    """

    def __init__(
        self, path: Path | str, *, busy_timeout: float = BUSY_TIMEOUT_S, recover: bool = True
    ):
        self.path = str(path)
        self.busy_timeout = busy_timeout
        self.recovered_from: Path | None = None
        self.newer_app: str | None = None
        try:
            self._open()
        except StoreError:
            raise
        except sqlite3.DatabaseError as e:
            if not (recover and _is_corrupt(e) and self._on_disk()):
                raise _translate(e, self.path) from e
            self.recovered_from = _set_aside(Path(self.path), e)
            try:
                self._open()
            except StoreError:
                raise
            except sqlite3.Error as e2:
                raise _translate(e2, self.path) from e2
        except sqlite3.Error as e:
            raise _translate(e, self.path) from e
        except OSError as e:
            raise StoreUnavailable(self.path, _os_reason(e)) from e

    def _on_disk(self) -> bool:
        return self.path != ":memory:" and not self.path.startswith("file:")

    def _open(self) -> None:
        if self._on_disk():
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=self.busy_timeout, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout * 1000)}")
            _retry_busy(lambda: conn.execute("PRAGMA journal_mode=WAL"))
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self.conn = conn
            self._migrate()
            self._stamp_version()
        except BaseException:
            conn.close()
            raise

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        try:
            _retry_busy(lambda: self.conn.execute("BEGIN IMMEDIATE"))
        except sqlite3.Error as e:
            raise _translate(e, self.path) from e
        try:
            yield self.conn
        except BaseException as e:
            _rollback(self.conn)
            if isinstance(e, sqlite3.Error) and not isinstance(e, StoreError):
                t = _translate(e, self.path)
                if t is not e:
                    raise t from e
            raise
        try:
            self.conn.execute("COMMIT")
        except sqlite3.Error as e:
            _rollback(self.conn)
            raise _translate(e, self.path) from e

    def _migrate(self) -> None:
        current = self.schema_version()
        if current > SCHEMA_VERSION:
            raise self._too_new(current)
        if current == SCHEMA_VERSION:
            return
        # One IMMEDIATE transaction: a second process opening the store at the same time
        # waits here and then finds the work done.
        with self.tx() as c:
            c.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            current = self.schema_version()
            if current > SCHEMA_VERSION:
                raise self._too_new(current)
            for i in range(current, SCHEMA_VERSION):
                for stmt in _split(MIGRATIONS[i]):
                    _apply(c, stmt)
                c.execute("DELETE FROM schema_version")
                c.execute("INSERT INTO schema_version(version) VALUES (?)", (i + 1,))
            if current < SCHEMA_VERSION:
                self._write_stamp(c)

    def _too_new(self, found: int) -> StoreTooNew:
        saved_by = None
        try:
            row = self.conn.execute("SELECT value FROM kv WHERE key=?", (KV_NEWEST_APP,)).fetchone()
            saved_by = row[0] if row else None
        except sqlite3.Error:
            pass
        return StoreTooNew(self.path, found, SCHEMA_VERSION, saved_by)

    def schema_version(self) -> int:
        has = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
        ).fetchone()
        if not has:
            return 0
        row = self.conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        return int(row[0] or 0)

    def _write_stamp(self, c: sqlite3.Connection) -> None:
        now = time.time()
        c.execute("INSERT OR REPLACE INTO kv VALUES (?,?,?)", (KV_LAST_APP, APP_VERSION, now))
        if self.newer_app is None:
            c.execute("INSERT OR REPLACE INTO kv VALUES (?,?,?)", (KV_NEWEST_APP, APP_VERSION, now))

    def _stamp_version(self) -> None:
        """Record this app version in the store; warn when a newer one used it last."""
        last, newest = self.kv_get(KV_LAST_APP), self.kv_get(KV_NEWEST_APP)
        if newest and version_key(newest) > version_key(APP_VERSION):
            self.newer_app = newest
            text = (
                f"{Path(self.path).name} was last used by version {newest} of the app; this is "
                f"version {APP_VERSION}. It works, but update the app (Check for Updates…, or "
                f"{RELEASES_URL}) to keep everything that version added."
            )
            if notices.add(f"{notices.NEWER_APP}{newest}:{self.path}", text, "warn"):
                log.warning("%s", text)
        if last == APP_VERSION and (self.newer_app or newest == APP_VERSION):
            return
        # A stamp is a nicety: never wait long for it or fail the open over it.
        try:
            self.conn.execute(f"PRAGMA busy_timeout={STAMP_BUSY_MS}")
            with self.tx() as c:
                self._write_stamp(c)
        except (sqlite3.Error, StoreError) as e:
            log.debug("could not record the app version in %s: %s", self.path, e)
        finally:
            self.conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout * 1000)}")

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
        succeeded = sum(1 for o in ops if o[4] not in ("failed", "changed_since_review"))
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

    def runs_of(self, kind: str, target: str, limit: int = 50) -> list[dict[str, Any]]:
        """The latest runs of one job or flow, newest first."""
        return [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM runs WHERE kind=? AND target=? ORDER BY id DESC LIMIT ?",
                (kind, target, limit),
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

    def finish_logic_toggle(
        self, toggle_id: int, error: str | None = None, note: str | None = None
    ) -> None:
        """Mark a toggle restored, or record why restoring it failed (it stays open).
        `note`: closed, and why there was nothing to restore (kept in `error`)."""
        with self.tx() as c:
            if error is None:
                c.execute(
                    "UPDATE logic_toggles SET restored_at=?, error=? WHERE id=?",
                    (time.time(), note, toggle_id),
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


def _apply(c: sqlite3.Connection, stmt: str) -> None:
    """Run one migration statement; one whose effect is already there is skipped, so a
    migration can be re-run safely."""
    try:
        c.execute(stmt)
    except sqlite3.OperationalError as e:
        msg = str(e).lower()
        if "already exists" in msg or "duplicate column name" in msg:
            log.info("migration step already applied (%s): %s", e, stmt.split("\n")[0])
            return
        raise


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _code(e: BaseException) -> str:
    return str(getattr(e, "sqlite_errorname", "") or "")


def _is_busy(e: BaseException) -> bool:
    code = _code(e)
    if code:
        return code.startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
    return "locked" in str(e).lower() or "busy" in str(e).lower()


def _retry_busy[T](fn: Callable[[], T], delays: Iterable[float] = BUSY_RETRIES) -> T:
    """`fn`, retried briefly while SQLite reports the database busy. SQLite's own busy
    timeout covers most waits; a few cases (WAL recovery, snapshot conflicts) return busy
    at once, and only those are retried (a call that already waited out the timeout is not)."""
    for delay in (*delays, None):
        t0 = time.monotonic()
        try:
            return fn()
        except sqlite3.OperationalError as e:
            waited = time.monotonic() - t0 >= QUICK_BUSY_S
            if delay is None or waited or not _is_busy(e):
                raise
            time.sleep(delay)
    raise AssertionError("unreachable")


def _is_corrupt(e: sqlite3.DatabaseError) -> bool:
    code = _code(e)
    msg = str(e).lower()
    if "malformed database schema" in msg:
        # Often a schema this SQLite cannot parse (a newer app); never set that aside.
        return False
    if code:
        return code == "SQLITE_NOTADB" or code.startswith("SQLITE_CORRUPT")
    return "file is not a database" in msg or "disk image is malformed" in msg


def _translate(e: sqlite3.Error, path: str) -> sqlite3.Error:
    """A user-facing error for SQLite failures the user can act on; others unchanged."""
    if isinstance(e, StoreError):
        return e
    code = _code(e)
    msg = str(e).lower()
    if _is_busy(e):
        return StoreLocked(path)
    if code == "SQLITE_FULL" or "database or disk is full" in msg:
        return StoreUnavailable(path, FULL)
    if (
        code.startswith(("SQLITE_READONLY", "SQLITE_CANTOPEN", "SQLITE_PERM", "SQLITE_AUTH"))
        or "readonly database" in msg
        or "unable to open database" in msg
    ):
        return StoreUnavailable(path, READ_ONLY)
    if code.startswith("SQLITE_IOERR") or "disk i/o error" in msg:
        return StoreUnavailable(path, IO_ERROR)
    if "malformed database schema" in msg:
        return StoreUnavailable(path, SCHEMA_UNREADABLE)
    return e


def _os_reason(e: OSError) -> str:
    if e.errno == errno.ENOSPC:
        return FULL
    return f"{READ_ONLY} ({e.strerror or e})"


def _healthy(path: Path) -> bool:
    try:
        conn = sqlite3.connect(str(path), timeout=1)
    except sqlite3.Error:
        return False
    try:
        return conn.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def corrupt_name(path: Path, when: float | None = None) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(when))
    suffix = path.suffix or ".sqlite"
    target = path.with_name(f"{path.stem}.corrupt-{stamp}{suffix}")
    n = 2
    while target.exists():
        target = path.with_name(f"{path.stem}.corrupt-{stamp}-{n}{suffix}")
        n += 1
    return target


def _set_aside(path: Path, err: BaseException) -> Path | None:
    """Move a damaged store (and its WAL) aside so a fresh one can start; the old file is
    kept for recovery. None when another process already did it."""
    if not path.exists() or _healthy(path):
        return None
    target = corrupt_name(path)
    try:
        replace_file(path, target)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise StoreUnavailable(
            path,
            f"the file is damaged ({err}) and could not be moved aside ({e.strerror or e}). "
            "Close other D365 Data Tools windows and command-line runs, then try again.",
        ) from e
    for side in ("-wal", "-journal"):
        src = Path(f"{path}{side}")
        if src.exists():
            try:
                replace_file(src, Path(f"{target}{side}"))
            except OSError:
                log.warning("could not move %s aside", src)
    try:
        unlink_file(Path(f"{path}-shm"))
    except OSError:
        pass
    text = (
        f"The data file {path.name} was damaged ({err}). It was moved to {target.name} in "
        "the same folder and a fresh one was started; run history and caches saved before "
        "are in the moved file."
    )
    log.warning("%s (%s)", text, target)
    notices.add(f"recovered:{path}", text, "warn")
    return target


def inspect_store(path: Path | str, timeout: float = 1.0) -> dict[str, Any] | None:
    """Read a store's schema version and app stamps without changing anything; None when
    there is no readable store there. Raises `StoreTooNew` for a newer store."""
    p = Path(path)
    if not p.is_file():
        return None
    try:
        conn = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=timeout)
    except sqlite3.Error:
        return None
    try:
        version = 0
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
        ).fetchone():
            version = int(
                conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] or 0
            )
        stamps: dict[str, str] = {}
        try:
            stamps = dict(
                conn.execute(
                    "SELECT key, value FROM kv WHERE key IN (?, ?)", (KV_LAST_APP, KV_NEWEST_APP)
                ).fetchall()
            )
        except sqlite3.Error:
            pass
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if version > SCHEMA_VERSION:
        raise StoreTooNew(p, version, SCHEMA_VERSION, stamps.get(KV_NEWEST_APP))
    return {
        "path": str(p),
        "schema": version,
        "last_app": stamps.get(KV_LAST_APP),
        "newest_app": stamps.get(KV_NEWEST_APP),
    }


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
