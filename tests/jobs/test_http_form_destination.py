"""HTTP destinations that post form fields to a per-row URL, signed in with an API key sent
as the basic-auth user name (a saved data connection)."""

from __future__ import annotations

import base64
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from connfixtures import go, table

from d365tool.config import DataConnection, DataConnectionKind, save_data_connections
from d365tool.connectors.http import connection_headers
from d365tool.jobs import load_job

API = "https://billing.contoso.com/api/v2/"

JOB = """
job: set-item-prices
sources:
  prices: {type: csv, path: prices.csv}
destinations:
  - type: http
    name: sent
    from: prices
    connection: contoso_billing
    url: "subscriptions/{subscription}/update_for_items"
    body: form
    columns:
      "subscription_items[item_price_id][0]": item
      "subscription_items[unit_price_in_decimal][0]": price
      prorate: prorate
    retries: 0
    errors: ignore
"""


@pytest.fixture
def billing(monkeypatch):
    monkeypatch.setenv("CONTOSO_BILLING_KEY", "test_key_123")
    save_data_connections(
        {
            "contoso_billing": DataConnection(
                kind=DataConnectionKind.HTTP,
                base_url=API,
                auth="api_key_basic",
                password="env:CONTOSO_BILLING_KEY",
                allow_writes=True,
            )
        }
    )


def test_an_api_key_is_sent_as_the_basic_user_name(billing):
    dc = DataConnection(
        kind=DataConnectionKind.HTTP,
        base_url=API,
        auth="api_key_basic",
        password="env:CONTOSO_BILLING_KEY",
    )
    assert (
        connection_headers(dc)["Authorization"]
        == "Basic " + base64.b64encode(b"test_key_123:").decode()
    )


async def test_form_fields_go_to_each_rows_url(billing, store, client, workdir, tmp_path):
    (workdir / "prices.csv").write_text(
        "subscription,item,price,prorate\n"
        "SUB 1,pint-green-m,0.865,false\n"
        "SUB_2,litre-green-t,1.275,false\n",
        encoding="utf-8",
    )
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.url.raw_path.decode(),
                request.headers["content-type"],
                request.headers["authorization"],
                parse_qs(request.content.decode()),
            )
        )
        return httpx.Response(200, json={"subscription": {}})

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        route = router.post(url__startswith=API + "subscriptions/").mock(side_effect=handler)
        rep = await go(JOB, store, client, workdir, tmp_path, dry_run=True)
        assert rep.status == "planned" and route.call_count == 0
        rep = await go(JOB, store, client, workdir, tmp_path)
    assert rep.status == "ok", rep.errors
    assert [s[0] for s in seen] == [
        "/api/v2/subscriptions/SUB%201/update_for_items",
        "/api/v2/subscriptions/SUB_2/update_for_items",
    ]
    assert {s[1] for s in seen} == {"application/x-www-form-urlencoded"}
    assert seen[0][2] == "Basic " + base64.b64encode(b"test_key_123:").decode()
    assert seen[0][3] == {
        "subscription_items[item_price_id][0]": ["pint-green-m"],
        "subscription_items[unit_price_in_decimal][0]": ["0.865"],
        "prorate": ["false"],
    }
    assert [r["_result"] for r in table(rep, "sent")] == ["sent", "sent"]


async def test_a_refused_request_keeps_the_services_message(
    billing, store, client, workdir, tmp_path
):
    (workdir / "prices.csv").write_text(
        "subscription,item,price,prorate\nSUB_9,pint-green-m,0.865,false\n", encoding="utf-8"
    )
    with respx.mock(assert_all_mocked=True) as router:
        router.post(API + "subscriptions/SUB_9/update_for_items").mock(
            return_value=httpx.Response(
                400, json={"message": "Cannot make changes to a paused subscription."}
            )
        )
        rep = await go(JOB, store, client, workdir, tmp_path)
    out = table(rep, "sent")
    assert out[0]["_result"] == "failed" and "paused subscription" in out[0]["_error"]


async def test_a_url_column_must_exist(billing, store, client, workdir, tmp_path):
    (workdir / "prices.csv").write_text(
        "subscription,item,price,prorate\nSUB_1,a,1,false\n", encoding="utf-8"
    )
    rep = await go(JOB.replace("{subscription}", "{sub_id}"), store, client, workdir, tmp_path)
    assert rep.status == "failed" and "no column sub_id" in rep.errors[0]


def test_form_and_url_columns_need_one_row_per_request():
    with pytest.raises(ValueError, match="batch_size 1"):
        load_job(JOB.replace("    body: form\n", "    body: form\n    batch_size: 10\n"))


async def test_a_sent_request_keeps_the_start_of_the_reply(
    billing, store, client, workdir, tmp_path
):
    (workdir / "prices.csv").write_text(
        "subscription,item,price,prorate\nSUB_1,pint-green-m,0.865,false\nSUB_2,litre-green-t,1.275,false\n",
        encoding="utf-8",
    )
    reply = {"subscription": {"subscription_items": [{"unit_price_in_decimal": "0.865"}]}}
    with respx.mock(assert_all_mocked=True) as router:
        router.post(API + "subscriptions/SUB_1/update_for_items").mock(
            return_value=httpx.Response(200, json=reply)
        )
        router.post(API + "subscriptions/SUB_2/update_for_items").mock(
            return_value=httpx.Response(200, text="x" * 5000)
        )
        rep = await go(JOB, store, client, workdir, tmp_path)
    rows = table(rep, "sent")
    assert '"unit_price_in_decimal": "0.865"' in rows[0]["_response"].replace('":"', '": "')
    assert len(rows[1]["_response"]) == 4000
