"""JSON and JSON Lines file sources."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from d365tool.connectors import jsonpath

LINES_SUFFIXES = (".jsonl", ".ndjson")


class JsonFileError(ValueError):
    pass


def read_json_records(
    path: Path, *, lines: bool | None = None, records: str | None = None, encoding: str = "utf-8"
) -> list[dict[str, Any]]:
    if not path.exists():
        raise JsonFileError(f"{path}: no such file")
    is_lines = path.suffix.lower() in LINES_SUFFIXES if lines is None else lines
    enc = "utf-8-sig" if encoding.lower().replace("_", "-") in ("utf-8", "utf8") else encoding
    text = path.read_text(encoding=enc)
    if is_lines:
        docs: list[Any] = []
        for n, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                docs.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise JsonFileError(f"{path}: line {n}: {e.msg}") from None
        out: list[dict[str, Any]] = []
        for d in docs:
            out += jsonpath.records(d, records)
        return out
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as e:
        raise JsonFileError(f"{path}: line {e.lineno}: {e.msg}") from None
    return jsonpath.records(doc, records)


READ_CHUNK = 1 << 20


def iter_json_records(
    path: Path,
    *,
    lines: bool | None = None,
    records: str | None = None,
    encoding: str = "utf-8",
    size: int = 5000,
) -> Iterator[list[dict[str, Any]]]:
    """`read_json_records` in batches of about `size` records; at least one batch. JSON
    Lines and a document that is a top-level array (with no `records` path) are read
    incrementally; any other document is parsed whole."""
    if not path.exists():
        raise JsonFileError(f"{path}: no such file")
    is_lines = path.suffix.lower() in LINES_SUFFIXES if lines is None else lines
    enc = "utf-8-sig" if encoding.lower().replace("_", "-") in ("utf-8", "utf8") else encoding
    if is_lines:
        out: list[dict[str, Any]] = []
        with path.open(encoding=enc) as fh:
            for n, line in enumerate(fh, start=1):
                if not line.strip():
                    continue
                try:
                    doc = json.loads(line)
                except json.JSONDecodeError as e:
                    raise JsonFileError(f"{path}: line {n}: {e.msg}") from None
                out += jsonpath.records(doc, records)
                if len(out) >= size:
                    yield out
                    out = []
        yield out
        return
    if not records and _starts_array(path, enc):
        yield from _iter_array(path, enc, size)
        return
    recs = read_json_records(path, lines=False, records=records, encoding=encoding)
    for start in range(0, len(recs), max(1, size)):
        yield recs[start : start + size]
    if not recs:
        yield []


def _starts_array(path: Path, enc: str) -> bool:
    with path.open(encoding=enc) as fh:
        while True:
            ch = fh.read(1)
            if not ch:
                return False
            if not ch.isspace():
                return ch == "["


def _iter_array(path: Path, enc: str, size: int) -> Iterator[list[dict[str, Any]]]:
    """The elements of a top-level JSON array, decoded one at a time from a buffer."""
    dec = json.JSONDecoder()
    out: list[Any] = []
    with path.open(encoding=enc) as fh:
        buf = fh.read(READ_CHUNK)
        eof = False
        line = 1  # line number of buf[0]

        def refill(keep_from: int) -> bool:
            nonlocal buf, eof, line
            more = fh.read(READ_CHUNK)
            if not more:
                eof = True
                return False
            line += buf.count("\n", 0, keep_from)
            buf = buf[keep_from:] + more
            return True

        def fail(at: int, msg: str) -> JsonFileError:
            return JsonFileError(f"{path}: line {line + buf.count(chr(10), 0, at)}: {msg}")

        pos = buf.index("[") + 1
        first, after_value = True, False
        while True:
            while pos < len(buf) and buf[pos].isspace():
                pos += 1
            if pos >= len(buf):
                if eof or not refill(pos):
                    raise fail(pos, "unexpected end of the array")
                pos = 0
                continue
            ch = buf[pos]
            if ch == "]" and (after_value or first):
                pos += 1
                break
            if after_value:
                if ch != ",":
                    raise fail(pos, "expected ',' or ']'")
                after_value, first = False, False
                pos += 1
                continue
            try:
                value, end = dec.raw_decode(buf, pos)
            except json.JSONDecodeError as e:
                if not eof and refill(pos):
                    pos = 0
                    continue
                raise fail(e.pos, e.msg) from None
            if end >= len(buf) and not eof and refill(pos):
                # The value may continue in the next read (a number cut in two).
                pos = 0
                continue
            out.append(value)
            first, after_value = False, True
            pos = end
            if len(out) >= size:
                yield jsonpath.records(out, None)
                out = []
        if (buf[pos:] + fh.read()).strip():
            raise fail(pos, "extra data after the array")
    yield jsonpath.records(out, None)
