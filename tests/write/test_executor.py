from __future__ import annotations

import asyncio
import json
import uuid

import httpx
import respx

from d365tool.write.aimd import AIMD
from d365tool.write.executor import Executor, make_batches
from d365tool.write.payloads import Record, Target
from d365tool.write.spec import Action

from .conftest import BASE

T = Target(logical_name="contact", entity_set="contacts", primary_id="contactid")
CREATE_URL = BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple"


def records(n: int, bad: set[int] = frozenset()) -> list[Record]:
    return [
        Record(row=i, op=Action.CREATE, body={"lastname": "BAD" if i in bad else f"n{i}"})
        for i in range(1, n + 1)
    ]


def create_multiple_handler(request: httpx.Request) -> httpx.Response:
    targets = json.loads(request.content)["Targets"]
    if any(t["lastname"] == "BAD" for t in targets):
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": "0x80044331",
                    "message": "A validation error occurred. The length of 'lastname' exceeded.",
                }
            },
        )
    return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})


@respx.mock
async def test_split_isolates_one_bad_row_of_100(client):
    route = respx.post(CREATE_URL).mock(side_effect=create_multiple_handler)
    logs: list[str] = []
    async with client:
        ex = Executor(client, T, AIMD(start=1, maximum=1), log=logs.append)
        outs = await ex.run_batch(records(100, bad={37}))
    failed = [o for o in outs if o.result == "failed"]
    assert len(outs) == 100
    assert [o.rec.row for o in failed] == [37]
    assert failed[0].status == 400 and failed[0].code == "0x80044331"
    assert sum(o.result == "created" for o in outs) == 99
    assert all(o.record_id for o in outs if o.result == "created")
    # One full attempt plus two halves per level down to a single record.
    assert route.call_count <= 1 + 2 * 7
    assert any("splitting into 50 + 50" in m for m in logs)


@respx.mock
async def test_fallback_to_batch_when_xmultiple_unsupported(client):
    unsupported = respx.post(CREATE_URL).respond(
        400,
        json={
            "error": {
                "code": "0x80040265",
                "message": "The 'CreateMultiple' method does not support entities of type "
                "'contact'. MessageProcessorCache returned MessageProcessor.Empty.",
            }
        },
    )

    def batch_handler(request: httpx.Request) -> httpx.Response:
        n = request.content.decode().count("POST /api/data/v9.2/contacts HTTP/1.1")
        parts = "".join(
            "--r\r\nContent-Type: application/http\r\nContent-Transfer-Encoding: binary\r\n\r\n"
            "HTTP/1.1 204 No Content\r\n"
            f"OData-EntityId: {BASE}contacts({uuid.UUID(int=i + 1)})\r\n\r\n"
            for i in range(n)
        )
        return httpx.Response(
            200,
            headers={"Content-Type": "multipart/mixed; boundary=r"},
            content=(parts + "--r--\r\n").encode(),
        )

    batch = respx.post(BASE + "$batch").mock(side_effect=batch_handler)
    logs: list[str] = []
    recs = records(4)
    async with client:
        ex = Executor(client, T, AIMD(start=1, maximum=1), log=logs.append)
        first = await ex.run_batch(recs[:2])
        second = await ex.run_batch(recs[2:])
    assert unsupported.call_count == 1
    assert batch.call_count == 2
    assert [o.result for o in first + second] == ["created"] * 4
    assert first[0].record_id == str(uuid.UUID(int=1))
    assert ex.use_batch == {Action.CREATE}
    assert any("isn't supported" in m for m in logs)


def test_aimd_increase_and_single_halving():
    a = AIMD(start=4, maximum=10)
    for _ in range(4):
        a.on_success()
    assert a.limit == 5
    epoch = a.epoch
    a.on_throttle(epoch)
    a.on_throttle(epoch)  # same window: ignored
    assert a.limit == 2 and a.decreases == 1
    a.on_throttle(a.epoch)
    assert a.limit == 1
    a.on_throttle(a.epoch)
    assert a.limit == 1
    fixed = AIMD.from_option(8)
    fixed.on_throttle()
    fixed.on_success()
    assert fixed.limit == 8 and not fixed.adaptive


@respx.mock
async def test_aimd_backs_off_on_429_and_counts_waits(client, sleeps):
    calls = {"n": 0, "concurrent": 0, "peak": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        n = calls["n"]
        calls["concurrent"] += 1
        calls["peak"] = max(calls["peak"], calls["concurrent"])
        await asyncio.sleep(0)
        calls["concurrent"] -= 1
        if n in (3, 4, 5):
            return httpx.Response(429, headers={"Retry-After": "7"})
        return create_multiple_handler(request)

    respx.post(CREATE_URL).mock(side_effect=handler)
    aimd = AIMD(start=8, maximum=8)
    recs = records(40)
    async with client:
        ex = Executor(client, T, aimd)
        client.on_retry = ex.on_retry
        batches = make_batches(recs, 5)
        results = await asyncio.gather(*(ex.run_batch(b) for b in batches))
    outs = [o for r in results for o in r]
    assert all(o.result == "created" for o in outs)
    assert ex.throttled == 3
    assert ex.throttle_wait == 21.0
    assert sleeps.count(7.0) == 3
    assert aimd.decreases >= 1 and aimd.limit < 8
    assert sum(o.retries for o in outs) == 15  # 3 retried requests x 5 records
    assert calls["peak"] <= 8


@respx.mock
async def test_batch_parts_throttled_are_retried(client, sleeps):
    responses = [
        "HTTP/1.1 204 No Content\r\n\r\n|HTTP/1.1 429 Too Many Requests\r\nRetry-After: 3\r\n\r\n",
        "HTTP/1.1 204 No Content\r\n\r\n",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        statuses = responses.pop(0).split("|")
        body = "".join(
            "--r\r\nContent-Type: application/http\r\nContent-Transfer-Encoding: binary\r\n\r\n" + s
            for s in statuses
        )
        return httpx.Response(
            200,
            headers={"Content-Type": "multipart/mixed; boundary=r"},
            content=(body + "--r--\r\n").encode(),
        )

    route = respx.post(BASE + "$batch").mock(side_effect=handler)
    id1, id2 = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))
    recs = [
        Record(row=1, op=Action.DELETE, record_id=id1),
        Record(row=2, op=Action.DELETE, record_id=id2),
    ]
    async with client:
        ex = Executor(client, T, AIMD(start=2, maximum=2), sleep=client._sleep)
        outs = await ex.run_batch(recs)
    assert route.call_count == 2
    assert id2 in route.calls[1].request.content.decode()
    assert id1 not in route.calls[1].request.content.decode()
    assert [o.result for o in outs] == ["deleted", "deleted"]
    assert sleeps == [3.0] and ex.throttle_wait == 3.0
