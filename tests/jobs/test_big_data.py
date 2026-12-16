"""Volume: 200,000 rows from a paged Dataverse source, and 300,000 rows from a CSV file,
through a SQL step into file and Dataverse destinations, with memory bounded by the batch
and chunk sizes rather than the row count."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import tracemalloc
import uuid

import httpx
import pytest
import respx
from relfixtures import FakeServer, job_yaml, metadata

from d365tool.jobs import load_job
from d365tool.jobs.runner import RunOptions, run_job

PEAK_LIMIT_MB = 80


class LeanServer(FakeServer):
    """Keeps only the 128-bit ids it created, and makes respx forget the calls it records,
    so the fake itself stays small."""

    def __init__(self, n: int):
        super().__init__(n, page=5000)
        self.ids: set[int] = set()
        self.router: respx.MockRouter | None = None

    def install(self, router: respx.MockRouter) -> None:
        self.router = router
        super().install(router)

    def read(self, request: httpx.Request) -> httpx.Response:
        assert self.router is not None
        self.router.reset()
        return super().read(request)

    def create(self, request: httpx.Request) -> httpx.Response:
        assert self.router is not None
        self.router.reset()
        self.create_calls += 1
        targets = json.loads(request.content)["Targets"]
        out = []
        for t in targets:
            rid = t.get("contactid") or str(uuid.uuid4())
            key = uuid.UUID(rid).int
            assert key not in self.ids, "duplicate create"
            self.ids.add(key)
            out.append(rid)
        return httpx.Response(200, json={"Ids": out})


async def volume_run(store, client, profile, tmp_path, rows: int) -> float:
    server = LeanServer(rows)
    job = load_job(job_yaml(batch=1000, concurrency=4))
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", chunk_rows=10_000)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        server.install(router)
        tracemalloc.start()
        t0 = time.perf_counter()
        try:
            rep = await run_job(
                job,
                profile_name="dev",
                profile=profile,
                store=store,
                client=client,
                options=opts,
                metadata=metadata(),
            )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        seconds = time.perf_counter() - t0
    assert rep.status == "ok", rep.errors
    assert rep.sources["accounts"]["rows"] == rows
    assert rep.steps["people"] == rows
    d = rep.destinations[0]
    assert d.written == rows and d.reconciled is True
    assert len(server.ids) == rows and server.create_calls == rows // 1000
    assert d.chunks == -(-rows // 10_000)
    peak_mb = peak / 2**20
    print(f"\n{rows} rows in {seconds:.1f}s, peak traced memory {peak_mb:.1f} MB")
    return peak_mb


async def test_20k_rows_with_bounded_memory(store, client, profile, tmp_path):
    assert await volume_run(store, client, profile, tmp_path, 20_000) < PEAK_LIMIT_MB


@pytest.mark.slow
async def test_200k_rows_with_bounded_memory(store, client, profile, tmp_path):
    """Ten times the rows of the test above, with the same memory ceiling."""
    rows = int(os.environ.get("D365TOOL_BIG_ROWS", "200000"))
    assert await volume_run(store, client, profile, tmp_path, rows) < PEAK_LIMIT_MB


class SqliteIdServer(LeanServer):
    """Keeps the created ids in SQLite (outside the traced Python heap), so the fake's own
    bookkeeping doesn't grow the measured peak with the row count."""

    def __init__(self) -> None:
        super().__init__(0)
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE ids (id BLOB PRIMARY KEY)")
        self.created = 0

    def create(self, request: httpx.Request) -> httpx.Response:
        assert self.router is not None
        self.router.reset()
        self.create_calls += 1
        out = []
        for t in json.loads(request.content)["Targets"]:
            rid = t.get("contactid") or str(uuid.uuid4())
            try:
                self.db.execute("INSERT INTO ids VALUES (?)", (uuid.UUID(rid).bytes,))
            except sqlite3.IntegrityError:
                raise AssertionError("duplicate create") from None
            out.append(rid)
        self.created += len(out)
        return httpx.Response(200, json={"Ids": out})


FILE_JOB = """
job: file-volume
sources:
  people: {type: csv, path: people.csv}
steps:
- name: shaped
  sql: SELECT name AS lastname, lower(email) AS email FROM people
destinations:
- type: csv
  from: shaped
  path: out/shaped.csv
- name: load
  entity: contact
  from: shaped
  action: create
  columns:
    lastname: lastname
    emailaddress1: email
  options:
    batch_size: 1000
    concurrency: 4
"""


