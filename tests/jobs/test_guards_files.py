"""Guards on file and database destinations: new values only (they have no current
values); held rows aren't written, clamped values are."""

from __future__ import annotations

import csv
from types import SimpleNamespace

import pytest
from connfixtures import go

from d365tool.connectors import sqldb

PRICES = "sku,price,cost\nP1,12.345,10\nP2,-3,1\nP3,250,100\nP4,8,9\n"

CSV_JOB = """
job: price-file
sources:
  prices: {type: csv, path: prices.csv, types: {price: real, cost: real}}
destinations:
  - type: csv
    from: prices
    path: out/prices.csv
    columns: {sku: sku, unit_price: price, cost: cost}
    guards:
      - {field: unit_price, min: 0, on_fail: clamp}
      - {field: unit_price, decimals: 2, on_fail: clamp}
      - {field: unit_price, max: 100, on_fail: review}
      - {expression: "new_unit_price >= new_cost", on_fail: warn}
"""


@pytest.fixture
def work(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    (d / "prices.csv").write_text(PRICES, encoding="utf-8")
    return d


def rows(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


async def test_a_file_destination_writes_clamped_values_and_leaves_held_rows_out(
    store, client, work, tmp_path
):
    rep = await go(CSV_JOB, store, client, work, tmp_path)
    assert rep.status == "ok", rep.errors
    got = rows(work / "out" / "prices.csv")
    assert [(r["sku"], r["unit_price"]) for r in got] == [
        ("P1", "12.35"),
        ("P2", "0.0"),
        ("P4", "8.0"),
    ]
    d = rep.destinations[0]
    assert d.written == 3 and d.counts == {"write": 3}
    assert d.held_by_guard == 1 and d.guard_clamped == 2
    assert d.reconciled is True and d.reconciliation["held_by_guard"] == 1
    warn = d.guards[3]
    assert warn["failed"] == 2 and warn["warned"] == 2  # P2 (0 < 1) and P4 (8 < 9)


async def test_a_file_dry_run_previews_what_a_real_run_writes(store, client, work, tmp_path):
    rep = await go(CSV_JOB, store, client, work, tmp_path, dry_run=True)
    d = rep.destinations[0]
    assert d.status == "planned" and d.counts == {"write": 3} and d.held_by_guard == 1
    assert [r["sku"] for r in rows(d.output_file)] == ["P1", "P2", "P4"]
    assert not (work / "out" / "prices.csv").exists()


async def test_a_file_stop_writes_nothing(store, client, work, tmp_path):
    job = CSV_JOB.replace("on_fail: review", "on_fail: stop")
    rep = await go(job, store, client, work, tmp_path)
    assert rep.status == "failed"
    assert any("guards stop the run" in e and "250 is over max 100" in e for e in rep.errors)
    assert not (work / "out" / "prices.csv").exists()
    dry = await go(job, store, client, work, tmp_path, dry_run=True)
    assert dry.status == "planned" and dry.destinations[0].guard_stop


async def test_change_rules_on_a_file_destination_are_refused(store, client, work, tmp_path):
    job = CSV_JOB.replace(
        "{field: unit_price, min: 0, on_fail: clamp}", "{field: unit_price, max_change_pct: 5}"
    )
    rep = await go(job, store, client, work, tmp_path)
    assert rep.status == "failed"
    assert any("need the current value" in e for e in rep.errors)


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("DB_PW", "secret")
    log = []

    class Cur:
        description = None

        def execute(self, sql, params=None):
            log.append(("execute", sql, params))

        def executemany(self, sql, data):
            log.append(("executemany", sql, data))

        def close(self):
            pass

    class Conn:
        def cursor(self):
            return Cur()

        def commit(self):
            log.append(("commit",))

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(
        sqldb, "driver", lambda kind: SimpleNamespace(connect=lambda *a, **k: Conn(), Error=OSError)
    )
    return log


async def test_a_database_destination_writes_only_what_the_guards_allow(
    db, store, client, work, tmp_path
):
    job = """
job: price-db
sources:
  prices: {type: csv, path: prices.csv, types: {price: real, cost: real}}
destinations:
  - type: postgres
    host: pg.contoso.com
    user: etl
    password: env:DB_PW
    from: prices
    table: public.prices
    columns: {sku: sku, price: price}
    guards:
      - {field: price, min: 0, max: 100, on_fail: skip}
      - {field: price, decimals: 1, on_fail: clamp}
"""
    rep = await go(job, store, client, work, tmp_path)
    assert rep.status == "ok", rep.errors
    many = [x for x in db if x[0] == "executemany"]
    assert [list(r) for r in many[0][2]] == [["P1", 12.3], ["P4", 8.0]]
    d = rep.destinations[0]
    assert d.written == 2 and d.held_by_guard == 2 and d.reconciled is True
