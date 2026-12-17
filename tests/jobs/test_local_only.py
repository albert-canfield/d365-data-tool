"""Local-only runs: nothing reaches Dataverse, change files instead, local files for real."""

from __future__ import annotations

import csv
import sqlite3

import pytest
import respx
from jobfixtures import CP1, JOB_YAML, L1, L2, FakeDataverse

from d365tool import writeguard
from d365tool.config import Profile
from d365tool.jobs import load_job
from d365tool.jobs.runner import (
    LOCAL_ONLY_REPORT,
    PLACEHOLDER_PREFIX,
    RunOptions,
    is_placeholder,
    preflight,
    run_job,
)
from d365tool.write import logic

URL = "https://org.crm.dynamics.com"


async def go(job, store, client, meta, workdir, tmp_path, profile=None, **kw):
    opts = RunOptions(base_dir=workdir, log_root=tmp_path / "logs", **kw)
    return await run_job(
        job,
        profile_name="dev",
        profile=profile or Profile(url=URL, allow_writes=True),
        store=store,
        client=client,
        options=opts,
        metadata=meta,
    )


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def header(path):
    with open(path, encoding="utf-8", newline="") as fh:
        return next(csv.reader(fh))


def table(rep, name):
    con = sqlite3.connect(rep.database)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
    finally:
        con.close()


def dest(rep, label):
    return next(d for d in rep.destinations if d.label == label)


def changes(workdir, label):
    return workdir / "output" / "changes" / f"line-fix - {label}.csv"


@pytest.fixture
def recorder():
    """FakeDataverse plus every request the run sent."""
    fake = FakeDataverse()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        fake.install(router)
        yield fake, router


def writes_sent(router) -> list[str]:
    out = []
    for call in router.calls:
        req = call.request
        path = req.url.path.split("/api/data/v9.2/", 1)[-1]
        why = writeguard.refusal(
            allow_writes=False, env="org", method=req.method, path=path, content=req.content
        )
        if why:
            out.append(f"{req.method} {path}")
    return out


async def test_local_only_chain_writes_change_files_and_nothing_to_dataverse(
    job, store, client, meta, workdir, tmp_path, recorder, monkeypatch
):
    dv, router = recorder
    switched = []

    def no_switch(*a, **kw):
        switched.append(a)
        raise AssertionError("business logic must not be switched off")

    monkeypatch.setattr(logic, "switched_off", no_switch)
    monkeypatch.setattr(logic, "find_toggles", no_switch)
    rep = await go(job, store, client, meta, workdir, tmp_path, local_only=True)

    assert rep.local_only and not rep.dry_run
    assert rep.status in ("ok", "completed_with_errors"), rep.errors
    # The profile allows writes, yet nothing that changes data was sent.
    assert writes_sent(router) == []
    assert router.calls and {c.request.method for c in router.calls} == {"GET"}
    assert not dv.writes and not dv.created and dv.step_switches == []
    assert switched == []
    # The client is left as the caller gave it.
    assert client.read_only is False

    # Create a new line: placeholder ids, one change row per input row.
    created = read_csv(changes(workdir, "create_line"))
    assert [r["action"] for r in created] == ["create"] * 3
    assert all(r["table"] == "x_line" for r in created)
    assert all(r["x_lineid"].startswith(PLACEHOLDER_PREFIX) for r in created)
    assert all("placeholder id" in r["note"] for r in created)
    assert created[0]["x_product"].startswith("products(")
    assert created[0]["statuscode"] == "900" and created[0]["x_cbid"] == "gbp-old-milk-1l"
    head = header(changes(workdir, "create_line"))
    assert head[:3] == ["action", "table", "x_lineid"] and head[-1] == "note"

    # The later step reads SavedRecordId, so the update of the old line carries the new id.
    out = table(rep, "create_line")
    assert [r["SavedRecordId"] for r in out] == [r["x_lineid"] for r in created]
    old = read_csv(changes(workdir, "update_old_line"))
    assert [r["x_lineid"] for r in old[:2]] == [L1, L2]
    assert [r["action"] for r in old] == ["upsert", "upsert", "create"]
    assert old[0]["x_unitprice"] == "1.6" and old[0]["x_cbid"] == "new-milk-1l"
    assert is_placeholder(old[2]["x_lineid"])

    # Coupons re-pointed at the new lines: the lookup carries the placeholder id.
    coupons = read_csv(changes(workdir, "Coupon Update"))
    assert coupons[0]["x_couponid"] == CP1
    assert coupons[0]["x_line"].startswith(f"x_lines({PLACEHOLDER_PREFIX}")
    assert "uses placeholder id" in coupons[0]["note"]

    # Change files are listed in the report and the run log.
    d = dest(rep, "create_line")
    assert d.change_file == str(changes(workdir, "create_line")) and d.change_rows == 3
    assert d.change_file in rep.change_files
    run_dir = tmp_path / "logs" / "line-fix" / str(rep.run_id)
    log = (run_dir / "run.log").read_text(encoding="utf-8")
    assert "(local only)" in log and f"change file {d.change_file} (3 rows)" in log
    md = (run_dir / LOCAL_ONLY_REPORT).read_text(encoding="utf-8")
    assert "Local files only: nothing was written" in md
    assert str(changes(workdir, "create_line")) in md
    assert rep.reconciled is True
    run = store.get_run(rep.run_id)
    assert '"local_only": true' in run["detail"]


