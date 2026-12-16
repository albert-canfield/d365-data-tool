from __future__ import annotations

import json

import httpx
import respx

from d365tool.write.aimd import AIMD
from d365tool.write.executor import Executor
from d365tool.write.multipart import BatchPart, build_batch, entity_id, parse_batch
from d365tool.write.payloads import Record, Target
from d365tool.write.spec import Action, WriteSpec

from .conftest import ACCOUNT_ID, BASE

T = Target(logical_name="contact", entity_set="contacts", primary_id="contactid")
ID1 = "aaaaaaaa-0000-0000-0000-000000000001"
ID2 = "aaaaaaaa-0000-0000-0000-000000000002"


def ex(client, headers=None) -> Executor:
    return Executor(client, T, AIMD(start=1, maximum=1), headers)


def sent(route, i=0) -> dict:
    return json.loads(route.calls[i].request.content)


@respx.mock
async def test_create_multiple_payload_and_headers(client):
    route = respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").respond(
        json={"Ids": [ID1, ID2]}
    )
    recs = [
        Record(
            row=1,
            op=Action.CREATE,
            body={
                "lastname": "A",
                "parentcustomerid_account@odata.bind": f"/accounts({ACCOUNT_ID})",
            },
        ),
        Record(row=2, op=Action.CREATE, body={"lastname": "B"}),
    ]
    headers = WriteSpec(
        entity="contact", action="create", options={"bypass": ["custom_sync", "power_automate"]}
    ).bypass_headers()
    async with client:
        outs = await ex(client, headers).run_batch(recs)
    assert sent(route) == {
        "Targets": [
            {
                "@odata.type": "Microsoft.Dynamics.CRM.contact",
                "lastname": "A",
                "parentcustomerid_account@odata.bind": f"/accounts({ACCOUNT_ID})",
            },
            {"@odata.type": "Microsoft.Dynamics.CRM.contact", "lastname": "B"},
        ]
    }
    h = route.calls[0].request.headers
    assert h["mscrm.bypassbusinesslogicexecution"] == "CustomSync"
    assert h["mscrm.suppresscallbackregistrationexpanderjob"] == "true"
    assert h["prefer"] == 'odata.include-annotations="*"'
    assert [(o.result, o.record_id) for o in outs] == [("created", ID1), ("created", ID2)]


@respx.mock
async def test_update_multiple_payload(client):
    route = respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.UpdateMultiple").respond(204)
    recs = [Record(row=1, op=Action.UPDATE, body={"lastname": "A"}, record_id=ID1)]
    async with client:
        outs = await ex(client).run_batch(recs)
    assert sent(route) == {
        "Targets": [
            {"@odata.type": "Microsoft.Dynamics.CRM.contact", "contactid": ID1, "lastname": "A"}
        ]
    }
    assert outs[0].result == "updated" and outs[0].record_id == ID1


@respx.mock
async def test_upsert_multiple_alternate_key_and_primary_key(client):
    route = respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.UpsertMultiple").respond(204)
    recs = [
        Record(
            row=1,
            op=Action.UPSERT,
            body={"emailaddress1": "o'neil@x.com", "lastname": "O'Neil"},
            key_path="contacts(emailaddress1='o''neil@x.com')",
        ),
        Record(row=2, op=Action.UPSERT, body={"lastname": "B"}, record_id=ID2),
    ]
    async with client:
        outs = await ex(client).run_batch(recs)
    assert sent(route) == {
        "Targets": [
            {
                "@odata.type": "Microsoft.Dynamics.CRM.contact",
                "@odata.id": "contacts(emailaddress1='o''neil@x.com')",
                "emailaddress1": "o'neil@x.com",
                "lastname": "O'Neil",
            },
            {"@odata.type": "Microsoft.Dynamics.CRM.contact", "contactid": ID2, "lastname": "B"},
        ]
    }
    assert [o.result for o in outs] == ["upserted", "upserted"]


def test_build_batch_exact_body():
    parts = [
        BatchPart("DELETE", "/api/data/v9.2/contacts(" + ID1 + ")", {"X-A": "1"}),
        BatchPart(
            "PATCH",
            "/api/data/v9.2/contacts(" + ID2 + ")",
            {"If-Match": "*"},
            {"lastname": "Ö"},
        ),
    ]
    body = build_batch(parts, "batch_x").decode()
    assert body == (
        "--batch_x\r\n"
        "Content-Type: application/http\r\n"
        "Content-Transfer-Encoding: binary\r\n"
        "\r\n"
        f"DELETE /api/data/v9.2/contacts({ID1}) HTTP/1.1\r\n"
        "X-A: 1\r\n"
        "\r\n"
        "\r\n"
        "--batch_x\r\n"
        "Content-Type: application/http\r\n"
        "Content-Transfer-Encoding: binary\r\n"
        "\r\n"
        f"PATCH /api/data/v9.2/contacts({ID2}) HTTP/1.1\r\n"
        "If-Match: *\r\n"
        "Content-Type: application/json; type=entry\r\n"
        "\r\n"
        '{"lastname":"Ö"}\r\n'
        "--batch_x--\r\n"
    )


