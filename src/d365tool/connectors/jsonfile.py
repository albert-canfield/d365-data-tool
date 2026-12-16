"""JSON and JSON Lines file sources."""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TextIO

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
    """`read_json_records` in batches of about `size` records; at least one batch.

    Read incrementally: JSON Lines one line at a time, and a document by following the
    `records` path through the text, so the array it selects is decoded one element at a
    time (values beside the path are skipped without being decoded). A negative index
    keeps the records of only the last few elements of its array while reading on."""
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
    parts = jsonpath.parse_path(records) if records else []
    with path.open(encoding=enc) as fh:
        reader = _Reader(fh, path)
        out = []
        if reader.peek() == "":
            raise reader.fail("Expecting value")
        for value in reader.select(parts):
            out.append(value if isinstance(value, dict) else {"value": value})
            if len(out) >= size:
                yield out
                out = []
        if reader.peek() != "":
            raise reader.fail("Extra data")
    yield out


_WS = re.compile(r"[ \t\n\r]*")
_STR_BODY = re.compile(r'(?:[^"\\]|\\.)*', re.S)
_SPECIAL = re.compile(r'["\[\]{}]')


class _Reader:
    """A JSON document read through a buffer: values on the selected path are decoded,
    everything else is skipped."""

    def __init__(self, fh: TextIO, path: Path):
        self.fh = fh
        self.path = path
        self.dec = json.JSONDecoder()
        self.buf = fh.read(READ_CHUNK)
        self.pos = 0
        self.eof = not self.buf
        self.line = 1  # line number of buf[0]

    def refill(self, grow: bool = False) -> bool:
        """Drop what was read and add more text; False at the end of the file."""
        if self.eof:
            return False
        want = max(READ_CHUNK, len(self.buf) - self.pos) if grow else READ_CHUNK
        more = self.fh.read(want)
        if not more:
            self.eof = True
            return False
        self.line += self.buf.count("\n", 0, self.pos)
        self.buf = self.buf[self.pos :] + more
        self.pos = 0
        return True

    def fail(self, msg: str, at: int | None = None) -> JsonFileError:
        at = self.pos if at is None else at
        return JsonFileError(
            f"{self.path}: line {self.line + self.buf.count(chr(10), 0, at)}: {msg}"
        )

    def peek(self) -> str:
        """The next non-blank character ('' at the end of the file)."""
        while True:
            self.pos = _WS.match(self.buf, self.pos).end()  # type: ignore[union-attr]
            if self.pos < len(self.buf):
                return self.buf[self.pos]
            if not self.refill():
                return ""

    def expect(self, chars: str, what: str) -> str:
        ch = self.peek()
        if ch == "" or ch not in chars:
            raise self.fail(f"Expecting {what}")
        self.pos += 1
        return ch

    def decode(self) -> Any:
        if self.peek() == "":
            raise self.fail("Expecting value")
        while True:
            try:
                value, end = self.dec.raw_decode(self.buf, self.pos)
            except json.JSONDecodeError as e:
                # Text cut off by the end of the buffer, rather than a real error.
                cut = e.pos >= len(self.buf) - 6 or e.msg.startswith("Unterminated string")
                if cut and self.refill(grow=True):
                    continue
                raise self.fail(e.msg, e.pos) from None
            if end >= len(self.buf) and self.refill(grow=True):
                continue  # a number may go on in the next read
            self.pos = end
            return value

    def skip(self) -> None:
        ch = self.peek()
        if ch == '"':
            self.pos += 1
            self._skip_string()
        elif ch in ("[", "{"):
            self._skip_container()
        else:
            self.decode()

    def _skip_string(self) -> None:
        while True:
            self.pos = _STR_BODY.match(self.buf, self.pos).end()  # type: ignore[union-attr]
            if self.pos < len(self.buf) and self.buf[self.pos] == '"':
                self.pos += 1
                return
            if not self.refill():
                raise self.fail("Unterminated string")

    def _skip_container(self) -> None:
        depth = 0
        while True:
            m = _SPECIAL.search(self.buf, self.pos)
            if m is None:
                self.pos = len(self.buf)
                if not self.refill():
                    raise self.fail("Unexpected end of the document")
                continue
            ch = m.group()
            self.pos = m.end()
            if ch == '"':
                self._skip_string()
            elif ch in "[{":
                depth += 1
            else:
                depth -= 1
                if depth == 0:
                    return

    def items(self) -> Iterator[None]:
        """Position on each element of the array here (the caller reads or skips it)."""
        self.expect("[", "'['")
        if self.peek() == "]":
            self.pos += 1
            return
        while True:
            yield None
            if self.expect(",]", "',' delimiter") == "]":
                return

    def keys(self) -> Iterator[str]:
        """Each key of the object here, positioned on its value."""
        self.expect("{", "'{'")
        if self.peek() == "}":
            self.pos += 1
            return
        while True:
            if self.peek() != '"':
                raise self.fail("Expecting property name enclosed in double quotes")
            key = self.decode()
            self.expect(":", "':' delimiter")
            yield key
            if self.expect(",}", "',' delimiter") == "}":
                return

    def select(self, parts: list[str | int]) -> Iterator[Any]:
        """The records `jsonpath.records` would return for the value here, in order."""
        ch = self.peek()
        if not parts:
            if ch == "[":
                for _ in self.items():
                    yield self.decode()
                return
            value = self.decode()
            if value is not None:
                yield value
            return
        part, rest = parts[0], parts[1:]
        if isinstance(part, int) and part < 0 and ch == "[":
            last: deque[list[Any]] = deque(maxlen=-part)
            for _ in self.items():
                last.append(list(self.select(rest)))
            if len(last) == -part:
                yield from last[0]
        elif part == "*" and ch == "[":
            for _ in self.items():
                yield from self.select(rest)
        elif isinstance(part, int) and ch == "[":
            for i, _ in enumerate(self.items()):
                if i == part:
                    yield from self.select(rest)
                else:
                    self.skip()
        elif isinstance(part, str) and part != "*" and ch == "{":
            for key in self.keys():
                if key == part:
                    yield from self.select(rest)
                else:
                    self.skip()
        else:
            self.skip()