LINES_JOB = """
job: local-lines
profile: dev
local_only: true
sources:
  lines:
    type: csv
    path: ./lines.csv
steps:
- name: renamed
  sql: >-
    SELECT "name", "SavedRecordId" AS new_id, "IsNew" AS is_new
    FROM made WHERE _result LIKE 'would_%'
destinations:
- name: made
  entity: x_line
  from: lines
  action: create
  columns: {x_name: name, x_quantity: qty, statuscode: status}
- type: csv
  from: renamed
  path: ./out/new-lines.csv
- type: http
  description: Notify
  from: lines
  url: https://example.invalid/hook
- name: nothing
  entity: x_line
  from: lines
  when: 1 = 0
  action: update
  match: {primary_key: x_lineid}
  columns: {x_lineid: name}
post:
- action: copy
  from: ./out/new-lines.csv
  to: ./out/copy/
"""


@pytest.fixture
def lines_dir(tmp_path):
    d = tmp_path / "lines"
    d.mkdir()
    (d / "lines.csv").write_text(
        "name,qty,status\nOne,2,Historic\nTwo,abc,1\nThree,1,Nope\n", encoding="utf-8"
    )
    return d


async def test_rejected_rows_labels_and_real_local_files(
    store, client, meta, lines_dir, tmp_path, recorder
):
    dv, router = recorder
    rep = await go(load_job(LINES_JOB), store, client, meta, lines_dir, tmp_path)
    assert rep.local_only
    made = dest(rep, "made")
    assert made.invalid == 2 and made.failed == 2 and made.status == "completed_with_errors"
    assert rep.status == "completed_with_errors"
    folder = lines_dir / "output" / "changes"
    rows = read_csv(folder / "local-lines - made.csv")
    assert len(rows) == 1
    assert rows[0]["action"] == "create" and rows[0]["x_name"] == "One"
    # A choice mapped from its label: the value sent, and the label next to it.
    assert rows[0]["statuscode"] == "900" and rows[0]["statuscode_label"] == "Historic"
    rejected = read_csv(folder / "local-lines - made - rejected.csv")
    assert [r["row"] for r in rejected] == ["2", "3"]
    assert all(r["action"] == "invalid" and r["reason"] for r in rejected)
    assert rejected[0]["name"] == "Two" and rejected[0]["qty"] == "abc"
    assert made.rejected_file == str(folder / "local-lines - made - rejected.csv")

    # Nothing selected: a header-only change file, no rejected file.
    assert header(folder / "local-lines - nothing.csv")[:3] == ["action", "table", "x_lineid"]
    assert read_csv(folder / "local-lines - nothing.csv") == []
    assert not (folder / "local-lines - nothing - rejected.csv").exists()

    # File destinations and file actions run for real, fed by the placeholder ids.
    out = read_csv(lines_dir / "out" / "new-lines.csv")
    assert out[0]["name"] == "One" and is_placeholder(out[0]["new_id"])
    assert (lines_dir / "out" / "copy" / "new-lines.csv").exists()
    assert rep.destinations[1].status == "ok" and rep.destinations[1].written == 1

    # HTTP sends data out: skipped with a note, nothing sent.
    notify = dest(rep, "Notify")
    assert notify.status == "skipped" and any("local only: not sent" in w for w in notify.warnings)
    assert not [c for c in router.calls if "example.invalid" in str(c.request.url)]
    assert writes_sent(router) == []


