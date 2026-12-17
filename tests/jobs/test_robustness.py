"""Failure modes of a job run: concurrent runs, partial files, cancellation while a file is
read, a token or service outage mid-run, and malformed input files."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import respx
from relfixtures import FakeServer, job_yaml, metadata

from d365tool.jobs import control as control_mod
from d365tool.jobs import load_job
from d365tool.jobs.control import StoreRunControl
from d365tool.jobs.execution import RunState
from d365tool.jobs.runner import JobRefused, RunOptions, _in_thread, run_job
from d365tool.oscompat import FileLock
from d365tool.store import Store

N = 120
# Batches that fail for want of the service are not tried again later.
NO_OUTAGE_WAIT = "resilience:\n  outage_wait: 0\n"


@pytest.fixture(autouse=True)
def fast_polls(monkeypatch):
    monkeypatch.setattr(control_mod, "POLL_S", 0.0)
    monkeypatch.setattr(control_mod, "PAUSED_POLL_S", 0.01)


@pytest.fixture
def server():
    fake = FakeServer(N)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        fake.install(router)
        yield fake


def go(job, store, client, profile, tmp_path, **kw):
    opts = RunOptions(
        base_dir=tmp_path,
        log_root=tmp_path / "logs",
        dry_run=kw.pop("dry_run", False),
        vars=kw.pop("vars", {}),
    )
    return run_job(
        job,
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=opts,
        metadata=kw.pop("meta", None) or metadata(),
        **kw,
    )


async def wait_state(store: Store, run_id: int, state: RunState, timeout: float = 5) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        row = store.control_get(run_id)
        if row and row["state"] == state.value:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"run {run_id} never got to {state}")


def no_temp_files(folder: Path) -> list[str]:
    return [p.name for p in folder.rglob("*") if ".part" in p.name]


# one run of a job at a time


async def test_a_second_run_of_a_running_job_is_refused(store, client, profile, tmp_path, server):
    job = load_job(job_yaml())
    ctl = StoreRunControl.start(store, "job", "contoso-contacts")
    other = StoreRunControl.attach(Store(store.path), ctl.run_id)
    server.before_read = lambda page: other.command("pause") if page == 2 else None
    first = asyncio.create_task(go(job, store, client, profile, tmp_path, control=ctl))
    await wait_state(store, ctl.run_id, RunState.PAUSED)

    with pytest.raises(JobRefused, match=r"already running .* as run \d+ \(pid \d+"):
        await go(job, Store(store.path), client, profile, tmp_path)
    server.before_read = None
    # A dry run writes nothing, so it may run alongside.
    plan = await go(job, Store(store.path), client, profile, tmp_path / "dry", dry_run=True)
    assert plan.status == "planned"

    other.command("resume")
    rep = await asyncio.wait_for(first, 10)
    assert rep.status == "ok", rep.errors
    assert len(server.contacts) == N
    # Released when the run ends.
    again = await go(job, store, client, profile, tmp_path / "again")
    assert again.status == "ok", again.errors


async def test_the_lock_goes_with_a_crashed_run(store, client, profile, tmp_path, server):
    class Crash(BaseException):
        pass

    def die(n: int) -> None:
        raise Crash("power cut")

    server.after_create = die
    job = load_job(job_yaml())
    with pytest.raises(Crash):
        await go(job, store, client, profile, tmp_path)
    server.after_create = None
    run_id = store.list_runs_of_kind("job")[0]["id"]
    rep = await go(job, store, client, profile, tmp_path, resume_from=run_id)
    assert rep.status == "ok", rep.errors


def test_file_lock_is_released_when_the_holder_process_dies(tmp_path):
    path = tmp_path / "locks" / "x.lock"
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from d365tool.oscompat import FileLock\n"
        f"assert FileLock(Path({str(path)!r})).acquire('held by child')\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "held"
        lock = FileLock(path)
        assert not lock.acquire("me")
        assert lock.note() == "held by child"
    finally:
        child.kill()
        child.wait()
        if child.stdout:
            child.stdout.close()
    assert lock.acquire("me")
    lock.release()
    assert not path.exists()


def test_file_lock_in_one_process_excludes_a_second_holder(tmp_path):
    a, b = FileLock(tmp_path / "j.lock"), FileLock(tmp_path / "j.lock")
    assert a.acquire("a")
    assert not b.acquire("b")
    a.release()
    assert b.acquire("b")
    b.release()


# partial files


CSV_JOB = """
job: files
sources:
  people: {type: csv, path: people.csv}
