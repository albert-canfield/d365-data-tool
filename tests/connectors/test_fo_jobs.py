from __future__ import annotations

import csv
import sqlite3
from pathlib import Path

import httpx
import pytest
import respx
from odatafixtures import (
    BC_METADATA,
    BC_ROOT,
    COMPANY,
    COMPANY_ID,
    FO_METADATA,
    FO_ROOT,
    FakeTokens,
    bc_client,
    bc_profile,
    fo_client,
    fo_profile,
    json_body,
    multipart_requests,
    multipart_response,
    parse_key,
    query,
)

from d365tool.client import DataverseClient
from d365tool.config import Profile
from d365tool.jobs import load_job
from d365tool.jobs.runner import JobRefused, RunOptions, run_job
from d365tool.jobs.validate import validate_job
from d365tool.metadata.models import InMemoryMetadata
from d365tool.metadata.odata import parse_csdl
from d365tool.store import Store

DV = Profile(url="https://org.crm.dynamics.com")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store.sqlite")
    yield s
    s.close()


@pytest.fixture
def workdir(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    (d / "customers.csv").write_text(
        "account,name,limit,onetime\nC1,Contoso,100,yes\nC2,Fabrikam,abc,no\n"
        "C3,Contoso East,50,0\n",
        encoding="utf-8",
    )
    return d


class FakeFO:
    """In-memory CustomersV3 for usmf, served through OData (single requests and $batch)."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], dict] = {
            ("usmf", "C1"): {"dataAreaId": "usmf", "CustomerAccount": "C1",
                             "OrganizationName": "Old name", "CreditLimit": 10},
        }  # fmt: skip
        self.batches: list[list[tuple[str, str, object]]] = []

    def install(self, router) -> None:
        router.get(FO_ROOT + "$metadata").respond(200, text=FO_METADATA)
        router.get(url__regex=r".*/data/CustomersV3\(.*").mock(side_effect=self.get_one)
        router.get(url__startswith=FO_ROOT + "CustomersV3").mock(side_effect=self.get_all)
        router.post(FO_ROOT + "$batch").mock(side_effect=self.batch)

    def _key(self, url: str) -> tuple[str, str]:
        k = parse_key(url[url.index("(") : url.index(")") + 1])
        return k["dataAreaId"], k["CustomerAccount"]

    def get_one(self, request: httpx.Request) -> httpx.Response:
        rec = self.records.get(self._key(str(request.url)))
        if rec is None:
            return httpx.Response(404, json={"error": {"code": "", "message": "Not found"}})
        return httpx.Response(200, json=rec)

    def get_all(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": list(self.records.values())})

    def batch(self, request: httpx.Request) -> httpx.Response:
        reqs = multipart_requests(request)
        self.batches.append(reqs)
        parts = []
        for method, url, body in reqs:
            assert url.startswith(FO_ROOT)
            if method == "POST":
                assert isinstance(body, dict)
                if body.get("OrganizationName") == "fail me":
                    parts.append(
                        (400, {"error": {"message": "An error has occurred.",
                                         "innererror": {"message": "Group does not exist"}}})
                    )  # fmt: skip
                    continue
                self.records[(body["dataAreaId"], body["CustomerAccount"])] = body
                parts.append((201, body))
            elif method == "PATCH":
                self.records[self._key(url)].update(body or {})
                parts.append((204, None))
            else:
                self.records.pop(self._key(url))
                parts.append((204, None))
        return multipart_response(parts)


@pytest.fixture
def fake_fo():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as r:
        fo = FakeFO()
        fo.install(r)
        fo.router = r
        yield fo


def connector(profiles: dict[str, Profile], store: Store):
    def connect(name: str):
        prof = profiles[name]
        client = fo_client(prof) if prof.kind == "fo" else bc_client(prof)
        return prof, client, store

    return connect


async def go(yaml_text: str, store, workdir, tmp_path, profiles, **kw):
    client = DataverseClient(DV, token_provider=FakeTokens(), http2=False)
    try:
        return await run_job(
            load_job(yaml_text),
            profile_name="dv",
            profile=DV,
            store=store,
            client=client,
            options=RunOptions(base_dir=workdir, log_root=tmp_path / "logs", **kw),
            metadata=InMemoryMetadata([]),
            odata_connect=connector(profiles, store),
        )
    finally:
        await client.aclose()


def table(rep, name):
    con = sqlite3.connect(rep.database)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
    finally:
        con.close()


UPSERT_JOB = """
job: customers_to_fo
sources:
  input: {type: csv, path: customers.csv}
steps:
  - name: shaped
    sql: >
      SELECT account AS CustomerAccount, name AS OrganizationName, "limit" AS CreditLimit,
             onetime AS IsOneTimeCustomer FROM input
destinations:
  - type: fo
    name: written
    profile: erp
    entity: customersv3
    from: shaped
    action: upsert
    batch_size: 10
    errors: {mode: redirect, file: out/rejected.csv}
"""


async def test_upsert_with_company_batch_and_redirect(fake_fo, store, workdir, tmp_path):
    erp = fo_profile(company="usmf", allow_writes=True)
    rep = await go(UPSERT_JOB, store, workdir, tmp_path, {"erp": erp})
    d = rep.destinations[0]
    assert d.type == "fo" and d.target == "CustomersV3"
    assert d.counts == {"create": 1, "update": 1} and d.invalid == 1 and d.failed == 1
    assert d.status == "completed_with_errors"
    # One $batch: PATCH C1 (keys left out of the body) and POST C3 (keys included).
    (batch,) = fake_fo.batches
    assert [(m, u.split("/data/")[1]) for m, u, _ in batch] == [
        ("PATCH", "CustomersV3(dataAreaId='usmf',CustomerAccount='C1')"),
        ("POST", "CustomersV3"),
    ]
    assert batch[0][2] == {"OrganizationName": "Contoso", "CreditLimit": 100.0,
                           "IsOneTimeCustomer": "Yes"}  # fmt: skip
    assert batch[1][2]["dataAreaId"] == "usmf" and batch[1][2]["IsOneTimeCustomer"] == "No"
    out = table(rep, "written")
    assert [r["_result"] for r in out] == ["updated", "invalid", "created"]
    assert out[0]["_key"] == "dataAreaId=usmf;CustomerAccount=C1"
    assert "not a number" in out[1]["_error"]
    errs = table(rep, "written_errors")
    assert errs[0]["CustomerAccount"] == "C2" and errs[0]["ErrorCode"] == "INVALID"
    assert (workdir / "out" / "rejected.csv").exists()
    ops = list(csv.DictReader((Path(d.log_dir) / "operations.csv").open(encoding="utf-8")))
    assert {o["result"] for o in ops} == {"updated", "created", "invalid"}
    assert ops[0]["entity"] == "CustomersV3" and ops[0]["profile"] == "erp"
    assert fake_fo.records[("usmf", "C1")]["OrganizationName"] == "Contoso"


async def test_dry_run_plans_without_writes(fake_fo, store, workdir, tmp_path):
    erp = fo_profile(company="usmf")  # read-only is fine for a dry run
    rep = await go(UPSERT_JOB, store, workdir, tmp_path, {"erp": erp}, dry_run=True)
    d = rep.destinations[0]
    assert rep.status == "planned" and d.status == "planned"
    assert d.counts == {"upsert": 2} and d.invalid == 1
    assert not fake_fo.batches
    assert [r["_result"] for r in table(rep, "written")] == [
        "would_upsert",
        "invalid",
        "would_upsert",
    ]


async def test_change_files_of_a_dry_run_and_a_real_run(fake_fo, store, workdir, tmp_path):
    job = UPSERT_JOB.replace("job: customers_to_fo\n", "job: customers_to_fo\nchange_files: true\n")
    erp = fo_profile(company="usmf", allow_writes=True)
    folder = workdir / "output" / "changes"
    plan = await go(job, store, workdir, tmp_path, {"erp": erp}, dry_run=True)
    assert plan.status == "planned" and not fake_fo.batches
    proposed = folder / "customers_to_fo - written (dry run).csv"
    rows = list(csv.DictReader(proposed.open(encoding="utf-8")))
    assert [r["action"] for r in rows] == ["upsert", "upsert"]
    assert "result" not in rows[0]
    assert plan.destinations[0].rejected_rows == 1

    rep = await go(job, store, workdir, tmp_path, {"erp": erp})
    d = rep.destinations[0]
    assert d.change_file == str(folder / "customers_to_fo - written.csv")
    rows = list(csv.DictReader(Path(d.change_file).open(encoding="utf-8")))
    assert [(r["action"], r["CustomerAccount"], r["result"]) for r in rows] == [
        ("upsert", "C1", "ok"),
        ("upsert", "C3", "ok"),
    ]
    assert rows[0]["OrganizationName"] == "Contoso" and rows[0]["error"] == ""
    assert d.rejected_rows == 1 and d.status == "completed_with_errors"
    assert (Path(rep.log_dir) / "changes" / "customers_to_fo - written.csv").exists()


async def test_a_read_only_profile_runs_dry(fake_fo, store, workdir, tmp_path):
    rep = await go(UPSERT_JOB, store, workdir, tmp_path, {"erp": fo_profile(company="usmf")})
    assert rep.dry_run and rep.dry_reason == "read_only" and rep.read_only == ["erp"]
    assert not [c for c in fake_fo.router.calls if c.request.method != "GET"]


async def test_kind_mismatch_is_refused(fake_fo, store, workdir, tmp_path):
    job = UPSERT_JOB.replace("type: fo", "type: bc")
    with pytest.raises(JobRefused, match="is type bc but profile 'erp'"):
        await go(job, store, workdir, tmp_path, {"erp": fo_profile(allow_writes=True)})


async def test_errors_fail_stops_and_reports_inner_message(fake_fo, store, workdir, tmp_path):
    (workdir / "customers.csv").write_text(
        "account,name,limit,onetime\nC5,fail me,1,no\nC6,Later,2,no\n", encoding="utf-8"
    )
    job = UPSERT_JOB.replace("errors: {mode: redirect, file: out/rejected.csv}", "batch_size: 1")
    job = job.replace("    batch_size: 10\n", "")
    erp = fo_profile(company="usmf", allow_writes=True)
    fake_fo.router.post(FO_ROOT + "CustomersV3").respond(
        400,
        json={"error": {"message": "An error has occurred.",
                        "innererror": {"message": "Group does not exist"}}},
    )  # fmt: skip
    rep = await go(job, store, workdir, tmp_path, {"erp": erp})
    assert rep.status != "ok"
    assert "Group does not exist" in rep.errors[0]
    assert [r["_result"] for r in table(rep, "written")] == ["failed", "not_sent"]


async def test_fo_source_to_bc_destination(fake_fo, store, workdir, tmp_path):
    r = fake_fo.router
    r.get(BC_ROOT + "$metadata").respond(200, text=BC_METADATA)
    r.get(BC_ROOT + "companies").respond(
        200, json={"value": [{"id": COMPANY_ID, "name": "CONTOSO"}]}
    )
    posted = []

    def bc_batch(request):
        body = json_body(request)
        posted.extend(body["requests"])
        return httpx.Response(
            200,
            json={"responses": [{"id": x["id"], "status": 201, "body": {"id": "x"}}
                                for x in body["requests"]]},
        )  # fmt: skip

    r.post(BC_ROOT + "$batch").mock(side_effect=bc_batch)
    job = """
job: fo_to_bc
sources:
  custs:
    type: fo
    profile: erp
    entity: CustomersV3
    select: [CustomerAccount, OrganizationName]
    filter: dataAreaId eq 'usmf'
destinations:
  - type: bc
    profile: fin
    entity: customers
    from: custs
    action: create
    columns: {number: CustomerAccount, displayName: OrganizationName}
"""
    fake_fo.records[("usmf", "C2")] = {"dataAreaId": "usmf", "CustomerAccount": "C2",
                                       "OrganizationName": "Fabrikam"}  # fmt: skip
    profiles = {"erp": fo_profile(), "fin": bc_profile(allow_writes=True)}
    rep = await go(job, store, workdir, tmp_path, profiles)
    assert rep.status == "ok", rep.errors
    assert rep.sources["custs"]["rows"] == 2
    assert [p["url"] for p in posted] == [f"{COMPANY}customers"] * 2
    assert posted[1]["body"] == {"number": "C2", "displayName": "Fabrikam"}
    assert rep.destinations[0].counts == {"create": 2}


async def test_fo_sql_source_and_delete(fake_fo, store, workdir, tmp_path):
    fake_fo.records[("usmf", "C9")] = {"dataAreaId": "usmf", "CustomerAccount": "C9",
                                       "OrganizationName": "Gone", "CreditLimit": 0}  # fmt: skip
    job = """
job: cleanup
sources:
  zero:
    type: fo
    sql: SELECT dataAreaId, CustomerAccount FROM CustomersV3 WHERE CreditLimit = 0
destinations:
  - type: fo
    entity: CustomersV3
    from: zero
    action: delete
"""
    erp = fo_profile(allow_writes=True)
    client = DataverseClient(DV, token_provider=FakeTokens(), http2=False)
    try:
        rep = await run_job(
            load_job(job),
            profile_name="erp",
            profile=erp,
            store=store,
            client=client,
            options=RunOptions(base_dir=workdir, log_root=tmp_path / "logs"),
            metadata=InMemoryMetadata([]),
            odata_connect=connector({"erp": erp}, store),
        )
    finally:
        await client.aclose()
    assert rep.status == "ok", rep.errors
    # The SQL filter ran on the server; the fake returns everything, so the delete
    # covers what the source read.
    assert rep.destinations[0].counts["delete"] >= 1
    assert ("usmf", "C9") not in fake_fo.records


async def test_validate_checks_fields_and_keys(store, workdir):
    ents = {e.name.lower(): e for e in parse_csdl(FO_METADATA)}

    async def entity_of(profile, kind, name):
        return ents.get(name.lower())

    job = load_job(
        """
job: v
profile: erp
sources:
  input: {type: csv, path: customers.csv}
  more: {type: fo, entity: CustomersV3, select: [CustomerAccount, Bogus]}
destinations:
  - type: fo
    name: w
    entity: CustomersV3
    from: input
    action: update
    columns: {OrganizationName: name, CreatedDateTime: name}
  - type: fo
    entity: VendorsV2
    from: input
    action: create
    columns: {Name: name}
"""
    )
    found = [str(f) for f in await validate_job(job, base_dir=workdir, odata_entity_of=entity_of)]
    assert any("CustomersV3 has no field 'Bogus'" in f for f in found)
    assert any("key field(s) not written: CustomerAccount" in f for f in found)
    assert any("read-only field(s) written: CreatedDateTime" in f for f in found)
    assert any("no entity 'VendorsV2'" in f for f in found)


async def test_unchanged_dataverse_preflight(store, workdir, tmp_path):
    """A job with only fo parts runs on a read-only Dataverse job profile."""
    job = """
job: readonly
sources:
  c: {type: fo, profile: erp, entity: CustomerGroups}
"""
    with respx.mock(assert_all_mocked=True) as r:
        r.get(FO_ROOT + "$metadata").respond(200, text=FO_METADATA)
        r.get(url__startswith=FO_ROOT + "CustomerGroups").mock(
            side_effect=lambda req: (
                httpx.Response(
                    200, json={"value": [{"CustomerGroupId": "10", "Description": "Retail"}]}
                )
                if query(req) == {}
                else httpx.Response(400)
            )
        )
        rep = await go(job, store, workdir, tmp_path, {"erp": fo_profile()})
    assert rep.status == "ok", rep.errors
    assert table(rep, "c")[0]["Description"] == "Retail"


async def test_fo_source_streams_pages_and_resumes_from_the_next_link(
    fake_fo, store, workdir, tmp_path, monkeypatch
):
    from d365tool.jobs import control as control_mod
    from d365tool.jobs.control import StoreRunControl
    from d365tool.jobs.runner import JobRunner

    monkeypatch.setattr(control_mod, "POLL_S", 0.0)
    for i in range(2, 6):
        fake_fo.records[("usmf", f"C{i}")] = {"dataAreaId": "usmf", "CustomerAccount": f"C{i}"}
    asked: list[int] = []

    def paged(request: httpx.Request) -> httpx.Response:
        skip = int(request.url.params.get("$skiptoken", "0"))
        asked.append(skip)
        recs = list(fake_fo.records.values())
        body: dict = {"value": recs[skip : skip + 2]}
        if skip + 2 < len(recs):
            body["@odata.nextLink"] = f"{FO_ROOT}CustomersV3?$skiptoken={skip + 2}"
        return httpx.Response(200, json=body)

    monkeypatch.setattr(fake_fo, "get_all", paged)
    fake_fo.router.routes.clear()
    fake_fo.install(fake_fo.router)
    job = load_job(
        "job: pages\nsources:\n  custs:\n    type: fo\n    profile: erp\n"
        "    entity: CustomersV3\n    select: [CustomerAccount]\n"
    )
    ctl = StoreRunControl.start(store, "job", "pages")
    original = JobRunner.gate

    async def gate(self, node):
        if node == "source:custs/batch:3" and not asked.count(-1):
            asked.append(-1)
            ctl.command("stop")
        return await original(self, node)

    monkeypatch.setattr(JobRunner, "gate", gate)

    async def run(**kw):
        client = DataverseClient(DV, token_provider=FakeTokens(), http2=False)
        try:
            return await run_job(
                job,
                profile_name="dv",
                profile=DV,
                store=store,
                client=client,
                options=RunOptions(base_dir=workdir, log_root=tmp_path / "logs"),
                metadata=InMemoryMetadata([]),
                odata_connect=connector({"erp": fo_profile(company="usmf")}, store),
                **kw,
            )
        finally:
            await client.aclose()

    rep = await run(control=ctl)
    assert rep.status == "stopped" and asked == [0, 2, -1]
    again = await run(resume_from=rep.run_id)
    assert again.status == "ok", again.errors
    assert asked == [0, 2, -1, 4], "the resumed read starts at the stored next link"
    assert [r["CustomerAccount"] for r in table(again, "custs")] == [f"C{i}" for i in range(1, 6)]
    assert again.sources["custs"]["rows"] == 5