async def test_local_only_runs_on_a_read_only_profile(
    job, store, client, meta, workdir, tmp_path, recorder
):
    ro = Profile(url=URL, allow_writes=False)
    # A real run on a read-only profile runs dry (the runner), so preflight lets it through.
    preflight(job, "dev", ro, RunOptions())
    preflight(job, "dev", ro, RunOptions(local_only=True))
    job.local_only = True
    preflight(job, "dev", ro, RunOptions())
    rep = await go(job, store, client, meta, workdir, tmp_path, profile=ro)
    assert rep.local_only and rep.status in ("ok", "completed_with_errors"), rep.errors
    assert changes(workdir, "create_line").exists()


async def test_changes_folder_relative_to_the_job(store, client, meta, workdir, tmp_path, recorder):
    job = load_job(JOB_YAML + "\nlocal_only: true\nchanges_folder: ./out/planned\n")
    rep = await go(job, store, client, meta, workdir, tmp_path)
    assert (workdir / "out" / "planned" / "line-fix - create_line.csv").exists()
    assert all(str(workdir / "out" / "planned") in f for f in rep.change_files)


async def test_the_run_makes_its_clients_refuse_writes(
    job, store, client, meta, workdir, tmp_path, recorder
):
    from d365tool.client import DataverseError
    from d365tool.jobs.runner import JobRunner

    _, router = recorder
    job.local_only = True
    runner = JobRunner(
        job,
        profile_name="dev",
        profile=client.profile,
        store=store,
        client=client,
        options=RunOptions(base_dir=workdir, log_root=tmp_path / "logs"),
        metadata=meta,
    )
    assert client.profile.allow_writes and client.read_only
    with pytest.raises(DataverseError) as e:
        await client.request("POST", "x_lines", json={"x_name": "new"})
    assert e.value.code == writeguard.CODE
    assert not router.calls
    await runner.run()
    assert client.read_only is False


async def test_a_dry_run_of_a_local_only_job_writes_dry_run_change_files(
    job, store, client, meta, workdir, tmp_path, recorder
):
    job.local_only = True
    rep = await go(job, store, client, meta, workdir, tmp_path, dry_run=True)
    assert rep.status == "planned" and rep.local_only and rep.change_files
    assert all(" (dry run)" in f for f in rep.change_files)


def _changes(tmp_path, **kw):
    from d365tool.write.changes import DataverseChanges

    args = {
        "entity": "contact",
        "primary_id": "contactid",
        "match_keys": [],
        "mapping": {},
        "input_columns": ["email", "kind"],
    }
    args.update(kw)
    return DataverseChanges(tmp_path / "c.csv", tmp_path / "c - rejected.csv", **args)


