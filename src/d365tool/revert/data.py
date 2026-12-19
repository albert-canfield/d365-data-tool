"""Revert data: what a real run changed, kept in its run folder so the run can be undone.

`revert-data.sqlite` in the run folder holds:

- `info`: the run (id, kind, job, profile, environment URL);
- `targets`: one line per destination that wrote Dataverse, Finance & Operations or
  Business Central: table, entity set, primary key, the destination's write options
  (bypass, batch size) and business-logic switches, the table's metadata, and `state`
  (`ok`, or `incomplete` with a `note` when the values before writing couldn't be kept);
- `records`: per written record (destination, chunk, input row): the operation, record id
  (for creates the id it got), the record as it was sent (`written`), the values it had
  just before (`before`: the columns written, for deletes every readable column),
  whether it was found then (`found`, which tells an upsert's create from its update), its
  version before and after writing when known, and the outcome (`result`, `message`);
- `files`: local files a file destination wrote: the path, whether it existed, the copy
  of its earlier version (under `files-before/`), and its hash after the run;
- `sent`: what went outside and can't be recalled (emails, HTTP calls, uploads, file
  actions, database tables): where, what and when.

A resumed run keeps the values captured by its first attempt (rows are never replaced).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

REVERT_FILE = "revert-data.sqlite"
FILES_BEFORE = "files-before"
FORMAT = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS info (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS targets (
    dest INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    kind TEXT NOT NULL,
    profile TEXT NOT NULL,
    url TEXT,
    entity TEXT NOT NULL,
    entity_set TEXT,
    primary_id TEXT,
    options TEXT,
    meta TEXT,
    state TEXT NOT NULL DEFAULT 'ok',
    note TEXT
);
CREATE TABLE IF NOT EXISTS records (
    dest INTEGER NOT NULL,
    chunk INTEGER NOT NULL,
    row INTEGER NOT NULL,
    op TEXT NOT NULL,
    record_id TEXT,
    key_path TEXT,
    written TEXT,
    before TEXT,
    found INTEGER,
    etag_before TEXT,
    etag_after TEXT,
    result TEXT,
    message TEXT,
    captured_at REAL NOT NULL,
    PRIMARY KEY (dest, chunk, row)
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dest INTEGER,
    label TEXT,
    path TEXT NOT NULL,
    existed INTEGER NOT NULL,
    backup TEXT,
    hash_before TEXT,
    hash_after TEXT,
    size_after INTEGER,
    written_at REAL,
    UNIQUE (dest, path)
);
CREATE TABLE IF NOT EXISTS sent (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dest INTEGER,
    label TEXT,
    kind TEXT NOT NULL,
    target TEXT,
    what TEXT,
    count INTEGER,
    at REAL NOT NULL
);
"""


def file_hash(path: Path) -> str | None:
    """sha256 of a file, or None when it isn't there."""
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
        return h.hexdigest()
    except OSError:
        return None


def _dump(v: Any) -> str | None:
    return None if v is None else json.dumps(v, default=str, ensure_ascii=False)


def _load(v: Any) -> Any:
    return None if v in (None, "") else json.loads(v)


