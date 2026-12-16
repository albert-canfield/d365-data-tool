"""FetchXML golden suite: each tests/sql/golden_fetch/*.yaml holds hand-written `fetchxml` and
its expected snapshot:

- `checks`: what the builder's checker reports against the fixture metadata;
- `sql` / `warnings`: the FetchXML → SQL conversion;
- `refetch`: that SQL translated back to FetchXML (or `refetch_local`, why it runs locally).

D365TOOL_UPDATE_GOLDEN=1 rewrites drifted snapshots (see snapshots.py).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fetchxml_compare import pretty
from snapshots import check, load

from d365tool.sql import SqlTranslationError, fetchxml_entities, fetchxml_to_query, translate
from d365tool.ui.fetchcheck import check_fetch
from d365tool.ui.querytools import operator_specs

GOLDEN = Path(__file__).parent / "golden_fetch"
CASES = sorted(GOLDEN.glob("*.yaml"))
KEYS = ("checks", "sql", "warnings", "refetch", "refetch_local")


def snapshot(xml: str, metadata) -> dict:
    metas = {n: metadata.get_entity(n) for n in fetchxml_entities(xml)}
    res = check_fetch(xml, metas, operator_specs())
    out: dict = {"checks": res.errors + res.warnings}
    back = fetchxml_to_query(xml, metadata)
    out["sql"] = back.sql
    out["warnings"] = list(back.warnings)
    try:
        q = translate(back.sql, metadata, allow_local=True)
    except SqlTranslationError as e:
        out["refetch_local"] = f"not runnable here: {e}"
        return out
    if q.local_remainder is None:
        out["refetch"] = pretty(q.fetchxml) + "\n"
    else:
        out["refetch_local"] = q.local_remainder.reason
    return out


def test_fetch_golden_suite_has_the_worked_example():
    assert any("surcharge" in load(p)["fetchxml"] for p in CASES)


@pytest.mark.parametrize("path", CASES, ids=[p.stem for p in CASES])
def test_fetch_golden(path: Path, metadata):
    case = load(path)
    check(path, case, snapshot(case["fetchxml"], metadata), KEYS[:3])
