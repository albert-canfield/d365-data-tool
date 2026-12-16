"""A small dotted-path selector and JSON flattening (no JSONPath dependency).

Paths look like `data.items`, `$.result[0].rows`, `items[*].lines` or `a."odd.key"`.
`[*]` maps the rest of the path over a list and concatenates the results.
"""

from __future__ import annotations

import json
import re
from typing import Any

_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|\[(\*|-?\d+)\]|([^.\[\]"]+)')


class PathError(ValueError):
    pass


def parse_path(path: str) -> list[str | int]:
    p = path.strip()
    if p in ("", "$"):
        return []
    if p.startswith("$"):
        p = p[1:].lstrip(".")
    out: list[str | int] = []
    pos = 0
    while pos < len(p):
        if p[pos] == ".":
            pos += 1
            continue
        m = _TOKEN.match(p, pos)
        if not m:
            raise PathError(f"bad path '{path}' at position {pos}")
        quoted, index, name = m.groups()
        if quoted is not None:
            out.append(quoted.replace('\\"', '"'))
        elif index is not None:
            out.append("*" if index == "*" else int(index))
        else:
            out.append(name)
        pos = m.end()
    return out


def _walk(value: Any, parts: list[str | int]) -> Any:
    for i, part in enumerate(parts):
        if value is None:
            return None
        if part == "*":
            if not isinstance(value, list):
                return None
            rest = parts[i + 1 :]
            out: list[Any] = []
            for item in value:
                got = _walk(item, rest)
                if isinstance(got, list):
                    out.extend(got)
                elif got is not None:
                    out.append(got)
            return out
        if isinstance(part, int):
            if not isinstance(value, list) or not -len(value) <= part < len(value):
                return None
            value = value[part]
        elif isinstance(value, dict):
            value = value.get(part)
        else:
            return None
    return value


def select(doc: Any, path: str | None) -> Any:
    """The value at `path` (None when any part is missing)."""
    return doc if not path else _walk(doc, parse_path(path))


def records(doc: Any, path: str | None) -> list[dict[str, Any]]:
    """The records at `path`: a list of objects, one object, or nothing."""
    got = select(doc, path)
    if got is None:
        return []
    items = got if isinstance(got, list) else [got]
    return [x if isinstance(x, dict) else {"value": x} for x in items]


def flatten(rec: dict[str, Any], sep: str = "_", max_depth: int | None = None) -> dict[str, Any]:
    """Nested objects become columns joined by `sep`; lists stay JSON text."""
    out: dict[str, Any] = {}

    def go(prefix: str, value: Any, depth: int) -> None:
        if isinstance(value, dict) and value and (max_depth is None or depth < max_depth):
            for k, v in value.items():
                go(f"{prefix}{sep}{k}" if prefix else str(k), v, depth + 1)
        else:
            out[prefix] = cell(value)

    for k, v in rec.items():
        go(str(k), v, 0)
    return out


def cell(v: Any) -> Any:
    """A value as stored in a job table: booleans as 0/1, objects and lists as JSON."""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, dict | list):
        return json.dumps(v, ensure_ascii=False)
    return v


def nest(row: dict[str, Any], sep: str = ".") -> dict[str, Any]:
    """Dotted names to nested objects: {'a.b': 1} -> {'a': {'b': 1}}."""
    out: dict[str, Any] = {}
    for k, v in row.items():
        parts = k.split(sep)
        cur = out
        for p in parts[:-1]:
            nxt = cur.get(p)
            if not isinstance(nxt, dict):
                nxt = cur[p] = {}
            cur = nxt
        cur[parts[-1]] = v
    return out


def table(
    recs: list[dict[str, Any]],
    *,
    flat: bool = True,
    sep: str = "_",
    max_depth: int | None = None,
    columns: list[str] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Records to (columns, rows); columns in first-seen order, or `columns` when given."""
    rows = [
        flatten(r, sep, max_depth) if flat else {k: cell(v) for k, v in r.items()} for r in recs
    ]
    if columns:
        cols = list(columns)
    else:
        seen: dict[str, str] = {}
        for r in rows:
            for k in r:
                seen.setdefault(k.lower(), k)
        cols = list(seen.values())
    low = [{k.lower(): v for k, v in r.items()} for r in rows]
    return cols, [{c: r.get(c.lower()) for c in cols} for r in low]
