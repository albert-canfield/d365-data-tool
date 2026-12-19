"""Dry run and review: every dry run writes change files with each record's current values
beside the new ones (before -> after) and one review workbook; a real run on a read-only
environment runs as a dry run."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
import respx
from openpyxl import load_workbook
from reviewfixtures import API, C1, C2, URL, FakeAccounts, account, gid, metadata

from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile
from d365tool.jobs import load_job
from d365tool.jobs import review as review_mod
from d365tool.jobs.flow_runner import FlowOptions, JobResult, load_flow, run_flow
from d365tool.jobs.review import CHANGED_FILL, PREVIEW_FILE, REVIEW_FILE, write_job_review
from d365tool.jobs.runner import RunOptions, read_only_notice, run_job
from d365tool.write import compare as compare_mod
from d365tool.write.changes import DataverseChanges
from d365tool.write.compare import (
    CompareError,
    CurrentValues,
    column_attrs,
    compare_values,
    values_same,
)

UPDATE_JOB = """\
job: contoso-accounts
profile: dev
sources:
  input:
    type: csv
    path: ./accounts.csv
destinations:
- name: fix_accounts
  entity: account
  from: input
  action: update
  match: {primary_key: accountid}
  columns:
    accountid: id
    name: name
    revenue: revenue
    industrycode: industry
    primarycontactid: contact
