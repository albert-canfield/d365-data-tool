"""`dry_run_copy`: a dry run also writes its preview next to the real file as
'<name> (dry run)', and only a real run writes the real file."""

from __future__ import annotations

import csv

import pytest
from connfixtures import go

ROWS = "sku,price\nP1,1.5\nP2,2.25\n"

JOB = """
job: price-export
sources:
  prices: {type: csv, path: prices.csv}
destinations:
  - type: csv
    from: prices
    when: "WHEN"
    path: out/prices.csv
    dry_run_copy: true
"""


@pytest.fixture
def work(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    (d / "prices.csv").write_text(ROWS, encoding="utf-8")
    return d


def skus(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return [r["sku"] for r in csv.DictReader(fh)]


async def test_a_dry_run_writes_the_copy_and_not_the_real_file(store, client, work, tmp_path):
    rep = await go(JOB.replace("WHEN", "1 = 1"), store, client, work, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert skus(work / "out" / "prices (dry run).csv") == ["P1", "P2"]
    assert not (work / "out" / "prices.csv").exists()
    assert any("dry-run copy:" in w for w in rep.destinations[0].warnings)


async def test_a_real_run_writes_the_real_file_only(store, client, work, tmp_path):
    rep = await go(JOB.replace("WHEN", "1 = 1"), store, client, work, tmp_path)
    assert rep.status == "ok", rep.errors
    assert skus(work / "out" / "prices.csv") == ["P1", "P2"]
    assert not (work / "out" / "prices (dry run).csv").exists()


async def test_a_dry_run_with_no_rows_removes_a_stale_copy(store, client, work, tmp_path):
    await go(JOB.replace("WHEN", "1 = 1"), store, client, work, tmp_path, dry_run=True)
    assert (work / "out" / "prices (dry run).csv").exists()
    await go(JOB.replace("WHEN", "1 = 0"), store, client, work, tmp_path, dry_run=True)
    assert not (work / "out" / "prices (dry run).csv").exists()


async def test_without_the_option_a_dry_run_only_previews(store, client, work, tmp_path):
    job = JOB.replace("WHEN", "1 = 1").replace("    dry_run_copy: true\n", "")
    rep = await go(job, store, client, work, tmp_path, dry_run=True)
    assert rep.status == "planned"
    assert not (work / "out" / "prices (dry run).csv").exists()
    assert rep.destinations[0].output_preview
