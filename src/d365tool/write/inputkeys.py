"""Duplicate input rows across the chunks of one destination input.

A job plans a big input in chunks; `dedupe` only sees one chunk. `InputKeys` keeps every
match key planned so far in a SQLite table (in the run's job database, so memory stays
bounded by the chunk size) and applies `on_duplicate_input` against all earlier chunks:

- error: a later row naming a key already planned is invalid (DUPLICATE_KEY);
- first: the later row is skipped;
- last: the later row is kept and the earlier one is *retracted*: its chunk's stored plan
  loses the record (see `engine.retract_rows`) before anything is written.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from d365tool.write.payloads import Record
from d365tool.write.prepare import RowIssue, record_ident

LOOKUP_BATCH = 500


class InputKeys:
    def __init__(self, db: sqlite3.Connection, name: str = "_input_keys"):
        self.db = db
        self.table = name
        self.retract_table = name + "_retract"
        for t in (self.table, self.retract_table):
            db.execute(f'DROP TABLE IF EXISTS "{t}"')
        db.execute(
            f'CREATE TABLE "{self.table}" (ident TEXT PRIMARY KEY, chunk INTEGER, '
            "row INTEGER, offset INTEGER, match_key TEXT)"
        )
        db.execute(
            f'CREATE TABLE "{self.retract_table}" (chunk INTEGER, row INTEGER, '
            "later INTEGER, match_key TEXT)"
        )
        db.commit()

    def check(
        self,
        records: list[Record],
        pending: dict[int, tuple[Any, ...]] | None,
        policy: str,
        *,
        chunk: int,
        row_offset: int,
    ) -> tuple[list[Record], list[RowIssue], list[RowIssue]]:
        """Records of one chunk (already deduplicated within it) checked against the
        earlier chunks; returns kept, invalid and skipped rows. Rows are 1-based within
        the chunk; messages give input-wide row numbers."""
        idents = [(rec, record_ident(rec, pending)) for rec in records]
        keys = [i for _, i in idents if i is not None]
        prev: dict[str, tuple[int, int, int, str | None]] = {}
        for start in range(0, len(keys), LOOKUP_BATCH):
            part = keys[start : start + LOOKUP_BATCH]
            marks = ",".join("?" for _ in part)
            for ident, ch, row, off, mk in self.db.execute(
                f'SELECT ident, chunk, row, offset, match_key FROM "{self.table}" '
                f"WHERE ident IN ({marks})",
                part,
            ):
                prev[ident] = (ch, row, off, mk)
        kept: list[Record] = []
        invalid: list[RowIssue] = []
        skipped: list[RowIssue] = []
        upserts: list[tuple[Any, ...]] = []
        retract: list[tuple[Any, ...]] = []
        for rec, ident in idents:
            if ident is None:
                kept.append(rec)
                continue
            here = (ident, chunk, rec.row, row_offset, rec.match_key)
            old = prev.get(ident)
            if old is None:
                kept.append(rec)
                upserts.append(here)
                continue
            ch, row, off, _ = old
            if policy == "last":
                retract.append((ch, row, row_offset + rec.row, old[3]))
                kept.append(rec)
                upserts.append(here)
                continue
            issue = RowIssue(
                row=rec.row,
                code="DUPLICATE_KEY",
                message=f"same record as row {off + row} ({rec.match_key})",
                match_key=rec.match_key,
            )
            (skipped if policy == "first" else invalid).append(issue)
        if upserts:
            self.db.executemany(
                f'INSERT OR REPLACE INTO "{self.table}" VALUES (?,?,?,?,?)', upserts
            )
        if retract:
            self.db.executemany(f'INSERT INTO "{self.retract_table}" VALUES (?,?,?,?)', retract)
        self.db.commit()
        return kept, invalid, skipped

    def retractions(self) -> dict[int, list[RowIssue]]:
        """Earlier rows to drop from their chunk's plan (policy last), by chunk."""
        out: dict[int, list[RowIssue]] = {}
        for ch, row, later, mk in self.db.execute(
            f'SELECT chunk, row, later, match_key FROM "{self.retract_table}" ORDER BY chunk, row'
        ):
            out.setdefault(int(ch), []).append(
                RowIssue(
                    row=int(row),
                    code="DUPLICATE_KEY",
                    message=f"same record as row {later} ({mk}); keeping the last",
                    match_key=mk,
                )
            )
        return out

    def drop(self) -> None:
        for t in (self.table, self.retract_table):
            self.db.execute(f'DROP TABLE IF EXISTS "{t}"')
        self.db.commit()
