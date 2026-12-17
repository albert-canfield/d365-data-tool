from __future__ import annotations

import csv
import json
import uuid

import httpx
import pytest
import respx

from d365tool.config import Profile
from d365tool.write import (
    WriteGuardError,
    WriteSpec,
    WriteSpecError,
    execute_plan,
    plan_write,
    resume_run,
)

from .conftest import BASE

CREATE_URL = BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple"
UPDATE_URL = BASE + "contacts/Microsoft.Dynamics.CRM.UpdateMultiple"


def ok_create(request: httpx.Request) -> httpx.Response:
    targets = json.loads(request.content)["Targets"]
    if any(t.get("lastname") == "BAD" for t in targets):
        return httpx.Response(
            400, json={"error": {"code": "0x80040237", "message": "Duplicate record"}}
        )
    return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})


def rows(n: int) -> list[dict]:
    return [{"lastname": f"n{i}", "Gender": "female"} for i in range(1, n + 1)]


def spec(**kw) -> WriteSpec:
    base = {
        "entity": "contact",
        "action": "create",
        "columns": {"lastname": "lastname", "Gender": "gendercode"},
    }
    return WriteSpec.model_validate({**base, **kw})


def read_csv(path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


async def plan(store, client, metadata, data, s, **kw):
    return await plan_write(
        data, s, store=store, profile_name="dev", client=client, metadata=metadata, **kw
    )


@respx.mock
async def test_dry_run_then_execute_writes_logs(store, client, metadata, profile, tmp_path):
    route = respx.post(CREATE_URL).mock(side_effect=ok_create)
    async with client:
        p = await plan(store, client, metadata, rows(5), spec(options={"batch_size": 2}))
        assert route.call_count == 0
        assert p.counts["create"] == 5 and p.batches == 3 and p.invalid_count == 0
        assert p.samples[0]["target"] == {
            "@odata.type": "Microsoft.Dynamics.CRM.contact",
            "lastname": "n1",
            "gendercode": 2,
        }
        result = await execute_plan(
            p.id,
            client=client,
            store=store,
            profile_name="dev",
            profile=profile,
            log_root=tmp_path / "logs",
        )
        with pytest.raises(WriteGuardError, match="already ran"):
            await execute_plan(
                p.id, client=client, store=store, profile_name="dev", profile=profile
            )
    assert result.status == "ok" and result.counts == {"created": 5}
    assert route.call_count == 3
    folder = tmp_path / "logs" / "contact" / str(result.run_id)
    assert result.log_dir == str(folder)
    ops = read_csv(folder / "operations.csv")
    assert len(ops) == 5
    assert set(ops[0]) == {
        "timestamp",
        "run_id",
        "profile",
        "entity",
        "action",
        "match_key",
        "record_id",
        "result",
        "http_status",
        "retries",
        "duration_ms",
        "message",
    }
    assert {o["result"] for o in ops} == {"created"}
    assert all(uuid.UUID(o["record_id"]) for o in ops)
    assert ops[0]["profile"] == "dev" and ops[0]["entity"] == "contact"
    assert read_csv(folder / "rejected.csv") == []
    summary = read_csv(folder / "summary.csv")[0]
    assert summary["created"] == "5" and summary["status"] == "ok"
    assert summary["rows_read"] == "5" and summary["failed"] == "0"
    assert "finished: ok" in (folder / "run.log").read_text()
    run = store.get_run(result.run_id)
    assert run["status"] == "ok" and run["rows_written"] == 5
    assert store.completed_batches(result.run_id) == {0, 1, 2}


@respx.mock
async def test_expired_plan_refused(store, client, metadata, profile):
    async with client:
        p = await plan(store, client, metadata, rows(1), spec(), now=lambda: 1000.0)
        assert p.expires_at == 1900.0
        with pytest.raises(WriteGuardError, match="expired"):
            await execute_plan(
                p.id,
                client=client,
                store=store,
                profile_name="dev",
                profile=profile,
                now=lambda: 1900.0,
            )
    assert store.list_runs() == []


@respx.mock
async def test_allow_writes_guard(store, client, metadata):
    route = respx.post(CREATE_URL).mock(side_effect=ok_create)
    read_only = Profile(url="https://org.crm.dynamics.com")
    async with client:
        p = await plan(store, client, metadata, rows(1), spec())
        with pytest.raises(WriteGuardError, match="read-only"):
            await execute_plan(
                p.id, client=client, store=store, profile_name="dev", profile=read_only
            )
        with pytest.raises(WriteGuardError, match="No plan"):
            await execute_plan(
                "nope", client=client, store=store, profile_name="dev", profile=read_only
            )
    assert route.call_count == 0
    assert store.list_runs() == []


@respx.mock
async def test_fail_mode_refuses_invalid_rows_and_max_records(store, client, metadata, profile):
    data = rows(3)
    data[1]["Gender"] = "robot"
    async with client:
        p = await plan(store, client, metadata, data, spec())
        assert p.invalid_count == 1 and p.invalid[0].row == 2
        with pytest.raises(WriteGuardError, match="1 invalid rows"):
            await execute_plan(
                p.id, client=client, store=store, profile_name="dev", profile=profile
            )
        with pytest.raises(WriteSpecError, match="max_records=2"):
            await plan(store, client, metadata, rows(3), spec(options={"max_records": 2}))


@respx.mock
async def test_redirect_writes_rejected_csv(store, client, metadata, profile, tmp_path):
    respx.post(CREATE_URL).mock(side_effect=ok_create)
    data = rows(4)
    data[0]["Gender"] = "robot"  # invalid before sending
    data[2]["lastname"] = "BAD"  # rejected by the service
    async with client:
        p = await plan(
            store,
            client,
            metadata,
            data,
            spec(errors={"mode": "redirect"}, options={"concurrency": 1}),
        )
        result = await execute_plan(
            p.id,
            client=client,
            store=store,
            profile_name="dev",
            profile=profile,
            log_root=tmp_path,
        )
    assert result.status == "completed_with_errors"
    assert result.counts == {"created": 2, "failed": 2}
    folder = tmp_path / "contact" / str(result.run_id)
    rejected = read_csv(folder / "rejected.csv")
    assert rejected == [
        {
            "lastname": "n1",
            "Gender": "robot",
            "error_code": "UNKNOWN_OPTION",
            "error_message": "gendercode: unknown option 'robot'; valid: Male (1), Female (2)",
        },
        {
            "lastname": "BAD",
            "Gender": "female",
            "error_code": "0x80040237",
            "error_message": "Duplicate record",
        },
    ]
    ops = read_csv(folder / "operations.csv")
    assert sorted(o["result"] for o in ops) == ["created", "created", "failed", "failed"]
    bad = next(o for o in ops if o["http_status"] == "400")
    assert bad["message"] == "0x80040237: Duplicate record"


@respx.mock
async def test_fail_mode_stops_after_first_failed_batch(store, client, metadata, profile, tmp_path):
    route = respx.post(CREATE_URL).mock(side_effect=ok_create)
    data = rows(6)
    data[0]["lastname"] = "BAD"
    async with client:
        p = await plan(
            store, client, metadata, data, spec(options={"batch_size": 2, "concurrency": 1})
        )
        result = await execute_plan(
            p.id,
            client=client,
            store=store,
            profile_name="dev",
            profile=profile,
            log_root=tmp_path,
        )
    assert result.status == "failed"
    assert result.counts == {"created": 1, "failed": 1}
    assert route.call_count == 3  # the batch of 2, then each half
    assert store.completed_batches(result.run_id) == {0}


@respx.mock
async def test_resume_skips_completed_batches(store, client, metadata, profile, tmp_path):
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("process killed")
        return ok_create(request)

    route = respx.post(CREATE_URL).mock(side_effect=flaky)
    async with client:
        p = await plan(
            store, client, metadata, rows(6), spec(options={"batch_size": 2, "concurrency": 1})
        )
        with pytest.raises(RuntimeError):
            await execute_plan(
                p.id,
                client=client,
                store=store,
                profile_name="dev",
                profile=profile,
                log_root=tmp_path,
            )
        run_id = store.list_runs()[0]["id"]
        assert store.get_run(run_id)["status"] == "interrupted"
        assert store.completed_batches(run_id) == {0}
        result = await resume_run(
            run_id, client=client, store=store, profile_name="dev", profile=profile
        )
        with pytest.raises(WriteGuardError, match="already finished"):
            await resume_run(
                run_id, client=client, store=store, profile_name="dev", profile=profile
            )
    assert result.run_id == run_id and result.status == "ok"
    assert result.counts == {"created": 6}
    assert route.call_count == 4  # 1 ok + 1 crashed + 2 on resume
    sent = [json.loads(c.request.content)["Targets"][0]["lastname"] for c in route.calls]
    assert sent == ["n1", "n3", "n3", "n5"]
    folder = tmp_path / "contact" / str(run_id)
    ops = read_csv(folder / "operations.csv")
    assert [o["result"] for o in ops] == ["created"] * 6
    assert "resuming run" in (folder / "run.log").read_text()


@respx.mock
async def test_match_fields_prelookup(store, client, metadata, profile, tmp_path):
    found = "33333333-3333-3333-3333-333333333333"
    lookup = respx.get(BASE + "contacts").respond(
        json={"value": [{"contactid": found, "emailaddress1": "A@X.com"}]}
    )
    update = respx.post(UPDATE_URL).respond(204)
    create = respx.post(CREATE_URL).mock(side_effect=ok_create)
    data = [
        {"emailaddress1": "a@x.com", "lastname": "A"},
        {"emailaddress1": "b@x.com", "lastname": "B"},
    ]
    s = WriteSpec(entity="contact", action="upsert", match={"fields": ["emailaddress1"]})
    async with client:
        p = await plan(store, client, metadata, data, s)
        assert p.counts == {"create": 1, "update": 1, "upsert": 0, "delete": 0}
        params = lookup.calls[0].request.url.params
        assert params["$filter"] == "(emailaddress1 eq 'a@x.com') or (emailaddress1 eq 'b@x.com')"
        assert params["$select"] == "contactid,emailaddress1"
        result = await execute_plan(
            p.id,
            client=client,
            store=store,
            profile_name="dev",
            profile=profile,
            log_root=tmp_path,
        )
        upd = WriteSpec(entity="contact", action="update", match={"fields": ["emailaddress1"]})
        p2 = await plan(store, client, metadata, data, upd)
    assert result.counts == {"created": 1, "updated": 1}
    assert json.loads(update.calls[0].request.content)["Targets"] == [
        {
            "@odata.type": "Microsoft.Dynamics.CRM.contact",
            "contactid": found,
            "emailaddress1": "a@x.com",
            "lastname": "A",
        }
    ]
    assert json.loads(create.calls[0].request.content)["Targets"][0]["emailaddress1"] == "b@x.com"
    assert p2.counts["update"] == 1
    assert p2.invalid[0].row == 2 and p2.invalid[0].code == "NOT_FOUND"


@respx.mock
async def test_update_rows_with_only_a_key_are_skipped(store, client, metadata):
    route = respx.post(UPDATE_URL).respond(204)
    data = [
        {"contactid": str(uuid.uuid4()), "lastname": "kept"},
        {"contactid": str(uuid.uuid4()), "lastname": ""},
    ]
    s = spec(
        action="update",
        match={"primary_key": "contactid"},
        columns={"contactid": "contactid", "lastname": "lastname"},
    )
    async with client:
        p = await plan(store, client, metadata, data, s)
    assert p.counts.get("update") == 1
    assert p.skipped_count == 1 and p.skipped[0].code == "NO_CHANGES"
    assert route.call_count == 0