"""


class Tokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


def make_client(allow_writes: bool = True) -> DataverseClient:
    async def sleep(s: float) -> None:
        pass

    prof = Profile(url=URL, auth=AuthMode.AZCLI, allow_writes=allow_writes)
    return DataverseClient(prof, token_provider=Tokens(), sleep=sleep, http2=False)


def write_csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(rows)


def read_csv(path: str | Path) -> list[dict[str, str]]:
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


@pytest.fixture
def fake():
    records = [
        account(1, name="Contoso", revenue=100.0),
        account(2, name="Fabrikam", revenue=250.5),
        account(3, name="Northwind", industrycode=1),
    ]
    dv = FakeAccounts(records)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        dv.install(router)
        yield dv


@pytest.fixture
def work(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    write_csv(
        d / "accounts.csv",
        [
            ["id", "name", "revenue", "industry", "contact"],
            # Nothing differs once converted: money rounds to 100.00, the choice is 1.
            [gid(1), "Contoso", "100.004", "1", C1],
            # The name changes; revenue is the same number written differently.
            [gid(2), "Fabrikam Ltd", "250.50", "1", C1],
            # The choice and the lookup change.
            [gid(3), "Northwind", "100", "2", C2],
            # No such record.
            [gid(9), "Gone", "1", "1", C1],
        ],
    )
    return d


async def run(job, work, tmp_path, *, client=None, **kw):
    client = client or make_client()
    store_path = tmp_path / "store.sqlite"
    from d365tool.store import Store

    store = Store(store_path)
    try:
        return await run_job(
            job,
            profile_name="dev",
            profile=client.profile,
            store=store,
            client=client,
            options=RunOptions(base_dir=work, log_root=tmp_path / "logs", **kw),
            metadata=metadata(),
        )
    finally:
        store.close()
        await client.aclose()


def dest(rep, name="fix_accounts"):
    return next(d for d in rep.destinations if d.label == name)


# before -> after in a dry run


async def test_a_dry_run_sets_current_values_beside_the_new_ones(fake, work, tmp_path):
    rep = await run(load_job(UPDATE_JOB), work, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert fake.writes == []
    d = dest(rep)
    assert d.compared and d.changed_rows == 3 and d.unchanged_rows == 1
    assert d.compare_seconds is not None
    path = Path(d.change_file)
    assert path.name == "contoso-accounts - fix_accounts (dry run).csv"
    rows = read_csv(path)
    head = list(rows[0])
    assert head[:3] == ["action", "table", "accountid"]
    assert head[3:7] == ["name (was)", "name", "revenue (was)", "revenue"]
    assert head[-2:] == ["changed", "note"]
    by_id = {r["accountid"]: r for r in rows}
    same = by_id[gid(1)]
    assert same["changed"] == "" and same["note"] == "unchanged"
    assert same["revenue (was)"] == "100.0" and same["revenue"] == "100.004"
    assert same["industrycode (was)"] == "1 (Accounting)"
    assert same["primarycontactid (was)"] == f"contacts({C1}) (Avery Howard)"
    assert same["primarycontactid"] == f"contacts({C1})"
    renamed = by_id[gid(2)]
    assert renamed["changed"] == "name"
    assert (renamed["name (was)"], renamed["name"]) == ("Fabrikam", "Fabrikam Ltd")
    other = by_id[gid(3)]
    assert other["changed"] == "industrycode, primarycontactid"
    gone = by_id[gid(9)]
    assert gone["note"] == "record not found" and gone["name (was)"] == ""
    log = (Path(rep.log_dir) / "run.log").read_text("utf-8")
    assert "compared with the current records in" in log and "(1 read request)" in log


async def test_every_dry_run_writes_change_files_and_a_review_without_change_files(
    fake, work, tmp_path
):
    job = load_job(UPDATE_JOB)
    assert job.change_files is False
    rep = await run(job, work, tmp_path, dry_run=True)
    assert rep.change_files and Path(rep.change_files[0]).exists()
    assert rep.review_file == str(Path(rep.log_dir) / REVIEW_FILE)
    assert Path(rep.review_file).exists() and (Path(rep.log_dir) / PREVIEW_FILE).exists()
    copy = work / "output" / "changes" / "contoso-accounts - review (dry run).xlsx"
    assert rep.review_copy == str(copy) and copy.exists()


async def test_compare_false_skips_the_reads(fake, work, tmp_path):
    job = load_job(UPDATE_JOB + "compare: false\n")
    rep = await run(job, work, tmp_path, dry_run=True)
    assert fake.reads == []
    d = dest(rep)
    assert not d.compared and d.change_file
    head = list(read_csv(d.change_file)[0])
    assert "name (was)" not in head and "changed" not in head


async def test_a_failed_read_leaves_the_new_values(work, tmp_path):
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        router.get(API + "accounts").respond(400, json={"error": {"message": "bad fetch"}})
        rep = await run(load_job(UPDATE_JOB), work, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    d = dest(rep)
    assert not d.compared
    assert any("could not read the current values" in w for w in d.warnings)
    rows = read_csv(d.change_file)
    assert rows[0]["name"] == "Contoso" and rows[0]["name (was)"] == ""


async def test_upsert_by_alternate_key_reads_by_that_key(fake, work, tmp_path):
    write_csv(
        work / "keys.csv",
        [["number", "name"], ["AC0001", "Contoso"], ["AC0002", "Fabrikam Two"], ["AC0077", "New"]],
    )
    job = load_job(
        UPDATE_JOB.replace("./accounts.csv", "./keys.csv")
        .replace("action: update", "action: upsert")
        .replace("match: {primary_key: accountid}", "match: {alternate_key: [accountnumber]}")
        .split("  columns:")[0]
        + "  columns:\n    accountnumber: number\n    name: name\n"
    )
    rep = await run(job, work, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert fake.reads == [["AC0001", "AC0002", "AC0077"]]
    rows = {r["accountnumber"]: r for r in read_csv(dest(rep).change_file)}
    assert rows["AC0001"]["note"].startswith("unchanged")
    assert rows["AC0002"]["changed"] == "name" and rows["AC0002"]["name (was)"] == "Fabrikam"
    assert "new record" in rows["AC0077"]["note"]
    # Found by its key: the change file shows the record's id, not a placeholder.
    assert rows["AC0001"]["accountid"] == gid(1)


# compare and change rows


def test_values_compare_as_the_write_sends_them():
    meta = metadata().get_entity("account")
    money, choice = meta.attribute("revenue"), meta.attribute("industrycode")
    assert values_same(money, 100.004, 100.0)
    assert values_same(money, "100.005", 100.01)
    assert not values_same(money, 100.01, 100.0)
    # The current value shows more places: compared at those.
    assert not values_same(money, 1.2346, 1.2345)
    assert values_same(choice, 1, 1) and not values_same(choice, 2, 1)
    name = meta.attribute("name")
    assert values_same(name, "", None) and not values_same(name, "x", None)
    lookup = meta.attribute("primarycontactid")
    assert values_same(lookup, f"contacts({C1.upper()})", C1)


def changes(tmp_path, **kw):
    meta = metadata().get_entity("account")
    return DataverseChanges(
        tmp_path / "c.csv",
        tmp_path / "c - rejected.csv",
        entity="account",
        primary_id="accountid",
        match_keys=[],
        mapping={"name": "name", "revenue": "revenue"},
        input_columns=["name", "revenue"],
        compare=column_attrs(meta),
        sets={"contact": "contacts"},
        primary_name="name",
        **kw,
    )


def test_change_rows_for_create_update_upsert_and_delete(tmp_path):
    ch = changes(tmp_path)
    rows = [{"name": "New", "revenue": "5"}, {"name": "B"}, {"name": "C"}, {}]
    records = [
        {"row": 1, "op": "create", "body": {"name": "New", "revenue": 5}},
        {"row": 2, "op": "update", "record_id": gid(2), "body": {"name": "B", "revenue": 7}},
        {"row": 3, "op": "upsert", "record_id": gid(3), "body": {"name": "C"}},
        {"row": 4, "op": "delete", "record_id": gid(4), "body": {}},
    ]
    outcome = [
        ("would_create", "00000000-0000-0000-dddd-000000000001", 1, None, None),
        ("would_update", gid(2), 0, None, None),
        ("would_upsert", gid(3), None, None, None),
        ("would_delete", gid(4), None, None, None),
    ]
    current = {
        2: account(2, name="Old B", revenue=7.0),
        3: None,
        4: account(4, name="Doomed", revenue=None),
    }
    ch.add(rows, outcome, records, current)
    assert ch.close() == (4, 0)
    out = read_csv(tmp_path / "c.csv")
    create, update, upsert, delete = out
    assert create["name (was)"] == "" and create["changed"] == "name, revenue"
    assert (update["name (was)"], update["name"], update["changed"]) == ("Old B", "B", "name")
    assert update["revenue (was)"] == "7.0"
    assert upsert["note"] == "new record" and upsert["changed"] == "name"
    assert delete["action"] == "delete" and delete["name (was)"] == "Doomed"
    assert delete["name"] == "" and delete["changed"] == "name"
    assert ch.changed_rows == 4 and ch.unchanged_rows == 0


def test_compare_values_of_a_state_change():
    meta = metadata().get_entity("account")
    cols = column_attrs(meta)
    was, changed = compare_values(cols, {"statecode": 1, "statuscode": 2}, account(1), {})
    assert changed == ["statecode", "statuscode"] and was["statecode"] == 0
    _, changed = compare_values(cols, {"statecode": 0, "statuscode": 1}, account(1), {})
    assert changed == []


# batching of the before-read


async def test_current_values_are_read_in_batches_of_ids():
    meta = metadata().get_entity("account")
    seen: list[str] = []

    async def fetch(entity_set: str, xml: str):
        seen.append(xml)
        return []

    progress: list[tuple[int, int]] = []
    reader = CurrentValues(
        meta,
        [meta.attribute("name")],
        fetch,
        chunk=100,
        concurrency=2,
        on_progress=lambda d, t: progress.append((d, t)),
    )
    records = [{"row": i, "op": "update", "record_id": gid(i)} for i in range(1, 251)]
    records.append({"row": 251, "op": "create", "body": {}})
    got = await reader.read(records)
    assert reader.requests == 3 and reader.largest == 100
    assert len(got) == 250 and set(got.values()) == {None}
    assert all("operator='in'" in x and '<attribute name="name"/>' in x for x in seen)
    assert progress[-1] == (250, 250)


async def test_a_long_url_makes_smaller_batches():
    meta = metadata().get_entity("account")

    async def fetch(entity_set: str, xml: str):
        return []

    reader = CurrentValues(meta, [], fetch, chunk=500, url_budget=6_000)
    await reader.read([{"row": i, "op": "delete", "record_id": gid(i)} for i in range(1, 501)])
    assert reader.requests > 1 and reader.largest < 500


async def test_a_composite_key_reads_with_or_filters():
    meta = metadata().get_entity("account")
    seen: list[str] = []

    async def fetch(entity_set: str, xml: str):
        seen.append(xml)
        return [account(1, accountnumber="A1", name="Contoso")]

    reader = CurrentValues(meta, [], fetch, key_attrs=["accountnumber", "name"])
    got = await reader.read(
        [{"row": 1, "op": "upsert", "key_path": "accounts(accountnumber='A1',name='Contoso')"}]
    )
    assert "<filter type='or'><filter type='and'>" in seen[0]
    assert got[1]["accountid"] == gid(1)


async def test_a_read_error_is_a_compare_error():
    meta = metadata().get_entity("account")

    async def fetch(entity_set: str, xml: str):
        raise RuntimeError("boom")

    reader = CurrentValues(meta, [], fetch)
    with pytest.raises(CompareError):
        await reader.read([{"row": 1, "op": "update", "record_id": gid(1)}])


# big inputs stay streamed


async def test_many_rows_are_compared_a_chunk_at_a_time_and_streamed(work, tmp_path, monkeypatch):
    n = 1_200
    write_csv(
        work / "accounts.csv",
        [["id", "name", "revenue", "industry", "contact"]]
        + [
            [gid(i), f"Account {i}" if i % 2 else f"Renamed {i}", "100", "1", C1]
            for i in range(1, n + 1)
        ],
    )
    dv = FakeAccounts([account(i) for i in range(1, n + 1)])
    sizes: list[int] = []
    real_read = CurrentValues.read

    async def read(self, records):
        sizes.append(len(records))
        return await real_read(self, records)

    monkeypatch.setattr(CurrentValues, "read", read)
    modes: list[bool] = []
    import openpyxl

    real_book = openpyxl.Workbook

    def book(*a, **kw):
        modes.append(bool(kw.get("write_only")))
        return real_book(*a, **kw)

    monkeypatch.setattr(openpyxl, "Workbook", book)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        dv.install(router)
        rep = await run(load_job(UPDATE_JOB), work, tmp_path, dry_run=True, chunk_rows=400)
    assert rep.status == "planned", rep.errors
    # One read per planned chunk, never more than a chunk's records at once.
    assert sizes == [400, 400, 400]
    assert max(len(r) for r in dv.reads) <= compare_mod.READ_CHUNK
    d = dest(rep)
    assert d.changed_rows == n // 2 and d.unchanged_rows == n // 2
    assert modes == [True]
    import json

    preview = json.loads((Path(rep.log_dir) / PREVIEW_FILE).read_text("utf-8"))
    sheet = preview["sheets"][0]
    assert sheet["total"] == n and len(sheet["rows"]) == review_mod.PREVIEW_ROWS


# the review workbook


async def test_review_workbook_layout(fake, work, tmp_path):
    rep = await run(load_job(UPDATE_JOB), work, tmp_path, dry_run=True)
    wb = load_workbook(rep.review_file)
    assert wb.sheetnames == ["Read me", "Summary", "account"]
    summary = [r for r in wb["Summary"].iter_rows(values_only=True)]
    facts = {r[0]: r[1] for r in summary[:6]}
    assert facts["Run"] == rep.run_id and facts["Job"] == "contoso-accounts"
    assert facts["Environment"] == URL and facts["Profile"] == "dev"
    assert facts["Mode"] == "Dry run: nothing was written" and facts["Started"]
    head = summary[7]
    assert head[:8] == (
        "Destination",
        "Table",
        "Sheet",
        "Planned",
        "Changed",
        "Unchanged",
        "Rejected",
        "Change file",
    )
    assert summary[8][:7] == ("fix_accounts", "account", "account", "update 4", 3, 1, 0)
    ws = wb["account"]
    assert ws.freeze_panes == "A2" and ws.auto_filter.ref == "A1:L5"
    header = [c.value for c in ws[1]]
    assert header == [
        "action",
        "accountid",
        "name (was)",
        "name (will be)",
        "revenue (was)",
        "revenue (will be)",
        "industrycode (was)",
        "industrycode (will be)",
        "primarycontactid (was)",
        "primarycontactid (will be)",
        "changed",
        "note",
    ]
    assert all(c.font.b for c in ws[1])
    rows = {r[1].value: r for r in ws.iter_rows(min_row=2)}
    renamed = rows[gid(2)]
    assert renamed[3].value == "Fabrikam Ltd"
    assert renamed[3].fill.fgColor.rgb.endswith(CHANGED_FILL)
    assert renamed[5].fill.fill_type is None
    assert all(c.fill.fill_type is None for c in rows[gid(1)])
    assert ws.column_dimensions["C"].width >= len("name (was)")


async def test_review_continues_on_more_sheets_past_the_row_limit(fake, work, tmp_path):
    rep = await run(load_job(UPDATE_JOB), work, tmp_path, dry_run=True)
    out = tmp_path / "small.xlsx"
    report = rep.model_dump(mode="json")
    write_job_review(report, out, row_limit=3)
    wb = load_workbook(out)
    assert wb.sheetnames == ["Read me", "Summary", "account", "account (2)"]
    assert wb["account"].max_row == 4 and wb["account (2)"].max_row == 2
    assert [c.value for c in wb["account (2)"][1]] == [c.value for c in wb["account"][1]]
    summary = list(wb["Summary"].iter_rows(values_only=True))
    assert summary[8][2] == "account, account (2)"


async def test_review_has_a_rejected_sheet(fake, work, tmp_path):
    write_csv(
        work / "accounts.csv",
        [["id", "name", "revenue", "industry", "contact"], ["", "No id", "1", "1", C1]]
        + [[gid(1), "Contoso", "100", "1", C1]],
    )
    job = load_job(
        UPDATE_JOB.replace(
            "primarycontactid: contact\n", "primarycontactid: contact\n  errors: {mode: redirect}\n"
        )
    )
    rep = await run(job, work, tmp_path, dry_run=True)
    wb = load_workbook(rep.review_file)
    assert wb.sheetnames == ["Read me", "Summary", "account", "Rejected"]
    rej = list(wb["Rejected"].iter_rows(values_only=True))
    assert rej[0][:6] == ("Destination", "Table", "Action", "Row", "Code", "Reason")
    assert rej[1][0] == "fix_accounts" and rej[1][4] == "MISSING_KEY"


def test_sheet_names_are_unique_short_and_excel_safe():
    names = review_mod._Names()
    long = "x_" + "a" * 40
    assert names.make("Summary") == "Summary (2)"
    assert names.make("a/b:c") == "a_b_c"
    first, second = names.make(long), names.make(long)
    assert len(first) == 31 and len(second) == 31 and first != second
    assert second.endswith(" (2)")


# flows


FLOW = """\
flow: contoso-nightly
profile: dev
tasks:
  - {name: first, type: job, job: accounts.yaml}
  - {name: second, type: job, job: accounts.yaml, after: first}