destinations:
- type: csv
  from: people
  path: out/people.csv
  mode: MODE
"""


def write_people(tmp_path: Path, n: int) -> None:
    lines = ["id,name"] + [f"{i},Contoso {i}" for i in range(n)]
    (tmp_path / "people.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize("mode", ["overwrite", "append"])
async def test_a_failed_file_write_leaves_the_earlier_file_whole(
    store, client, profile, tmp_path, monkeypatch, mode
):
    """The destination fails after its first batch: the file keeps what it held before the
    run (not a truncated or half-appended file), and no temporary file is left."""
    from d365tool.jobs import runner as runner_mod

    out = tmp_path / "out" / "people.csv"
    out.parent.mkdir()
    out.write_text("id,name\nold,row\n", encoding="utf-8")
    before = out.read_bytes()
    write_people(tmp_path, 50)
    real = runner_mod.JobRunner._rows_of

    def rows_of(self, *a, **kw):
        for n, batch in enumerate(real(self, *a, **kw)):
            if n == 1:
                raise OSError("disk full")
            yield batch

    monkeypatch.setattr(runner_mod.JobRunner, "_rows_of", rows_of)
    job = load_job(CSV_JOB.replace("MODE", mode))
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", chunk_rows=10)
    rep = await run_job(
        job, profile_name="dev", profile=profile, store=store, client=client, options=opts
    )
    assert rep.status == "failed" and "disk full" in rep.errors[0]
    assert out.read_bytes() == before
    assert no_temp_files(tmp_path) == []


async def test_a_killed_append_leaves_the_file_as_it_was(store, client, profile, tmp_path):
    """A process killed mid-append (a BaseException nothing handles) leaves the earlier file
    whole; the next run appends everything once."""
    from d365tool.jobs import runner as runner_mod

    class Kill(BaseException):
        pass

    out = tmp_path / "out" / "people.csv"
    out.parent.mkdir()
    out.write_text("id,name\nold,row\n", encoding="utf-8")
    write_people(tmp_path, 30)
    real = runner_mod.JobRunner._rows_of
    calls = {"n": 0}

    def rows_of(self, *a, **kw):
        for batch in real(self, *a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise Kill
            yield batch

    job = load_job(CSV_JOB.replace("MODE", "append"))
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", chunk_rows=10)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(runner_mod.JobRunner, "_rows_of", rows_of)
        with pytest.raises(Kill):
            await run_job(
                job, profile_name="dev", profile=profile, store=store, client=client, options=opts
            )
    assert out.read_text(encoding="utf-8") == "id,name\nold,row\n"
    rep = await run_job(
        job, profile_name="dev", profile=profile, store=store, client=client, options=opts
    )
    assert rep.status == "ok", rep.errors
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[:2] == ["id,name", "old,row"] and len(lines) == 32
    assert no_temp_files(tmp_path) == []


async def test_run_outputs_are_written_whole(store, client, profile, tmp_path, monkeypatch):
    """report.json is replaced in one step: a failure while writing it keeps the old one."""
    from d365tool import oscompat

    write_people(tmp_path, 3)
    job = load_job(CSV_JOB.replace("MODE", "overwrite"))
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs")
    rep = await run_job(
        job, profile_name="dev", profile=profile, store=store, client=client, options=opts
    )
    report = Path(rep.log_dir) / "report.json"
    assert report.exists() and no_temp_files(Path(rep.log_dir)) == []
    old = report.read_bytes()

    def fail(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(oscompat, "replace_file", fail)
    with pytest.raises(OSError):
        oscompat.atomic_write_text(report, "{")
    assert report.read_bytes() == old and no_temp_files(Path(rep.log_dir)) == []


def test_atomic_output_keeps_the_target_on_error(tmp_path):
    from d365tool.oscompat import atomic_output

    target = tmp_path / "a.xlsx"
    target.write_bytes(b"old")
    with pytest.raises(RuntimeError), atomic_output(target, copy_existing=True) as tmp:
        assert tmp.suffix == ".xlsx" and tmp.read_bytes() == b"old"
        tmp.write_bytes(b"old+new, half written")
        raise RuntimeError("boom")
    assert target.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["a.xlsx"]
    with atomic_output(target) as tmp:
        tmp.write_bytes(b"new")
    assert target.read_bytes() == b"new"


# a file source cancelled while a batch is being read


async def test_cancelled_file_read_closes_the_reader_and_stays_a_cancellation():
    started, release, closed = threading.Event(), threading.Event(), threading.Event()

    def gen():
        try:
            yield 1
            started.set()
            release.wait(5)
            yield 2
        finally:
            closed.set()

    async def consume():
        async for _ in _in_thread(gen()):
            pass

    task = asyncio.create_task(consume())
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()


# token and service failures


async def test_a_token_failure_mid_run_stops_clearly_and_resumes(store, profile, tmp_path, server):
    from d365tool.client import DataverseClient

    class Tokens:
        broken = False
        calls = 0

        async def get_token(self) -> str:
            self.calls += 1
            if self.broken:
                raise RuntimeError("AADSTS700082: the refresh token has expired")
            return "tok"

        def invalidate(self) -> None:
            pass

        async def close(self) -> None:
            pass

    async def no_sleep(s: float) -> None:
        pass

    tokens = Tokens()
    client = DataverseClient(profile, token_provider=tokens, sleep=no_sleep, http2=False)

    def expire(page: int) -> None:
        if page == 3:
            tokens.broken = True

    server.before_read = expire
    job = load_job(job_yaml())
    try:
        rep = await go(job, store, client, profile, tmp_path)
        assert rep.status == "failed"
        assert "could not get an access token" in rep.errors[0]
        assert "refresh token has expired" in rep.errors[0]
        assert "resume" in rep.errors[0]
        assert len(server.contacts) == 0

        tokens.broken = False
        server.before_read = None
        reads = list(server.reads)
        again = await go(job, store, client, profile, tmp_path, resume_from=rep.run_id)
        assert again.status == "ok", again.errors
        assert len(server.contacts) == N
        assert server.reads[len(reads) :] == [4, 5], "the source continues after page 3"
    finally:
        await client.aclose()


async def test_transport_errors_mid_paging_resume_from_the_last_page(
    store, client, profile, tmp_path, server
):
    """A connection that keeps dropping on page 4 outlasts the retries; the resumed run
    reads on from page 4 (the cookie of page 3), not from the start, and writes each row
    once."""
    down = {"on": True}

    def drop(page: int) -> None:
        if page == 4 and down["on"]:
            raise httpx.ConnectError("connection reset")

    server.before_read = drop
    job = load_job(job_yaml())
    rep = await go(job, store, client, profile, tmp_path)
    assert rep.status == "failed" and "TransportError" in rep.errors[0]
    down["on"] = False
    first = list(server.reads)
    again = await go(job, store, client, profile, tmp_path, resume_from=rep.run_id)
    assert again.status == "ok", again.errors
    assert server.reads[len(first) :] == [4, 5]
    assert len(server.contacts) == N and server.duplicate_replies == 0


async def test_a_service_outage_stops_the_load_and_resume_finishes_it(
    store, client, profile, tmp_path, server
):
    """Every create answered 503 (past the client's retries, and with no outage wait): the
    load stops after a few batches with a clear message instead of failing every row, and is
    resumable."""
    outage = {"on": True}

    def unavailable(n: int):
        if outage["on"] and n > 2:
            return httpx.Response(503, json={"error": {"code": "", "message": "unavailable"}})
        return None

    server.before_create = unavailable
    job = load_job(job_yaml() + NO_OUTAGE_WAIT)
    rep = await go(job, store, client, profile, tmp_path)
    assert rep.status == "failed"
    assert "Dataverse could not be used (HTTP 503" in rep.errors[0]
    assert "resume" in rep.errors[0]
    assert len(server.contacts) == 20
    # The client retried each request, then three batches in a row failed and it stopped.
    assert server.create_calls == 2 + 3 * 6

    outage["on"] = False
    again = await go(job, store, client, profile, tmp_path, resume_from=rep.run_id)
    assert again.status == "ok", again.errors
    assert len(server.contacts) == N and server.no_id_creates == 0
    d = again.destinations[0]
    assert d.failed == 0 and d.reconciled is True


async def test_one_batch_lost_to_an_outage_is_recorded_and_the_load_goes_on(
    store, client, profile, tmp_path, server
):
    def blip(n: int):
        if 3 <= n <= 8:  # every attempt of the third batch
            return httpx.Response(503, json={"error": {"code": "", "message": "unavailable"}})
        return None

    server.before_create = blip
    job = load_job(job_yaml(extra_dest="  errors: {mode: redirect}") + NO_OUTAGE_WAIT)
    rep = await go(job, store, client, profile, tmp_path)
    assert rep.status == "completed_with_errors", rep.errors
    d = rep.destinations[0]
    assert d.failed == 10 and len(server.contacts) == N - 10
    assert d.reconciled is True


async def test_losing_the_token_while_writing_stops_at_once(store, profile, tmp_path, server):
    from d365tool.client import DataverseClient

    class Tokens:
        broken = False

        async def get_token(self) -> str:
            if self.broken:
                raise RuntimeError("the refresh token has expired")
            return "tok"

        def invalidate(self) -> None:
            pass

        async def close(self) -> None:
            pass

    async def no_sleep(s: float) -> None:
        pass

    tokens = Tokens()
    client = DataverseClient(profile, token_provider=tokens, sleep=no_sleep, http2=False)

    def expire(n: int) -> None:
        if n == 2:
            tokens.broken = True

    server.after_create = expire
    try:
        rep = await go(load_job(job_yaml()), store, client, profile, tmp_path)
        assert rep.status == "failed"
        assert "no access token" in rep.errors[0]
        assert server.create_calls == 2 and len(server.contacts) == 20
        tokens.broken = False
        server.after_create = None
        again = await go(
            load_job(job_yaml()), store, client, profile, tmp_path, resume_from=rep.run_id
        )
        assert again.status == "ok", again.errors
        assert len(server.contacts) == N
    finally:
        await client.aclose()


# malformed input files


def file_job(src: str) -> str:
    return f"""
job: input
sources:
  a: {src}
destinations:
- type: csv
  from: a
  path: out.csv
"""


async def run_file(store, client, profile, tmp_path, src: str, name: str, data: bytes):
    (tmp_path / name).write_bytes(data)
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs")
    return await run_job(
        load_job(file_job(src)),
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
        options=opts,
    )


CSV = "{type: csv, path: a.csv}"


async def test_ragged_rows_are_reported(store, client, profile, tmp_path):
    rep = await run_file(store, client, profile, tmp_path, CSV, "a.csv", b"x,y\n1,2\n3,4,5\n6\n")
    assert rep.status == "ok"
    assert any(
        "1 row(s) have more values than the 2 columns" in w and "line 3" in w for w in rep.warnings
    )
    out = (tmp_path / "out.csv").read_text(encoding="utf-8-sig").splitlines()
    assert out == ["x,y", "1,2", "3,4", "6,"]


@pytest.mark.parametrize("codec", ["utf-16", "utf-16-be", "utf-32"])
async def test_utf16_and_utf32_files_with_a_bom_are_read(store, client, profile, tmp_path, codec):
    text = "name,city\nZoë,Århus\n"
    data = ("﻿" + text).encode(codec) if codec.endswith("-be") else text.encode(codec)
    rep = await run_file(store, client, profile, tmp_path, CSV, "a.csv", data)
    assert rep.status == "ok", rep.errors
    out = (tmp_path / "out.csv").read_text(encoding="utf-8-sig")
    assert out.splitlines() == ["name,city", "Zoë,Århus"]


async def test_an_unclosed_quote_names_the_line(store, client, profile, tmp_path):
    data = b'x,y\n1,"a\nb"\n2,"never closed\n3,4\n5,6\n'
    rep = await run_file(store, client, profile, tmp_path, CSV, "a.csv", data)
    assert rep.status == "failed"
    assert "a.csv: line 4: a quoted value is never closed" in rep.errors[0]


async def test_embedded_newlines_and_large_fields_are_read(store, client, profile, tmp_path):
    big = "z" * 300_000
    data = f'x,y\n1,"line one\nline two"\n2,"{big}"\n'.encode()
    rep = await run_file(store, client, profile, tmp_path, CSV, "a.csv", data)
    assert rep.status == "ok", rep.errors
    assert rep.sources["a"]["rows"] == 2


async def test_bad_bytes_name_the_line(store, client, profile, tmp_path):
    data = b"x,y\n" + b"1,ok\n" * 3 + b"2,\xff\xfe\x80\n"
    rep = await run_file(store, client, profile, tmp_path, CSV, "a.csv", data)
    assert rep.status == "failed"
    assert "a.csv" in rep.errors[0] and "not valid utf-8" in rep.errors[0]
    assert "set `encoding:`" in rep.errors[0]


async def test_csv_errors_name_the_file_and_line(store, client, profile, tmp_path, monkeypatch):
    import csv

    from d365tool.jobs import files

    monkeypatch.setattr(files, "FIELD_LIMIT", 1000)
    old = csv.field_size_limit(1000)
    try:
        data = b"x,y\n1,2\n3," + b"q" * 2000 + b"\n"
        rep = await run_file(store, client, profile, tmp_path, CSV, "a.csv", data)
    finally:
        csv.field_size_limit(old)
    assert rep.status == "failed"
    assert "a.csv: line 3: field larger than field limit" in rep.errors[0]


async def test_a_file_that_is_not_excel_names_the_file(store, client, profile, tmp_path):
    src = "{type: xlsx, path: a.xlsx}"
    rep = await run_file(store, client, profile, tmp_path, src, "a.xlsx", b"not a workbook")
    assert rep.status == "failed"
    assert "a.xlsx: not a readable Excel workbook" in rep.errors[0]


async def test_excel_merged_cells_empty_sheets_and_duplicate_headers(
    store, client, profile, tmp_path
):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    ws.append(["name", "region"])
    ws.append(["Contoso", "North"])
    ws.append(["Fabrikam", None])
    ws.merge_cells("B2:B3")
    wb.create_sheet("Empty")
    dup = wb.create_sheet("Dup")
    dup.append(["id", "ID"])
    dup.append([1, 2])
    wb.save(tmp_path / "book.xlsx")
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs")

    async def run(sheet: str):
        src = f"{{type: xlsx, path: book.xlsx, sheet: {sheet}}}"
        return await run_job(
            load_job(file_job(src)),
            profile_name="dev",
            profile=profile,
            store=store,
            client=client,
            options=opts,
        )

    rep = await run("Data")
    assert rep.status == "ok" and rep.sources["a"]["rows"] == 2
    out = (tmp_path / "out.csv").read_text(encoding="utf-8-sig").splitlines()
    assert out == ["name,region", "Contoso,North", "Fabrikam,"]
    rep = await run("Empty")
    assert rep.status == "ok" and rep.sources["a"]["rows"] == 0
    rep = await run("Dup")
    assert rep.status == "failed"
    assert "sheet 'Dup' row 1: duplicate column names" in rep.errors[0]


@pytest.mark.parametrize(
    ("src", "name", "data", "expect"),
    [
        ("{type: json, path: a.json}", "a.json", b'[{"x": 1}, {"x": 2}, {"x": ', "a.json"),
        ("{type: json, path: a.json, lines: true}", "a.json", b'{"x": 1}\n{"x": \n', "a.json"),
        ("{type: xml, path: a.xml}", "a.xml", b"<r><i><x>1</x></i><i><x>2</x></r>", "a.xml"),
    ],
)
async def test_invalid_json_and_xml_mid_file_fail_naming_the_file(
    store, client, profile, tmp_path, src, name, data, expect
):
    rep = await run_file(store, client, profile, tmp_path, src, name, data)
    assert rep.status == "failed"
    assert expect in rep.errors[0] and "Traceback" not in rep.errors[0]


def test_wrong_types_in_a_job_file_are_named(tmp_path):
    from typer.testing import CliRunner

    from d365tool.cli import app

    job = tmp_path / "bad.yaml"
    job.write_text(
        "job: bad\nsources:\n  a: {type: csv, path: a.csv, skip_rows: lots}\n"
        "destinations:\n- {type: csv, from: a, path: out.csv}\n",
        encoding="utf-8",
    )
    r = CliRunner().invoke(app, ["validate", str(job)])
    assert r.exit_code != 0
    assert "bad.yaml" in r.output and "skip_rows" in r.output
    assert "Traceback" not in r.output


def test_workers_can_find_the_package():
    # The other tests spawn `python -I -m ...`; make sure that works here.
    r = subprocess.run(
        [sys.executable, "-I", "-c", "import d365tool"], capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr
    assert os.path.exists(sys.executable)


async def test_every_connection_is_closed_when_one_fails_to(store, client, profile, tmp_path):
    from d365tool.jobs.runner import Conn, JobRunner

    closed: list[str] = []

    class Client:
        def __init__(self, name: str, fail: bool):
            self.name, self.fail = name, fail

        async def aclose(self) -> None:
            closed.append(self.name)
            if self.fail:
                raise OSError("connection reset")

    class FakeStore:
        def __init__(self, name: str):
            self.name = name

        def close(self) -> None:
            closed.append(f"store {self.name}")

    runner = JobRunner(
        load_job(CSV_JOB.replace("MODE", "overwrite")),
        profile_name="dev",
        profile=profile,
        store=store,
        client=client,
    )
    for name, fail in (("a", True), ("b", False)):
        runner._conns[name] = Conn(
            name, profile, Client(name, fail), FakeStore(name), None, None, owned=True
        )
    with pytest.raises(OSError, match="connection reset"):
        await runner._close_conns()
    assert closed == ["a", "store a", "b", "store b"]
