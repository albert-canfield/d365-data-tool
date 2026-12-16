"""Golden-file suite: each tests/sql/golden/*.yaml holds `sql`, `fetchxml` and `odata`.

Optional keys: `page_size`, `warnings` (substrings that must appear), `columns`
(mapping of output name → FetchXML result key, in order).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fetchxml_compare import canonical, pretty

from d365tool.sql import translate

GOLDEN = Path(__file__).parent / "golden"
CASES = sorted(GOLDEN.glob("*.yaml"))


def test_golden_suite_is_large_enough():
    assert len(CASES) >= 50


@pytest.mark.parametrize("path", CASES, ids=[p.stem for p in CASES])
def test_golden(path: Path, metadata):
    case = yaml.safe_load(path.read_text(encoding="utf-8"))
    result = translate(case["sql"], metadata, page_size=case.get("page_size"))

    expected_xml = case["fetchxml"]
    if canonical(result.fetchxml) != canonical(expected_xml):
        pytest.fail(
            f"FetchXML mismatch\n--- expected\n{pretty(expected_xml)}\n"
            f"--- actual\n{result.pretty_fetchxml()}"
        )
    assert result.odata == case["odata"], result.odata_unavailable
    for fragment in case.get("warnings") or []:
        assert any(fragment in w for w in result.warnings), result.warnings
    if "warnings" not in case:
        assert not result.warnings, result.warnings
    if "columns" in case:
        assert [{c.name: c.fetch_key} for c in result.columns] == case["columns"]