RESPONSE = (
    "--batchresponse_1\r\n"
    "Content-Type: application/http\r\n"
    "Content-Transfer-Encoding: binary\r\n"
    "\r\n"
    "HTTP/1.1 400 Bad Request\r\n"
    "Content-Type: application/json; odata.metadata=minimal\r\n"
    "OData-Version: 4.0\r\n"
    "\r\n"
    '{"error":{"code":"0x80044331","message":"too long"}}\r\n'
    "--batchresponse_1\r\n"
    "Content-Type: multipart/mixed; boundary=changesetresponse_2\r\n"
    "\r\n"
    "--changesetresponse_2\r\n"
    "Content-Type: application/http\r\n"
    "Content-Transfer-Encoding: binary\r\n"
    "Content-ID: 1\r\n"
    "\r\n"
    "HTTP/1.1 204 No Content\r\n"
    "OData-Version: 4.0\r\n"
    f"OData-EntityId: https://org.crm.dynamics.com/api/data/v9.2/tasks({ID1})\r\n"
    "\r\n"
    "--changesetresponse_2--\r\n"
    "--batchresponse_1\r\n"
    "Content-Type: application/http\r\n"
    "Content-Transfer-Encoding: binary\r\n"
    "\r\n"
    "HTTP/1.1 204 No Content\r\n"
    "OData-Version: 4.0\r\n"
    "\r\n"
    "--batchresponse_1--\r\n"
)


def test_parse_batch_response_with_changeset():
    parts = parse_batch("multipart/mixed; boundary=batchresponse_1", RESPONSE)
    assert [p.status for p in parts] == [400, 204, 204]
    assert parts[0].error() == ("0x80044331", "too long")
    assert entity_id(parts[1].headers) == ID1
    assert entity_id(parts[2].headers) is None


@respx.mock
async def test_delete_via_batch_per_record_status(client):
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        assert request.headers["prefer"] == "odata.continue-on-error"
        assert body.count("DELETE /api/data/v9.2/contacts(") == 3
        assert "DELETE /api/data/v9.2/contacts(emailaddress1='a%2Bb%40x.com')" not in body
        assert "DELETE /api/data/v9.2/contacts(emailaddress1='a%2Bb@x.com') HTTP/1.1" in body
        assert body.count("MSCRM.BypassBusinessLogicExecution: CustomSync") == 3
        resp = (
            "--b\r\nContent-Type: application/http\r\nContent-Transfer-Encoding: binary\r\n\r\n"
            "HTTP/1.1 204 No Content\r\n\r\n"
            "--b\r\nContent-Type: application/http\r\nContent-Transfer-Encoding: binary\r\n\r\n"
            "HTTP/1.1 404 Not Found\r\nContent-Type: application/json\r\n\r\n"
            '{"error":{"code":"0x80040217","message":"Does Not Exist"}}\r\n'
            "--b\r\nContent-Type: application/http\r\nContent-Transfer-Encoding: binary\r\n\r\n"
            "HTTP/1.1 403 Forbidden\r\nContent-Type: application/json\r\n\r\n"
            '{"error":{"code":"0x80040220","message":"no privilege"}}\r\n'
            "--b--\r\n"
        )
        return httpx.Response(
            200, headers={"Content-Type": "multipart/mixed; boundary=b"}, content=resp.encode()
        )

    route = respx.post(BASE + "$batch").mock(side_effect=handler)
    recs = [
        Record(row=1, op=Action.DELETE, record_id=ID1),
        Record(row=2, op=Action.DELETE, record_id=ID2),
        Record(row=3, op=Action.DELETE, key_path="contacts(emailaddress1='a+b@x.com')"),
    ]
    async with client:
        outs = await ex(client, {"MSCRM.BypassBusinessLogicExecution": "CustomSync"}).run_batch(
            recs
        )
    assert route.call_count == 1
    assert [(o.result, o.status) for o in outs] == [
        ("deleted", 204),
        ("skipped", 404),
        ("failed", 403),
    ]
    assert outs[2].code == "0x80040220" and outs[2].message == "no privilege"