class RevertData:
    """One run folder's revert data (opened for writing by the run, for reading by a
    revert)."""

    def __init__(self, folder: Path, *, create: bool = True) -> None:
        self.folder = Path(folder)
        self.path = self.folder / REVERT_FILE
        if not create and not self.path.is_file():
            raise FileNotFoundError(self.path)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)
        self.db.commit()

    @classmethod
    def open(cls, folder: Path | str) -> RevertData | None:
        """The revert data of a run folder, or None when it kept none."""
        if not (Path(folder) / REVERT_FILE).is_file():
            return None
        return cls(Path(folder), create=False)

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> RevertData:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # info

    def set_info(self, **values: Any) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO info(key, value) VALUES (?, ?)",
            [(k, json.dumps(v, default=str)) for k, v in values.items()],
        )
        self.db.commit()

    def info(self) -> dict[str, Any]:
        return {r["key"]: json.loads(r["value"]) for r in self.db.execute("SELECT * FROM info")}

    # targets

    def target(self, dest: int) -> dict[str, Any] | None:
        r = self.db.execute("SELECT * FROM targets WHERE dest=?", (dest,)).fetchone()
        return self._target(r) if r else None

    def targets(self) -> list[dict[str, Any]]:
        return [self._target(r) for r in self.db.execute("SELECT * FROM targets ORDER BY dest")]

    @staticmethod
    def _target(r: sqlite3.Row) -> dict[str, Any]:
        out = dict(r)
        out["options"] = _load(out["options"]) or {}
        out["meta"] = _load(out["meta"])
        return out

    def add_target(
        self,
        dest: int,
        *,
        label: str,
        kind: str,
        profile: str,
        url: str | None,
        entity: str,
        entity_set: str | None,
        primary_id: str | None,
        options: dict[str, Any] | None = None,
        meta: Any = None,
    ) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO targets(dest, label, kind, profile, url, entity, entity_set,"
            " primary_id, options, meta) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                dest,
                label,
                kind,
                profile,
                url,
                entity,
                entity_set,
                primary_id,
                _dump(options or {}),
                _dump(meta),
            ),
        )
        self.db.commit()

    def mark_incomplete(self, dest: int, note: str) -> None:
        self.db.execute(
            "UPDATE targets SET state='incomplete', note=? WHERE dest=?", (note[:1000], dest)
        )
        self.db.commit()

    # records

    def has_chunk(self, dest: int, chunk: int) -> bool:
        r = self.db.execute(
            "SELECT 1 FROM records WHERE dest=? AND chunk=? LIMIT 1", (dest, chunk)
        ).fetchone()
        return r is not None

    def add_records(self, dest: int, chunk: int, rows: list[dict[str, Any]]) -> None:
        """Records before they are written; ones kept by an earlier attempt stay."""
        now = time.time()
        self.db.executemany(
            "INSERT OR IGNORE INTO records(dest, chunk, row, op, record_id, key_path, written,"
            " before, found, etag_before, captured_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    dest,
                    chunk,
                    int(r["row"]),
                    str(r["op"]),
                    r.get("record_id"),
                    r.get("key_path"),
                    _dump(r.get("written")),
                    _dump(r.get("before")),
                    None if r.get("found") is None else int(bool(r["found"])),
                    r.get("etag_before"),
                    now,
                )
                for r in rows
            ],
        )
        self.db.commit()

    def set_results(self, dest: int, chunk: int, results: list[tuple[Any, ...]]) -> None:
        """(row, result, record id, message, etag after) of written rows."""
        self.db.executemany(
            "UPDATE records SET result=?, record_id=COALESCE(?, record_id), message=?,"
            " etag_after=COALESCE(?, etag_after) WHERE dest=? AND chunk=? AND row=?",
            [(res, rid, msg, tag, dest, chunk, row) for row, res, rid, msg, tag in results],
        )
        self.db.commit()

    def records(self, dest: int) -> list[dict[str, Any]]:
        out = []
        for r in self.db.execute("SELECT * FROM records WHERE dest=? ORDER BY chunk, row", (dest,)):
            d = dict(r)
            d["written"] = _load(d["written"]) or {}
            d["before"] = _load(d["before"])
            d["found"] = None if d["found"] is None else bool(d["found"])
            out.append(d)
        return out

    def counts(self) -> dict[str, int]:
        """Written records by result, over every target."""
        return {
            r[0] or "not_sent": int(r[1])
            for r in self.db.execute("SELECT result, COUNT(*) FROM records GROUP BY result")
        }

    # files

    def file_before(self, dest: int, label: str, path: Path) -> dict[str, Any]:
        """Keep a local file's current version (if any) before a destination replaces it."""
        path = Path(path)
        got = self.db.execute(
            "SELECT * FROM files WHERE dest=? AND path=?", (dest, str(path))
        ).fetchone()
        if got is not None:
            return dict(got)
        existed = path.is_file()
        backup = None
        h = None
        if existed:
            folder = self.folder / FILES_BEFORE
            folder.mkdir(parents=True, exist_ok=True)
            n = self.db.execute("SELECT COUNT(*) FROM files").fetchone()[0] + 1
            dst = folder / f"{n:03d}-{path.name}"
            import shutil

            shutil.copy2(path, dst)
            backup = str(dst.relative_to(self.folder))
            h = file_hash(dst)
        self.db.execute(
            "INSERT INTO files(dest, label, path, existed, backup, hash_before)"
            " VALUES (?,?,?,?,?,?)",
            (dest, label, str(path), int(existed), backup, h),
        )
        self.db.commit()
        return dict(
            self.db.execute(
                "SELECT * FROM files WHERE dest=? AND path=?", (dest, str(path))
            ).fetchone()
        )

    def file_after(self, dest: int, path: Path) -> None:
        path = Path(path)
        try:
            size = path.stat().st_size
        except OSError:
            size = None
        # A file the run removed is kept with an empty hash (it is "absent" after the run).
        self.db.execute(
            "UPDATE files SET hash_after=?, size_after=?, written_at=? WHERE dest=? AND path=?",
            (file_hash(path) or "", size, time.time(), dest, str(path)),
        )
        self.db.commit()

    def drop_file(self, dest: int, path: Path) -> None:
        """A file the destination didn't end up writing (it failed before replacing it)."""
        self.db.execute(
            "DELETE FROM files WHERE dest=? AND path=? AND hash_after IS NULL", (dest, str(path))
        )
        self.db.commit()

    def files(self) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self.db.execute("SELECT * FROM files WHERE hash_after IS NOT NULL ORDER BY id")
        ]

    # sent

    def add_sent(
        self,
        dest: int | None,
        label: str,
        kind: str,
        target: str,
        what: str,
        count: int | None = None,
    ) -> None:
        self.db.execute(
            "INSERT INTO sent(dest, label, kind, target, what, count, at) VALUES (?,?,?,?,?,?,?)",
            (dest, label, kind, target, what, count, time.time()),
        )
        self.db.commit()

    def sent(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM sent ORDER BY id")]

    def summary(self) -> dict[str, Any]:
        """What the run kept: written records by result, files and sent outputs."""
        written = sum(
            int(r[0])
            for r in self.db.execute("SELECT COUNT(*) FROM records WHERE result IS NOT NULL")
        )
        files = self.db.execute(
            "SELECT COUNT(*) FROM files WHERE hash_after IS NOT NULL"
        ).fetchone()[0]
        sent = self.db.execute("SELECT COUNT(*) FROM sent").fetchone()[0]
        incomplete = [
            f"{r['label']}: {r['note']}"
            for r in self.db.execute("SELECT label, note FROM targets WHERE state != 'ok'")
        ]
        return {
            "records": written,
            "files": int(files),
            "sent": int(sent),
            "incomplete": incomplete,
        }