"""


async def test_a_flow_dry_run_makes_one_review_of_its_jobs(fake, work, tmp_path):
    (work / "accounts.yaml").write_text(UPDATE_JOB, encoding="utf-8")
    (work / "nightly.flow.yaml").write_text(FLOW, encoding="utf-8")

    async def launch(req):
        rep = await run(load_job(req.path), work, tmp_path, dry_run=req.dry_run)
        return JobResult(
            status=rep.status,
            run_id=rep.run_id,
            log_dir=rep.log_dir,
            dry_run=rep.dry_run,
            dry_reason=rep.dry_reason,
        )

    flow = load_flow(work / "nightly.flow.yaml")
    rep = await run_flow(
        flow,
        options=FlowOptions(dry_run=True, base_dir=work, log_root=tmp_path / "flowlogs"),
        launcher=launch,
    )
    assert rep.status == "succeeded", rep.errors
    assert rep.review_file == str(Path(rep.log_dir) / REVIEW_FILE)
    wb = load_workbook(rep.review_file)
    assert wb.sheetnames == ["Read me", "Summary", "account", "account (2)"]
    summary = list(wb["Summary"].iter_rows(values_only=True))
    assert summary[1] == ("Flow", "contoso-nightly", *([None] * 8))
    assert summary[7][:4] == ("Job", "Destination", "Table", "Sheet")
    assert [r[:4] for r in summary[8:10]] == [
        ("contoso-accounts", "fix_accounts", "account", "account"),
        ("contoso-accounts", "fix_accounts", "account", "account (2)"),
    ]


# read-only environments run dry


async def test_a_real_run_on_a_read_only_profile_runs_dry(fake, work, tmp_path):
    client = make_client(allow_writes=False)
    rep = await run(load_job(UPDATE_JOB), work, tmp_path, client=client)
    assert rep.status == "planned" and rep.dry_run and rep.dry_reason == "read_only"
    assert rep.read_only == ["dev"] and fake.writes == []
    assert fake.reads, "the dry run still reads the current values"
    assert rep.review_file and Path(rep.review_file).exists()
    msg = read_only_notice(rep)
    assert msg.startswith(f"Environment dev ({URL}) is read-only, so this ran as a dry run.")
    assert "Nothing was written." in msg and f"Review: {rep.review_file}" in msg
    wb = load_workbook(rep.review_file)
    facts = {r[0]: r[1] for r in wb["Summary"].iter_rows(max_row=6, values_only=True)}
    assert facts["Mode"] == "Dry run (environment is read-only): nothing was written"
    from d365tool.store import Store

    with Store(tmp_path / "store.sqlite") as store:
        detail = store.get_run(rep.run_id)["detail"]
    assert '"dry_reason": "read_only"' in detail and '"dry_run": true' in detail


async def test_a_real_run_on_a_writable_profile_still_writes(fake, work, tmp_path):
    job = UPDATE_JOB + "  options: {verify_writes: false}\n"
    rep = await run(load_job(job), work, tmp_path)
    assert not rep.dry_run and rep.dry_reason is None
    assert any("UpdateMultiple" in w or "PATCH" in w or "$batch" in w for w in fake.writes)
    # No change_files: a real run keeps no change files or review.
    assert not rep.change_files and rep.review_file is None


async def test_a_real_run_whose_records_read_back_otherwise_gets_a_review(fake, work, tmp_path):
    # The fake keeps no writes: read back, the records still hold their old values.
    rep = await run(load_job(UPDATE_JOB), work, tmp_path)
    assert rep.status == "ok" and not rep.change_files
    d = dest(rep)
    # Contoso was sent revenue 100.004 and holds 100.0: numbers are compared exactly.
    assert d.read_back["differ"] == 3 and d.read_back["not_found"] == 1
    assert rep.stored_differently == 3 and rep.review_file
    assert "fix_accounts: 3 records stored differently than sent" in rep.warnings
    wb = load_workbook(rep.review_file)
    assert "Stored differently" in wb.sheetnames


# the command line


@pytest.fixture
def cli_env(work, monkeypatch):
    from reviewfixtures import entities
    from typer.testing import CliRunner

    from d365tool.cli import app
    from d365tool.store import open_store

    def factory(p):
        return DataverseClient(p, token_provider=Tokens(), http2=False)

    for target in (
        "d365tool.cli.jobs.make_client",
        "d365tool.cli.runall.make_client",
        "d365tool.query_runner.make_client",
    ):
        monkeypatch.setattr(target, factory)
    monkeypatch.chdir(work)
    cli = CliRunner()
    r = cli.invoke(app, ["profile", "add", "dev", "--url", URL])
    assert r.exit_code == 0, r.output
    with open_store("dev") as s:
        for e in entities():
            s.put_meta_json(e.logical_name, e.entity_set_name, e.model_dump_json())
    (work / "accounts.yaml").write_text(UPDATE_JOB, encoding="utf-8")
    (work / "nightly.flow.yaml").write_text(FLOW, encoding="utf-8")
    return cli, app


def test_cli_run_on_a_read_only_profile_runs_dry(cli_env, fake, work, tmp_path):
    cli, app = cli_env
    r = cli.invoke(app, ["run", "accounts.yaml", "--logs", str(tmp_path / "logs")], input="")
    assert r.exit_code == 0, r.output
    out = " ".join(r.output.split())
    assert "is read-only, so this ran as a dry run. Nothing was written." in out
    assert "Review:" in out and "review.xlsx" in out
    assert "for real" not in out and fake.writes == []


def test_cli_dry_run_prints_the_review(cli_env, fake, tmp_path):
    cli, app = cli_env
    r = cli.invoke(app, ["run", "accounts.yaml", "--dry-run", "--logs", str(tmp_path / "logs")])
    assert r.exit_code == 0, r.output
    assert "Review: " in r.output and "review.xlsx" in " ".join(r.output.split())


LIST_JOB = """\
job: contoso-list
profile: dev
sources:
  input:
    type: csv
    path: ./accounts.csv
