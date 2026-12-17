"""The change check: If-Match / If-None-Match on each `$batch` request, 412 -> changed."""

from __future__ import annotations

import respx

from d365tool.write.aimd import AIMD
from d365tool.write.executor import ALREADY_WRITTEN, CHANGED, Executor, make_batches
from d365tool.write.payloads import Record, Target, batch_request
from d365tool.write.spec import Action

from .batchfake import BatchFake
from .conftest import BASE

T = Target(logical_name="account", entity_set="accounts", primary_id="accountid")
ID1 = "a1000000-0000-0000-0000-000000000001"
ID2 = "a1000000-0000-0000-0000-000000000002"
ID3 = "a1000000-0000-0000-0000-000000000003"


def rec(row: int, rid: str, op: Action = Action.UPDATE, **kw) -> Record:
    body = {} if op == Action.DELETE else {"creditlimit": 100 * row}
    return Record(row=row, op=op, record_id=rid, body=body, batch_only=True, **kw)


def test_batch_requests_carry_the_version():
    _, _, h, _ = batch_request(T, rec(1, ID1, etag='W/"7"'))
    assert h == {"If-Match": 'W/"7"'}
    _, _, h, _ = batch_request(T, rec(1, ID1))
    assert h == {"If-Match": "*"}
    _, _, h, _ = batch_request(T, rec(1, ID1, Action.UPSERT, etag='W/"7"'))
    assert h == {"If-Match": 'W/"7"'}
    _, _, h, _ = batch_request(T, rec(1, ID1, Action.UPSERT, if_none_match=True))
    assert h == {"If-None-Match": "*"}
    _, _, h, _ = batch_request(T, rec(1, ID1, Action.UPSERT))
    assert h == {}
    method, _, h, _ = batch_request(T, rec(1, ID1, Action.DELETE, etag='W/"7"'))
    assert method == "DELETE" and h == {"If-Match": 'W/"7"'}
    # Checked and unchecked records never share a batch.
    plain = Record(row=9, op=Action.UPDATE, record_id=ID3, body={"name": "x"})
    batches = make_batches([rec(1, ID1, etag="a"), plain, rec(2, ID2, etag="b")], 10)
    assert [[r.row for r in b] for b in batches] == [[9], [1, 2]]


def _refuse(ids: set[str], status: int = 412):
    def handler(p):
        if any(i in p.path for i in ids):
            return status, {}, {"error": {"code": "0x80060882", "message": "version mismatch"}}
        return 204, {}, None

    return handler


@respx.mock
async def test_412_inside_a_batch_is_changed_since_review_not_failed(client):
    fake = BatchFake(handler=_refuse({ID2}))
    respx.post(BASE + "$batch").mock(side_effect=fake)
    async with client:
        ex = Executor(client, T, AIMD(start=1, maximum=1))
        outs = await ex.run_batch(
            [rec(1, ID1, etag='W/"1"'), rec(2, ID2, etag='W/"2"'), rec(3, ID3, etag='W/"3"')]
        )
    assert [o.result for o in outs] == ["updated", CHANGED, "updated"]
    assert outs[1].status == 412 and "changed since it was read" in outs[1].message
    assert [p.headers["If-Match"] for p in fake.parts] == ['W/"1"', 'W/"2"', 'W/"3"']
    assert fake.calls == 1, "a refused record is not sent again"


@respx.mock
async def test_412_of_a_single_request_batch(client):
    fake = BatchFake(handler=_refuse({ID1}))
    respx.post(BASE + "$batch").mock(side_effect=fake)
    async with client:
        ex = Executor(client, T, AIMD(start=1, maximum=1))
        outs = await ex.run_batch([rec(1, ID1, Action.UPSERT, if_none_match=True)])
    assert outs[0].result == CHANGED and "created since it was read" in outs[0].message
    assert fake.parts[0].headers["If-None-Match"] == "*"


@respx.mock
async def test_a_checked_record_deleted_since_is_changed_and_a_delete_of_it_is_skipped(client):
    fake = BatchFake(handler=_refuse({ID1, ID2}, status=404))
    respx.post(BASE + "$batch").mock(side_effect=fake)
    async with client:
        ex = Executor(client, T, AIMD(start=1, maximum=1))
        upd = await ex.run_batch([rec(1, ID1, etag='W/"1"')])
        dele = await ex.run_batch([rec(2, ID2, Action.DELETE, etag='W/"2"')])
    assert upd[0].result == CHANGED and "deleted since" in upd[0].message
    assert dele[0].result == "skipped"


@respx.mock
async def test_recheck_turns_a_refusal_of_an_already_written_record_into_written(client):
    fake = BatchFake(handler=_refuse({ID1, ID2}))
    respx.post(BASE + "$batch").mock(side_effect=fake)
    asked: list[list[int]] = []

    async def recheck(recs):
        asked.append([r.row for r in recs])
        return {1}

    async with client:
        ex = Executor(client, T, AIMD(start=1, maximum=1), recheck=recheck)
        outs = await ex.run_batch([rec(1, ID1, etag="a"), rec(2, ID2, etag="b")])
    assert asked == [[1, 2]]
    assert outs[0].result == "updated" and outs[0].message == ALREADY_WRITTEN
    assert outs[1].result == CHANGED
