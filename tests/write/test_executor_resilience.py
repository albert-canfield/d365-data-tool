"""A `$batch` refused as a whole is halved down to the bad request; parts answered 502 / 504
are sent again."""

from __future__ import annotations

import uuid

import httpx
import respx

from d365tool.write.aimd import AIMD
from d365tool.write.executor import Executor
from d365tool.write.payloads import Record, Target
from d365tool.write.spec import Action

from .batchfake import BatchFake, parse_parts
from .conftest import BASE

T = Target(logical_name="contact", entity_set="contacts", primary_id="contactid")
BAD = str(uuid.UUID(int=3))


def deletes(n: int) -> list[Record]:
    return [Record(row=i, op=Action.DELETE, record_id=str(uuid.UUID(int=i))) for i in range(n)]


@respx.mock
async def test_a_refused_batch_is_halved_until_the_bad_request_is_alone(client):
    fake = BatchFake()
    sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        parts = parse_parts(request)
        sizes.append(len(parts))
        if any(BAD in p.path for p in parts):
            return httpx.Response(400, json={"error": {"code": "0x80040203", "message": "bad"}})
        return fake(request)

    respx.post(BASE + "$batch").mock(side_effect=handler)
    async with client:
        ex = Executor(client, T, AIMD(start=1, maximum=1))
        outs = await ex.run_batch(deletes(8))
    assert [o.result for o in outs].count("deleted") == 7
    bad = next(o for o in outs if o.result == "failed")
    assert bad.rec.record_id == BAD and bad.status == 400 and bad.code == "0x80040203"
    assert sizes == [8, 4, 2, 2, 1, 1, 4]


@respx.mock
async def test_parts_answered_502_or_504_are_sent_again(client, sleeps):
    answers = iter([[204, 502, 504], [204, 204]])

    def handler(request: httpx.Request) -> httpx.Response:
        statuses = iter(next(answers))
        return BatchFake(handler=lambda p: (next(statuses), {}, None))(request)

    respx.post(BASE + "$batch").mock(side_effect=handler)
    async with client:
        ex = Executor(client, T, AIMD(start=1, maximum=1), sleep=client._sleep)
        outs = await ex.run_batch(deletes(3))
    assert [o.result for o in outs] == ["deleted", "deleted", "deleted"]
    assert len(sleeps) == 1
