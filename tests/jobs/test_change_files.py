"""`change_files: true`: a change file per destination on every run, and dry runs that can
never write."""

from __future__ import annotations

import csv

import httpx
import pytest
import respx
from jobfixtures import JOB_YAML, FakeDataverse

from d365tool import writeguard
from d365tool.client import DataverseClient, DataverseError
from d365tool.config import Profile, ProfileKind
from d365tool.jobs import load_job
from d365tool.jobs.runner import JobRunner, RunOptions, run_job
from d365tool.write import logic
from d365tool.write.changes import CHANGES_DIR

URL = "https://org.crm.dynamics.com"
API = URL + "/api/data/v9.2/"


async def go(job, store, client, meta, workdir, tmp_path, **kw):
    opts = RunOptions(base_dir=workdir, log_root=tmp_path / "logs", **kw)
    return await run_job(
        job,
        profile_name="dev",
        profile=client.profile,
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


def dest(rep, label):
    return next(d for d in rep.destinations if d.label == label)


def folder(workdir):
    return workdir / "output" / "changes"


@pytest.fixture
def recorder():
    fake = FakeDataverse()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        fake.install(router)
        yield fake, router


def writes_sent(router) -> list[str]:
    """Requests that changed data (a GET-only `$batch` is a read)."""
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


@pytest.fixture
def change_job():
    job = load_job(JOB_YAML)
    job.change_files = True
    return job


async def test_a_dry_run_sends_no_write_although_the_profile_allows_writes(
    job, store, client, meta, workdir, tmp_path, recorder, monkeypatch
):
    dv, router = recorder
    assert client.profile.allow_writes

    def no_switch(*a, **kw):
        raise AssertionError("business logic must not be switched off in a dry run")

    monkeypatch.setattr(logic, "switched_off", no_switch)
    monkeypatch.setattr(logic, "restore_open", no_switch)
    rep = await go(job, store, client, meta, workdir, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert router.calls
    assert writes_sent(router) == []
    assert not {c.request.method for c in router.calls} & {"POST", "PATCH", "PUT", "DELETE"}
    assert not dv.writes and not dv.created and dv.step_switches == []
    # disable_plugins is only previewed (a read).
    assert any("would switch off" in w for w in dest(rep, "create_line").warnings)
    assert client.read_only is False
    # Every dry run keeps its proposed changes, with or without change_files.
    assert rep.change_files and rep.review_file
    assert (folder(workdir) / "line-fix - create_line (dry run).csv").exists()


async def test_a_dry_run_makes_every_client_refuse_writes_until_it_ends(
    job, store, client, meta, workdir, tmp_path, recorder
):
    _, router = recorder
    other = DataverseClient(
        Profile(url="https://other.crm.dynamics.com", allow_writes=True),
        token_provider=client._tokens,
        http2=False,
    )

    class FoClient:
        read_only = False

        async def aclose(self):
            pass

    fo = FoClient()
    fo_profile = Profile(kind=ProfileKind.FO, url="https://contoso.operations.dynamics.com")
    fo_profile.allow_writes = True
    runner = JobRunner(
        job,
        profile_name="dev",
        profile=client.profile,
        store=store,
        client=client,
        options=RunOptions(base_dir=workdir, log_root=tmp_path / "logs", dry_run=True),
        metadata=meta,
        connect=lambda name: (other.profile, other, store),
        odata_connect=lambda name: (fo_profile, fo, store),
    )
    assert client.read_only
    with pytest.raises(DataverseError) as e:
        await client.request("POST", "x_lines", json={"x_name": "new"})
    assert e.value.code == writeguard.CODE
    for method in ("PATCH", "DELETE"):
        with pytest.raises(DataverseError):
            await client.request(method, "x_lines(00000000-0000-0000-0000-000000000001)")
    assert not router.calls

    # Reads sent as POST still work: a $batch made only of GETs.
    route = router.post(API + "$batch").respond(200, text="")
    body = (
        b"--b\r\nContent-Type: application/http\r\n\r\nGET x_lines?$top=1 HTTP/1.1\r\n\r\n--b--\r\n"
    )
    await client.post_batch(body, "b")
    assert route.called
    bad = body.replace(b"GET x_lines?$top=1", b"DELETE x_lines(1)")
    with pytest.raises(DataverseError):
        await client.post_batch(bad, "b")

    # Connections opened for `profile:` overrides and F&O / BC refuse writes too.
    assert runner.conn("other").client.read_only is True
    assert runner.odata_conn("fo1", "fo", "test").client.read_only is True
    await runner.run()
    assert client.read_only is False
    assert other.read_only is False and fo.read_only is False


async def test_a_real_run_leaves_the_clients_writable(job, store, client, meta, workdir, tmp_path):
    runner = JobRunner(
        job,
        profile_name="dev",
        profile=client.profile,
        store=store,
        client=client,
        options=RunOptions(base_dir=workdir, log_root=tmp_path / "logs"),
        metadata=meta,
    )
    assert runner.no_writes is False and client.read_only is False


async def test_dry_run_with_change_files_writes_the_proposed_changes(
    change_job, store, client, meta, workdir, tmp_path, recorder
):
    dv, router = recorder
    rep = await go(change_job, store, client, meta, workdir, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert writes_sent(router) == [] and not dv.writes
    path = folder(workdir) / "line-fix - create_line (dry run).csv"
    rows = read_csv(path)
    assert [r["action"] for r in rows] == ["create"] * 3
    assert header(path)[-1] == "note" and "result" not in header(path)
    d = dest(rep, "create_line")
    assert d.change_file == str(path) and d.change_rows == 3
    assert str(path) in rep.change_files
    # Rows that would not be sent: the rejected file, also marked as a dry run.
    contact = dest(rep, "contact_update")
    assert contact.change_file.endswith("line-fix - contact_update (dry run).csv")
    # Each change file is kept in the run folder too.
    kept = tmp_path / "logs" / "line-fix" / str(rep.run_id) / CHANGES_DIR / path.name
    assert kept.read_bytes() == path.read_bytes()
    log = (tmp_path / "logs" / "line-fix" / str(rep.run_id) / "run.log").read_text("utf-8")
    assert f"change file {path} (3 rows, proposed)" in log
    # The status stays a dry run's, even with invalid rows.
    assert all(x.status in ("planned", "disabled", "ok") for x in rep.destinations), [
        (x.label, x.status) for x in rep.destinations
    ]


async def test_real_run_with_change_files_records_what_was_sent(
    change_job, store, client, meta, workdir, tmp_path, dv
):
    rep = await go(change_job, store, client, meta, workdir, tmp_path)
    assert rep.status == "completed_with_errors", rep.errors
    path = folder(workdir) / "line-fix - create_line.csv"
    head = header(path)
    assert head[:3] == ["action", "table", "x_lineid"]
    assert head[-3:] == ["note", "result", "error"]
    rows = read_csv(path)
    # The ids are those of the records made.
    assert [r["x_lineid"] for r in rows] == dv.created[:3]
    assert {r["result"] for r in rows} == {"ok"} and not any(r["error"] for r in rows)
    assert "placeholder id" not in {r["note"] for r in rows}

    contacts = read_csv(folder(workdir) / "line-fix - contact_update.csv")
    assert [r["action"] for r in contacts] == ["upsert", "upsert"]
    assert [r["x_extid"] for r in contacts] == ["C4", "BAD"]
    assert [r["result"] for r in contacts] == ["ok", "failed"]
    assert "Bad customer" in contacts[1]["error"]

    d = dest(rep, "contact_update")
    assert d.change_rows == 2 and d.change_file in rep.change_files
    run_dir = tmp_path / "logs" / "line-fix" / str(rep.run_id)
    assert (run_dir / CHANGES_DIR / path.name).exists()
    log = (run_dir / "run.log").read_text(encoding="utf-8")
    assert f"change file {path} (3 rows, sent)" in log


async def test_later_runs_overwrite_the_change_folder_not_the_run_copies(
    change_job, store, client, meta, workdir, tmp_path, recorder
):
    first = await go(change_job, store, client, meta, workdir, tmp_path, dry_run=True)
    path = folder(workdir) / "line-fix - create_line (dry run).csv"
    kept = tmp_path / "logs" / "line-fix" / str(first.run_id) / CHANGES_DIR / path.name
    path.write_text("edited\n", encoding="utf-8")
    second = await go(change_job, store, client, meta, workdir, tmp_path, dry_run=True)
    assert second.run_id != first.run_id
    assert path.read_text(encoding="utf-8").startswith("action,table")
    assert kept.read_text(encoding="utf-8").startswith("action,table")
    again = tmp_path / "logs" / "line-fix" / str(second.run_id) / CHANGES_DIR / path.name
    assert again.exists()


async def test_a_resumed_run_keeps_the_change_files_of_finished_destinations(
    change_job, store, client, meta, workdir, tmp_path, dv
):
    change_job.destinations[2].errors.mode = "fail"
    del change_job.destinations[3]
    rep = await go(change_job, store, client, meta, workdir, tmp_path)
    assert rep.status == "failed"
    done = {d.label: d.change_file for d in rep.destinations if d.status == "ok"}
    assert done.get("create_line"), [(d.label, d.status) for d in rep.destinations]
    again = await run_job(
        change_job,
        profile_name="dev",
        profile=client.profile,
        store=store,
        client=client,
        options=RunOptions(base_dir=workdir, log_root=tmp_path / "logs"),
        metadata=meta,
        resume_from=rep.run_id,
    )
    assert again.run_id == rep.run_id and "dest:create_line" in again.skipped_nodes
    assert dest(again, "create_line").change_file == done["create_line"]
    assert done["create_line"] in again.change_files
    kept = tmp_path / "logs" / "line-fix" / str(rep.run_id) / CHANGES_DIR
    assert (kept / "line-fix - create_line.csv").exists()


async def test_local_only_runs_are_unchanged_by_change_files(
    change_job, store, client, meta, workdir, tmp_path, recorder
):
    change_job.local_only = True
    rep = await go(change_job, store, client, meta, workdir, tmp_path)
    assert rep.local_only
    path = folder(workdir) / "line-fix - create_line.csv"
    assert header(path)[-1] == "note"
    assert (tmp_path / "logs" / "line-fix" / str(rep.run_id) / CHANGES_DIR / path.name).exists()


def test_dataverse_change_rows_of_a_real_run(tmp_path):
    from d365tool.write.changes import DataverseChanges

    ch = DataverseChanges(
        tmp_path / "c.csv",
        tmp_path / "c - rejected.csv",
        entity="account",
        primary_id="accountid",
        match_keys=[],
        mapping={"name": "name"},
        input_columns=["name"],
        sent=True,
    )
    made = "11111111-0000-0000-0000-000000000001"
    rows = [{"name": "Contoso"}, {"name": "Fabrikam"}, {"name": ""}, {"name": "Later"}]
    outcome = [
        ("created", made, 1, None, None),
        ("failed", None, None, "0x80040217", "Duplicate"),
        ("failed", None, None, "REQUIRED", "name is empty"),
        ("not_sent", None, 1, None, None),
    ]
    records = [
        {"row": 1, "op": "create", "body": {"name": "Contoso"}},
        {"row": 2, "op": "create", "body": {"name": "Fabrikam"}},
        {"row": 4, "op": "create", "body": {"name": "Later"}},
    ]
    ch.add(rows, outcome, records)
    assert ch.close() == (3, 1)
    out = read_csv(tmp_path / "c.csv")
    assert [(r["name"], r["result"], r["error"]) for r in out] == [
        ("Contoso", "ok", ""),
        ("Fabrikam", "failed", "0x80040217: Duplicate"),
        ("Later", "not_sent", ""),
    ]
    assert out[0]["accountid"] == made
    assert read_csv(tmp_path / "c - rejected.csv")[0]["reason"] == "name is empty"


def test_odata_change_rows_of_a_real_run(tmp_path):
    from d365tool.connectors.odatawrite import RowResult
    from d365tool.write.changes import ODataChanges

    ch = ODataChanges(
        tmp_path / "o.csv",
        tmp_path / "o - rejected.csv",
        table="CustomersV3",
        keys=["dataAreaId", "CustomerAccount"],
        columns=["Name"],
        input_columns=["acct", "name"],
        sent=True,
        action="upsert",
    )
    values = {"dataAreaId": "usmf", "CustomerAccount": "C1", "Name": "One"}
    ch.add(
        [{"acct": "C1"}, {"acct": "C2"}, {"acct": ""}, {"acct": "C4"}],
        [
            RowResult("created", 201, key="CustomerAccount='C1'", values=values),
            RowResult("failed", 400, error="Name too long", values={**values, "Name": "x"}),
            RowResult("invalid", error="key field CustomerAccount is empty"),
            RowResult("not_sent", values={**values, "CustomerAccount": "C4"}),
        ],
    )
    assert ch.close() == (3, 1)
    out = read_csv(tmp_path / "o.csv")
    assert [(r["action"], r["result"], r["error"]) for r in out] == [
        ("upsert", "ok", ""),
        ("upsert", "failed", "Name too long"),
        ("upsert", "not_sent", ""),
    ]
    assert out[0]["note"] == "key CustomerAccount='C1'"


def test_change_file_names_of_a_dry_run(tmp_path):
    from d365tool.write.changes import DRY_RUN_SUFFIX, change_paths

    taken: set[str] = set()
    a, ra = change_paths(tmp_path, "contoso", "accounts", taken, DRY_RUN_SUFFIX)
    b, _ = change_paths(tmp_path, "contoso", "accounts", taken, DRY_RUN_SUFFIX)
    assert a.name == "contoso - accounts (dry run).csv"
    assert ra.name == "contoso - accounts (dry run) - rejected.csv"
    assert b.name == "contoso - accounts (2) (dry run).csv"


async def test_odata_writer_keeps_the_values_of_rows_it_sent():
    from d365tool.connectors import odatawrite
    from d365tool.metadata.odata import ODataEntity, ODataProperty

    entity = ODataEntity(
        name="CustomersV3",
        type_name="CustomerV3",
        keys=["CustomerAccount"],
        properties=[
            ODataProperty(name="CustomerAccount", type="Edm.String"),
            ODataProperty(name="Name", type="Edm.String"),
        ],
    )

    class Client:
        retries = 0
        max_batch = 50
        kind = ProfileKind.FO

        async def entity_path(self, entity_set):
            return entity_set

        async def request(self, method, path, json_body=None, headers=None, **kw):
            return httpx.Response(201, json={"CustomerAccount": "C1"})

    out = await odatawrite.write_rows(
        Client(), entity, [{"CustomerAccount": "C1", "Name": "One"}], action="create", batch_size=1
    )
    assert out.rows[0].result == "created"
    assert out.rows[0].values == {"CustomerAccount": "C1", "Name": "One"}


class _Tokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


def test_cli_confirmations_print_what_will_be_written(workdir, tmp_path, recorder, monkeypatch):
    from jobfixtures import entities
    from typer.testing import CliRunner

    from d365tool.cli import app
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
    r = cli.invoke(app, ["run", str(job_file), "--logs", str(tmp_path / "logs")], input="n\n")
    assert r.exit_code == 1, r.output
    assert "This run will write to Dataverse:" in r.output
    assert "x_line: 3 creates — environment org.crm.dynamics.com, profile dev" in r.output
    assert "Run job 'line-fix' for real on profile 'dev'?" in r.output
    assert writes_sent(router) == [] and not dv.writes

    flow_file = workdir / "nightly.flow.yaml"
    flow_file.write_text(
        "flow: nightly\nprofile: dev\ntasks:\n  - {name: load, type: job, job: line-fix.yaml}\n",
        encoding="utf-8",
    )
    r = cli.invoke(app, ["flow", "run", str(flow_file)], input="n\n")
    assert r.exit_code == 1, r.output
    assert "This run will write to Dataverse:" in r.output
    assert "x_line: create (task load) — environment org.crm.dynamics.com, profile dev" in r.output
    assert "Run flow 'nightly' for real" in r.output
    assert writes_sent(router) == []
