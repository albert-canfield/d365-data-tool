"""Golden query suite: each tests/sql/golden/*.yaml holds `sql` and its expected snapshot.

- a query the server runs whole: `fetchxml`, `odata`, optional `columns` (output name →
  FetchXML result key, in order) and `warnings` (fragments; absent means none);
- `dml` (INSERT / UPDATE / DELETE dry run): the statement's write action, target and read
  query, plus that read query's snapshot (server, or `scans` / `local` when it runs locally).

Optional input: `page_size`. Local plans live in golden_local/ (test_local.py). Drift fails
with a diff; D365TOOL_UPDATE_GOLDEN=1 rewrites the drifted snapshots (see snapshots.py).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from snapshots import LOCAL_KEYS, SERVER_KEYS, check, dml_snapshot, load, server_snapshot

from d365tool.sql import parse_dml, translate

GOLDEN = Path(__file__).parent / "golden"
CASES = sorted(GOLDEN.glob("*.yaml"))


def test_golden_suite_is_large_enough():
    assert len(CASES) >= 50
    tables = {t for p in CASES for t in ("lead", "incident") if f" {t}" in load(p)["sql"]}
    assert tables == {"lead", "incident"}


@pytest.mark.parametrize("path", CASES, ids=[p.stem for p in CASES])
def test_golden(path: Path, metadata):
    case = load(path)
    if "dml" in case:
        stmt = parse_dml(case["sql"], metadata)
        read = translate(stmt.read_sql, metadata, allow_local=True)
        keys = LOCAL_KEYS if read.local_remainder else SERVER_KEYS
        check(path, case, dml_snapshot(stmt, read), ("dml", *keys))
        return
    q = translate(case["sql"], metadata, page_size=case.get("page_size"))
    check(path, case, server_snapshot(q), SERVER_KEYS)