destinations:
- type: csv
  from: input
  path: ./out/accounts-list.csv
"""


def test_cli_flow_run_on_a_read_only_profile_runs_dry(cli_env, fake, work, tmp_path):
    cli, app = cli_env
    (work / "list.yaml").write_text(LIST_JOB, encoding="utf-8")
    flow = FLOW + "  - {name: listing, type: job, job: list.yaml}\n"
    (work / "nightly.flow.yaml").write_text(flow, encoding="utf-8")
    r = cli.invoke(app, ["flow", "run", "nightly.flow.yaml", "--logs", str(tmp_path / "logs")])
    assert r.exit_code == 0, r.output
    out = " ".join(r.output.split())
    # Tasks writing to the read-only environment run dry; the file-only task writes its file.
    assert "tasks that only write local files run for real" in out
    assert "its job writes to a read-only environment, so it ran as a dry run" in out
    assert "Run flow" not in out and fake.writes == []
    assert (work / "out" / "accounts-list.csv").exists()


def test_run_all_on_a_read_only_profile_runs_dry_and_says_so(cli_env, fake, tmp_path):
    cli, app = cli_env
    r = cli.invoke(app, ["run-all", "accounts.yaml", "--yes", "--logs", str(tmp_path / "logs")])
    assert r.exit_code == 0, r.output
    out = " ".join(r.output.split())
    assert "is read-only, so this ran as a dry run" in out
    assert "planned" in out and fake.writes == []
    from d365tool.store import open_store

    with open_store("dev") as s:
        jobs = [x for x in s.list_runs(20) if x["kind"] == "job"]
    assert jobs and '"dry_reason": "read_only"' in jobs[0]["detail"]


def test_the_summary_says_a_source_read_a_dry_run_copy(tmp_path):
    from d365tool.jobs.review import write_flow_review

    note = (
        "source cohort: read the dry-run copy 'out/list (dry run).csv' made by task export "
        "earlier in this flow dry run"
    )
    report = {"run_id": 7, "job": "contoso-plan", "dry_run": True, "destinations": []}
    report["dry_run_inputs"] = [{"source": "cohort", "task": "export", "note": note}]

    def facts(path):
        ws = load_workbook(path)["Summary"]
        return {(r[0], r[1]) for r in ws.iter_rows(values_only=True) if r and r[0]}

    write_job_review(report, tmp_path / "job.xlsx")
    assert ("Dry-run input", note) in facts(tmp_path / "job.xlsx")
    flow = {"run_id": 8, "flow": "contoso-nightly", "dry_run": True}
    write_flow_review(flow, [("plan", report)], tmp_path / "flow.xlsx")
    assert ("Dry-run input", f"task plan: {note}") in facts(tmp_path / "flow.xlsx")


async def test_a_dry_run_read_me_has_the_jobs_review_notes(fake, work, tmp_path):
    text = UPDATE_JOB.replace(
        "profile: dev\n",
        "profile: dev\ndescription: Tidy account names\nreview_notes:\n"
        "- Names are trimmed\n- Revenue keeps two decimals\n",
    )
    rep = await run(load_job(text), work, tmp_path, dry_run=True)
    assert rep.description == "Tidy account names" and len(rep.review_notes) == 2
    rows = [r for r in load_workbook(rep.review_file)["Read me"].iter_rows(values_only=True)]
    assert rows[1][:2] == ("This run", rows[1][1]) and rows[1][1].startswith("Dry run:")
    assert ("What it does", "Tidy account names") in [r[:2] for r in rows]
    assert ("Review note", "Revenue keeps two decimals") in [r[:2] for r in rows]
