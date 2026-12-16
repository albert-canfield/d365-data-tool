"""Golden snapshots of translated queries: compare, show drift as a diff, or regenerate.

Set D365TOOL_UPDATE_GOLDEN=1 to rewrite the snapshot of every case that drifted (review the
change with `git diff tests/sql`), e.g.

    D365TOOL_UPDATE_GOLDEN=1 uv run pytest tests/sql -k golden

Only the expected keys a case already has are compared (plus the required ones); a case
with only `sql` gets a full snapshot on its first update run.
"""

from __future__ import annotations

import difflib
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from fetchxml_compare import canonical, pretty

from d365tool.sql import DmlStatement, TranslatedQuery

UPDATE = os.environ.get("D365TOOL_UPDATE_GOLDEN") == "1"
SERVER_KEYS = ("fetchxml", "odata", "warnings")
LOCAL_KEYS = ("scans", "local", "columns", "warnings")


def load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def server_snapshot(q: TranslatedQuery) -> dict[str, Any]:
    return {
        "fetchxml": pretty(q.fetchxml) + "\n",
        "odata": q.odata,
        "columns": [{c.name: c.fetch_key} for c in q.columns],
        "warnings": list(q.warnings),
    }


def local_snapshot(q: TranslatedQuery) -> dict[str, Any]:
    lr = q.local_remainder
    assert lr is not None, "expected a local plan"
    return {
        "scans": [
            {
                "table": s.table,
                "aggregate": s.aggregate,
                "columns": list(s.columns),
                "fetchxml": pretty(s.query.fetchxml) + "\n",
            }
            for s in lr.scans
        ],
        "local": lr.tsql,
        "columns": [c.name for c in q.columns],
        "warnings": list(q.warnings),
    }


def query_snapshot(q: TranslatedQuery) -> dict[str, Any]:
    return local_snapshot(q) if q.local_remainder is not None else server_snapshot(q)


def dml_snapshot(stmt: DmlStatement, read: TranslatedQuery) -> dict[str, Any]:
    dml: dict[str, Any] = {
        "action": stmt.action,
        "entity": stmt.entity,
        "columns": list(stmt.columns),
        "read_sql": stmt.read_sql,
    }
    if stmt.typed_refs:
        dml["typed_refs"] = dict(stmt.typed_refs)
    snap = query_snapshot(read)
    snap["warnings"] = list(stmt.warnings) + snap["warnings"]
    return {"dml": dml, **snap}


def _same(key: str, expected: Any, actual: Any) -> bool:
    if key == "fetchxml":
        return isinstance(expected, str) and canonical(expected) == canonical(actual)
    if key == "scans":
        return (
            isinstance(expected, list)
            and len(expected) == len(actual)
            and all(
                set(e) == set(a) and all(_same(k, e[k], a[k]) for k in a)
                for e, a in zip(expected, actual, strict=True)
            )
        )
    if key == "warnings":
        # Expected entries are fragments each warning must contain, in any order.
        exp = list(expected or [])
        return all(any(f in w for w in actual) for f in exp) and all(
            any(f in w for f in exp) for w in actual
        )
    return expected == actual


def _readable(key: str, value: Any) -> Any:
    if key == "fetchxml" and isinstance(value, str):
        return pretty(value) + "\n"
    if key == "scans" and isinstance(value, list):
        return [{k: _readable(k, v) for k, v in s.items()} for s in value]
    return value


class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper: yaml.SafeDumper, data: str) -> yaml.Node:
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Dumper.add_representer(str, _str)


def dump(data: dict[str, Any]) -> str:
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=100)


def check(path: Path, case: dict[str, Any], actual: dict[str, Any], required: tuple[str, ...]):
    """Fail with a diff of the drifted keys, or rewrite them when updating."""
    keys = [k for k in actual if k in case or k in required]
    drift = [k for k in keys if not _same(k, case.get(k), actual[k])]
    if not drift:
        return
    if UPDATE:
        updated = {"sql": case.get("sql"), **case}
        for k, v in actual.items():
            if k in drift or k not in case:
                updated[k] = v
        path.write_text(dump(updated), encoding="utf-8")
        return
    want = dump({k: _readable(k, case.get(k)) for k in drift}).splitlines()
    got = dump({k: _readable(k, actual[k]) for k in drift}).splitlines()
    diff = "\n".join(
        difflib.unified_diff(want, got, f"{path.name} (expected)", "actual", lineterm="")
    )
    pytest.fail(
        f"{path.name}: {', '.join(drift)} drifted (D365TOOL_UPDATE_GOLDEN=1 rewrites it)\n{diff}",
        pytrace=False,
    )