def test_change_rows_for_every_outcome(tmp_path):
    ch = _changes(
        tmp_path,
        match_keys=["emailaddress1"],
        mapping={"email": "emailaddress1", "kind": "customertypecode"},
        choices={"customertypecode"},
    )
    rid = "11111111-0000-0000-0000-000000000001"
    rows = [
        {"email": "a@example.invalid", "kind": "Partner"},
        {"email": "b@example.invalid", "kind": "3"},
        {"email": "c@example.invalid", "kind": "x"},
        {"email": "d@example.invalid", "kind": "x"},
    ]
    outcome = [
        ("would_upsert", PLACEHOLDER_PREFIX + "000000000001", 0, None, None),
        ("unchanged", rid, 0, None, None),
        ("skipped", None, None, "ON_NONE_SKIP", "no record matches"),
        ("would_update", rid, 0, None, None),
    ]
    records = [
        {
            "row": 1,
            "op": "upsert",
            "record_id": None,
            "key_path": "contacts(emailaddress1='a@example.invalid')",
            "body": {
                "customertypecode": 2,
                "parentcustomerid_account@odata.bind": "/accounts(" + rid + ")",
                "@odata.type": "Microsoft.Dynamics.CRM.contact",
                "x_tags": ["a", "b"],
                "donotemail": False,
            },
            "state": {"statecode": 0},
        },
        {"row": 4, "op": "update", "record_id": rid, "body": {}, "also_ids": ["x", "y"]},
    ]
    ch.add(rows, outcome, records)
    assert ch.close() == (3, 1)
    out = read_csv(tmp_path / "c.csv")
    assert header(tmp_path / "c.csv")[:4] == ["action", "table", "contactid", "emailaddress1"]
    first = out[0]
    assert first["action"] == "upsert" and first["emailaddress1"] == "a@example.invalid"
    assert first["note"] == "placeholder id"
    assert first["customertypecode"] == "2" and first["customertypecode_label"] == "Partner"
    assert first["parentcustomerid_account"] == f"accounts({rid})"
    assert first["x_tags"] == '["a", "b"]' and first["donotemail"] == "false"
    assert first["statecode"] == "0" and "@odata.type" not in first
    assert out[1]["action"] == "none" and out[1]["note"] == "unchanged"
    assert out[1]["contactid"] == rid
    assert out[2]["action"] == "update" and out[2]["note"] == "also x, y"
    bad = read_csv(tmp_path / "c - rejected.csv")
    assert bad == [
        {
            "action": "skipped",
            "table": "contact",
            "row": "3",
            "email": "c@example.invalid",
            "kind": "x",
            "code": "ON_NONE_SKIP",
            "reason": "no record matches",
        }
    ]


def test_key_values_of_an_alternate_key_address():
    from d365tool.write.changes import key_values

    assert key_values("contacts(emailaddress1='o''neil@example.invalid',x_no=5)") == {
        "emailaddress1": "o'neil@example.invalid",
        "x_no": "5",
    }
    assert key_values(None) == {}


def test_header_only_file_and_names_that_are_safe_everywhere(tmp_path):
    from d365tool.write.changes import change_paths

    taken: set[str] = set()
    a, ra = change_paths(tmp_path, "nightly: load", "Accounts/Contacts", taken)
    b, _ = change_paths(tmp_path, "nightly: load", "Accounts/Contacts", taken)
    assert a.name == "nightly_ load - Accounts_Contacts.csv"
    assert ra.name == "nightly_ load - Accounts_Contacts - rejected.csv"
    assert b.name == "nightly_ load - Accounts_Contacts (2).csv"
    ra.write_text("stale", encoding="utf-8")
    ch = _changes(tmp_path, mapping={"email": "emailaddress1"})
    ch.changes.path, ch.rejected.path = a, ra
    assert ch.close() == (0, 0)
    lines = a.read_text(encoding="utf-8").splitlines()
    assert lines == ["action,table,contactid,emailaddress1,note"]
    assert not ra.exists()