async def file_volume_run(store, client, profile, tmp_path, rows: int) -> float:
    """CSV -> SQL step -> CSV file and Dataverse create; returns peak traced MB."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    with (tmp_path / "people.csv").open("w", encoding="utf-8") as fh:
        fh.write("id,name,email\n")
        for i in range(rows):
            fh.write(f"{i},Contoso {i:06d},Person{i}@Contoso.com\n")
    server = SqliteIdServer()
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", chunk_rows=10_000)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        server.install(router)
        tracemalloc.start()
        t0 = time.perf_counter()
        try:
            rep = await run_job(
                load_job(FILE_JOB),
                profile_name="dev",
                profile=profile,
                store=store,
                client=client,
                options=opts,
                metadata=metadata(),
            )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        seconds = time.perf_counter() - t0
    assert rep.status == "ok", rep.errors
    assert rep.sources["people"]["rows"] == rows
    out, load = rep.destinations
    assert out.written == rows and out.reconciled is True
    assert load.written == rows and load.reconciled is True
    assert server.created == rows
    with (tmp_path / "out" / "shaped.csv").open(encoding="utf-8-sig") as fh:
        assert sum(1 for _ in fh) == rows + 1
    peak_mb = peak / 2**20
    print(f"\n{rows} file rows in {seconds:.1f}s, peak traced memory {peak_mb:.1f} MB")
    return peak_mb


async def test_30k_file_rows_with_bounded_memory(store, client, profile, tmp_path):
    assert await file_volume_run(store, client, profile, tmp_path, 30_000) < PEAK_LIMIT_MB


@pytest.mark.slow
async def test_300k_file_rows_use_no_more_memory_than_30k(store, client, profile, tmp_path):
    """Ten times the rows of a CSV source -> file and Dataverse destinations: the peak
    stays at the level of the 30k run (bounded by the batch / chunk size)."""
    small = await file_volume_run(store, client, profile, tmp_path / "small", 30_000)
    big = await file_volume_run(store, client, profile, tmp_path / "big", 300_000)
    assert big < PEAK_LIMIT_MB
    assert big < small * 1.15 + 2, f"peak grew with the row count: {small:.1f} -> {big:.1f} MB"


TRANSFORM_JOB = """
job: transform-volume
sources:
  people: {type: csv, path: people.csv}
steps:
- name: shaped
  transform:
    type: derived_column
    input: people
    columns:
      email: LOWER(email)
      label: "[name] + ' / ' + city"
- name: by_city
  transform:
    type: conditional_split
    input: shaped
    outputs:
    - {name: north, condition: "city == 'North'"}
    default_output: other
destinations:
- {type: csv, from: shaped, path: out/shaped.csv}
- {type: parquet, from: by_city.north, path: out/north.parquet}
"""


@pytest.mark.parametrize("rows", [30_000, pytest.param(300_000, marks=pytest.mark.slow)])
async def test_rows_through_a_transform_to_files_with_bounded_memory(
    store, client, profile, tmp_path, rows
):
    """CSV rows through transforms into CSV and Parquet files: the peak stays far below
    what holding the rows would take (a row dict is ~0.5 KB here: ~150 MB for 300,000),
    and at 300,000 rows (`-m slow`) at the level of 30,000."""
    with (tmp_path / "people.csv").open("w", encoding="utf-8") as fh:
        fh.write("id,name,email,city\n")
        for i in range(rows):
            fh.write(f"{i},Contoso {i:06d},Person{i}@Contoso.com,{('North', 'South')[i % 2]}\n")
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", chunk_rows=10_000)
    tracemalloc.start()
    try:
        rep = await run_job(
            load_job(TRANSFORM_JOB),
            profile_name="dev",
            profile=profile,
            store=store,
            client=client,
            options=opts,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert rep.status == "ok", rep.errors
    assert rep.sources["people"]["rows"] == rows
    shaped, north = rep.destinations
    assert shaped.written == rows and north.written == rows // 2
    with (tmp_path / "out" / "shaped.csv").open(encoding="utf-8-sig") as fh:
        assert next(fh).strip() == "id,name,email,city,label"
        assert sum(1 for _ in fh) == rows
    peak_mb = peak / 2**20
    print(f"\n{rows} rows through transforms, peak traced memory {peak_mb:.1f} MB")
    limit = 40 if rows > 100_000 else 25
    assert peak_mb < limit, f"peak {peak_mb:.1f} MB: rows are being held in memory"
