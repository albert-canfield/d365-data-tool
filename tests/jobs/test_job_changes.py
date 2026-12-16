from __future__ import annotations

import json

import httpx
import pytest
import respx
from connfixtures import BASE, C1, C2, C3, go, metadata, table

from d365tool.jobs.runner import delta_key

JOB = """
job: contact-sync
sources:
  contacts:
    type: dataverse_changes
    entity: contact
    columns: [firstname, parentcustomerid]
steps:
  - name: summary
    sql: |
      SELECT contactid, firstname, parentcustomerid FROM contacts
  - name: gone
    sql: SELECT id FROM contacts__deleted
destinations:
  - type: csv
    from: summary
    path: out.csv
"""
DELTA1 = BASE + "contacts?$select=contactid,firstname,_parentcustomerid_value&$deltatoken=t1"
DELTA2 = BASE + "contacts?$select=contactid,firstname,_parentcustomerid_value&$deltatoken=t2"


class FakeTracking:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.expire = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        p = request.url.params
        assert "odata.track-changes" in request.headers["prefer"]
        if p.get("$deltatoken") == "t1":
            if self.expire:
                return httpx.Response(
                    400, json={"error": {"code": "0x80044352", "message": "token has expired"}}
                )
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"contactid": C2, "firstname": "Bea2", "_parentcustomerid_value": None},
                        {
                            "@odata.context": BASE + "$metadata#contacts/$deletedEntity",
                            "id": C3,
                            "reason": "deleted",
                        },
                    ],
                    "@odata.deltaLink": DELTA2,
                },
            )
        if p.get("$skiptoken") == "2":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"contactid": C3, "firstname": "Cal", "_parentcustomerid_value": None}
                    ],
                    "@odata.deltaLink": DELTA1,
                },
            )
        assert p["$select"] == "contactid,firstname,_parentcustomerid_value"
        return httpx.Response(
            200,
            json={
                "value": [
                    {"contactid": C1, "firstname": "Ann", "_parentcustomerid_value": C2},
                    {"contactid": C2, "firstname": "Bea", "_parentcustomerid_value": None},
                ],
                "@odata.nextLink": BASE + "contacts?$skiptoken=2",
            },
        )


@pytest.fixture
def tracking():
    fake = FakeTracking()
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(url__startswith=BASE + "contacts").mock(side_effect=fake)
        yield fake


@pytest.fixture
def workdir(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    return d


KEY = delta_key("dev", "contact-sync", "contacts")


async def test_first_full_read_then_changes(store, client, workdir, tmp_path, tracking):
    # A dry run reads but never stores the token.
    rep = await go(JOB, store, client, workdir, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert rep.sources["contacts"]["delta_token"] == "not saved (dry run)"
    assert store.kv_get(KEY) is None

    rep = await go(JOB, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    rows = table(rep, "contacts")
    assert [r["contactid"] for r in rows] == [C1, C2, C3]
    assert rows[0]["parentcustomerid"] == C2
    assert rep.sources["contacts"]["mode"] == "full" and rep.sources["contacts"]["pages"] == 2
    assert table(rep, "contacts__deleted") == []
    saved = json.loads(store.kv_get(KEY))
    assert saved["link"] == DELTA1 and saved["entity"] == "contact"

    rep = await go(JOB, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    assert str(tracking.requests[-1].url) == DELTA1
    assert table(rep, "contacts") == [
        {"contactid": C2, "firstname": "Bea2", "parentcustomerid": None}
    ]
    assert table(rep, "gone") == [{"id": C3}]
    assert rep.sources["contacts"]["mode"] == "changes"
    assert json.loads(store.kv_get(KEY))["link"] == DELTA2


async def test_token_kept_when_job_fails_and_full_resets(
    store, client, workdir, tmp_path, tracking
):
    store.kv_set(
        KEY,
        json.dumps(
            {"entity": "contact", "columns": ["firstname", "parentcustomerid"], "link": DELTA1}
        ),
    )
    bad = JOB.replace("SELECT id FROM contacts__deleted", "SELECT nope FROM contacts__deleted")
    rep = await go(bad, store, client, workdir, tmp_path)
    assert rep.status == "failed"
    assert rep.sources["contacts"]["delta_token"] == "not saved (the job did not succeed)"
    assert json.loads(store.kv_get(KEY))["link"] == DELTA1

    rep = await go(JOB, store, client, workdir, tmp_path, full=True)
    assert rep.status == "ok" and rep.sources["contacts"]["mode"] == "full"
    assert "deltatoken" not in str(tracking.requests[-2].url)


async def test_changed_columns_or_expired_token_read_everything(
    store, client, workdir, tmp_path, tracking
):
    store.kv_set(KEY, json.dumps({"entity": "contact", "columns": ["firstname"], "link": DELTA1}))
    rep = await go(JOB, store, client, workdir, tmp_path)
    assert rep.sources["contacts"]["mode"] == "full"
    assert any("columns changed" in w for w in rep.warnings)

    tracking.expire = True
    rep = await go(JOB, store, client, workdir, tmp_path)
    assert rep.status == "ok"
    assert rep.sources["contacts"]["mode"] == "full (token expired)"
    assert any("expired" in w for w in rep.warnings)

    strict = JOB.replace("entity: contact", "entity: contact\n    on_expired: error")
    rep = await go(strict, store, client, workdir, tmp_path)
    assert rep.status == "failed" and "--full" in rep.errors[0]


async def test_entity_without_change_tracking_fails_clearly(store, client, workdir, tmp_path):
    job = JOB.replace("entity: contact", "entity: account").replace(
        "columns: [firstname, parentcustomerid]", "columns: [name]"
    )
    job = job.split("steps:")[0] + "destinations: []\n"
    rep = await go(job, store, client, workdir, tmp_path)
    assert rep.status == "failed"
    assert "change tracking is not enabled on account" in rep.errors[0]


async def test_unknown_tracking_flag_warns_and_reads(store, client, workdir, tmp_path, tracking):
    meta = metadata()
    meta.get_entity("contact").change_tracking_enabled = None
    rep = await go(JOB, store, client, workdir, tmp_path, meta=meta)
    assert rep.status == "ok"
    assert any("doesn't say whether contact tracks changes" in w for w in rep.warnings)