def test_odata_change_rows(tmp_path):
    from d365tool.connectors.odatawrite import RowResult
    from d365tool.write.changes import ODataChanges

    ch = ODataChanges(
        tmp_path / "o.csv",
        tmp_path / "o - rejected.csv",
        table="CustomersV3",
        keys=["dataAreaId", "CustomerAccount"],
        columns=["Name"],
        input_columns=["acct", "name"],
    )
    ch.add(
        [{"acct": "C1", "name": "One"}, {"acct": "", "name": "Two"}],
        [
            RowResult(
                "would_update",
                values={"dataAreaId": "usmf", "CustomerAccount": "C1", "Name": "One"},
            ),
            RowResult("invalid", error="key field CustomerAccount is empty"),
        ],
    )
    assert ch.close() == (1, 1)
    assert read_csv(tmp_path / "o.csv") == [
        {
            "action": "update",
            "table": "CustomersV3",
            "dataAreaId": "usmf",
            "CustomerAccount": "C1",
            "Name": "One",
            "note": "",
        }
    ]
    assert read_csv(tmp_path / "o - rejected.csv")[0]["reason"].startswith("key field")


class _Tokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


def test_cli_local_only_flag_runs_without_asking_and_writes_change_files(
    workdir, tmp_path, recorder, monkeypatch
):
    from jobfixtures import entities
    from typer.testing import CliRunner

    from d365tool.cli import app
    from d365tool.client import DataverseClient
    from d365tool.store import open_store

    dv, router = recorder
    monkeypatch.setattr(
        "d365tool.cli.jobs.make_client",
        lambda p: DataverseClient(p, token_provider=_Tokens(), http2=False),
    )
    cli = CliRunner()
    r = cli.invoke(app, ["profile", "add", "dev", "--url", URL, "--allow-writes"])
    assert r.exit_code == 0, r.output
    with open_store("dev") as s:
        for e in entities():
            s.put_meta_json(e.logical_name, e.entity_set_name, e.model_dump_json())
    job_file = workdir / "line-fix.yaml"
    job_file.write_text(JOB_YAML, encoding="utf-8")
    r = cli.invoke(app, ["run", "--help"])
    assert "--local-only" in r.output
    logs = tmp_path / "logs"
    r = cli.invoke(app, ["run", str(job_file), "--local-only", "--logs", str(logs)])
    assert r.exit_code in (0, 2), r.output
    assert "Local files only: nothing was written" in r.output
    assert "Change files" in r.output and "line-fix - create_line.csv" in r.output
    assert writes_sent(router) == [] and not dv.writes
    assert changes(workdir, "create_line").exists()
    assert list(logs.glob(f"line-fix/*/{LOCAL_ONLY_REPORT}"))

    r = cli.invoke(app, ["flow", "run", "--help"])
    assert "--local-only" in r.output
    r = cli.invoke(app, ["schema", "job"])
    assert '"local_only"' in r.output and '"changes_folder"' in r.output

    job_file.write_text(JOB_YAML + "\nlocal_only: true\n", encoding="utf-8")
    r = cli.invoke(app, ["validate", str(job_file), "--offline"])
    assert r.exit_code == 0 and "info" in r.output and "local only" in r.output
    assert "plug-in steps" not in r.output


async def test_validation_says_local_only_instead_of_the_logic_warning(tmp_path):
    from d365tool.jobs.validate import validate_job

    plain = await validate_job(load_job(JOB_YAML), base_dir=tmp_path)
    assert any("plug-in steps" in f.message and f.level == "warning" for f in plain)
    assert not any(f.level == "info" for f in plain)
    local = await validate_job(load_job(JOB_YAML + "\nlocal_only: true\n"), base_dir=tmp_path)
    assert not any("plug-in steps" in f.message for f in local)
    info = [f.message for f in local if f.level == "info"]
    assert info == [
        "local only: Dataverse destinations write change files to ./output/changes; "
        "nothing is written to the environment"
    ]
