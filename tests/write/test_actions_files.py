from __future__ import annotations

import base64
import csv
import json
from urllib.parse import unquote

import httpx
import pytest
import respx
from pydantic import ValidationError

from d365tool.write import WriteSpec, WriteSpecError, execute_plan, plan_write
from d365tool.write import executor as executor_mod

from .batchfake import BatchFake, Part
from .conftest import BASE
from .featuremeta import metadata as feature_metadata

C1 = "c1c1c1c1-0000-0000-0000-000000000001"
C2 = "c1c1c1c1-0000-0000-0000-000000000002"
U1 = "b1b1b1b1-0000-0000-0000-000000000001"
T1 = "b2b2b2b2-0000-0000-0000-000000000001"
E1 = "e1e1e1e1-0000-0000-0000-000000000001"
NEW = "99999999-0000-0000-0000-0000000000aa"
JOB = "77777777-0000-0000-0000-000000000001"


@pytest.fixture
def meta():
    return feature_metadata()


async def plan(store, client, meta, rows, **spec):
    s = WriteSpec.model_validate(spec)
    return await plan_write(
        rows, s, store=store, profile_name="dev", client=client, metadata=meta, sample_size=10
    )


async def execute(store, client, profile, p, tmp_path):
    return await execute_plan(
        p.id,
        client=client,
        store=store,
        profile_name="dev",
        profile=profile,
        log_root=tmp_path / "logs",
    )


def ops(result) -> list[dict]:
    with open(f"{result.log_dir}/operations.csv", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def request(p, i: int = 0) -> tuple[str, dict | None]:
    return p.samples[i]["request"], p.samples[i].get("body")


# Request shapes (plan only)


async def test_merge_request(store, meta):
    rows = [{"id": C1, "dup": C2, "num": "N-1"}, {"id": C1, "dup": C1, "num": ""}]
    p = await plan(
        store,
        None,
        meta,
        rows,
        entity="contact",
        action="merge",
        columns={"id": "contactid", "num": "firstname"},
        params={"subordinate": "dup"},
        errors={"mode": "redirect"},
    )
    url, body = request(p)
    assert url == "POST Merge"
    assert body == {
        "Target": {"@odata.type": "Microsoft.Dynamics.CRM.contact", "contactid": C1},
        "Subordinate": {"@odata.type": "Microsoft.Dynamics.CRM.contact", "contactid": C2},
        "PerformParentingChecks": False,
        "UpdateContent": {"@odata.type": "Microsoft.Dynamics.CRM.contact", "firstname": "N-1"},
    }
    assert p.invalid[0].message == "a record can't be merged into itself"
    with pytest.raises(WriteSpecError, match="merge works on"):
        await plan(
            store,
            None,
            meta,
            [{"id": C1, "dup": C2}],
            entity="email",
            action="merge",
            columns={"id": "activityid"},
            params={"subordinate": "dup"},
        )


async def test_assign_grant_modify_revoke(store, meta):
    rows = [{"id": C1, "who": U1, "kind": "systemuser"}, {"id": C2, "who": T1, "kind": "team"}]
    base = {"entity": "contact", "columns": {"id": "contactid"}}
    p = await plan(
        store,
        None,
        meta,
        rows,
        action="assign",
        params={"principal": "who", "principal_type_from": "kind"},
        **base,
    )
    assert request(p, 0) == (f"PATCH contacts({C1})", {"ownerid@odata.bind": f"/systemusers({U1})"})
    assert request(p, 1)[1] == {"ownerid@odata.bind": f"/teams({T1})"}
    p = await plan(
        store,
        None,
        meta,
        rows,
        action="grant_access",
        params={
            "principal": "who",
            "principal_type_from": "kind",
            "access": ["ReadAccess", "WriteAccess"],
        },
        **base,
    )
    url, body = request(p, 1)
    assert url == "POST GrantAccess"
    assert body == {
        "Target": {"@odata.type": "Microsoft.Dynamics.CRM.contact", "contactid": C2},
        "PrincipalAccess": {
            "Principal": {"@odata.type": "Microsoft.Dynamics.CRM.team", "teamid": T1},
            "AccessMask": "ReadAccess,WriteAccess",
        },
    }
    rows2 = [{"id": C1, "who": U1, "rights": "read; append"}]
    p = await plan(
        store,
        None,
        meta,
        rows2,
        action="modify_access",
        params={"principal": "who", "access_from": "rights"},
        **base,
    )
    assert request(p)[0] == "POST ModifyAccess"
    assert request(p)[1]["PrincipalAccess"]["AccessMask"] == "ReadAccess,AppendAccess"
    p = await plan(
        store, None, meta, rows, action="revoke_access", params={"principal": "who"}, **base
    )
    assert request(p)[1]["Revokee"] == {
        "@odata.type": "Microsoft.Dynamics.CRM.systemuser",
        "systemuserid": U1,
    }


async def test_sales_messages(store, meta):
    rows = [{"id": C1}]
    p = await plan(
        store,
        None,
        meta,
        rows,
        entity="lead",
        action="qualify_lead",
        columns={"id": "leadid"},
        params={"create_account": True, "create_contact": True},
    )
    assert request(p) == (
        f"POST leads({C1})/Microsoft.Dynamics.CRM.QualifyLead",
        {"CreateAccount": True, "CreateContact": True, "CreateOpportunity": False, "Status": 3},
    )
    p = await plan(
        store,
        None,
        meta,
        rows,
        entity="quote",
        action="convert",
        columns={"id": "quoteid"},
        params={"to": "order"},
    )
    assert request(p) == (
        "POST ConvertQuoteToSalesOrder",
        {"QuoteId": C1, "ColumnSet": {"AllColumns": False, "Columns": ["salesorderid"]}},
    )
    p = await plan(
        store,
        None,
        meta,
        rows,
        entity="opportunity",
        action="convert",
        columns={"id": "opportunityid"},
        params={"to": "won", "subject": "Won it"},
    )
    assert request(p) == (
        "POST WinOpportunity",
        {
            "OpportunityClose": {
                "@odata.type": "Microsoft.Dynamics.CRM.opportunityclose",
                "subject": "Won it",
                "opportunityid@odata.bind": f"/opportunities({C1})",
            },
            "Status": 3,
        },
    )
    p = await plan(
        store,
        None,
        meta,
        rows,
        entity="salesorder",
        action="convert",
        columns={"id": "salesorderid"},
        params={"to": "invoice"},
    )
    assert request(p)[0] == "POST ConvertSalesOrderToInvoice"
    p = await plan(
        store, None, meta, rows, entity="quote", action="revise_quote", columns={"id": "quoteid"}
    )
    assert request(p)[0] == "POST ReviseQuote" and request(p)[1]["QuoteId"] == C1
    with pytest.raises(WriteSpecError, match="convert quote -> invoice isn't supported"):
        await plan(
            store,
            None,
            meta,
            rows,
            entity="quote",
            action="convert",
            columns={"id": "quoteid"},
            params={"to": "invoice"},
        )


async def test_execute_bound_unbound_function_and_workflow(store, meta):
    rows = [{"id": C1, "amount": "12.5", "acct": C2, "note": "it's"}]
    base = {"entity": "contact", "action": "execute"}
    p = await plan(
        store,
        None,
        meta,
        rows,
        columns={"id": "contactid"},
        params={
            "name": "new_Recalc",
            "bound": True,
            "parameters": {
                "Amount": {"column": "amount", "type": "decimal"},
                "Account": {"column": "acct", "type": "entity", "entity": "account"},
            },
        },
        **base,
    )
    assert request(p) == (
        f"POST contacts({C1})/Microsoft.Dynamics.CRM.new_Recalc",
        {
            "Amount": 12.5,
            "Account": {"@odata.type": "Microsoft.Dynamics.CRM.account", "accountid": C2},
        },
    )
    p = await plan(
        store, None, meta, rows, params={"name": "new_Ping", "parameters": {"Text": "note"}}, **base
    )
    assert request(p) == ("POST new_Ping", {"Text": "it's"})
    p = await plan(
        store,
        None,
        meta,
        rows,
        params={"name": "new_Check", "function": True, "parameters": {"Text": "note"}},
        **base,
    )
    assert unquote(request(p)[0]) == "GET new_Check(Text=@p0)?@p0='it''s'"
    p = await plan(
        store, None, meta, rows, columns={"id": "contactid"}, params={"workflow_id": JOB}, **base
    )
    assert request(p) == (
        f"POST workflows({JOB})/Microsoft.Dynamics.CRM.ExecuteWorkflow",
        {"EntityId": C1},
    )


async def test_associate_disassociate_rollup_send_email(store, meta):
    rows = [{"id": C1, "ev": E1}]
    p = await plan(
        store,
        None,
        meta,
        rows,
        entity="contact",
        action="associate",
        columns={"id": "contactid"},
        params={"relationship": "new_contact_new_event", "related": "ev"},
    )
    assert request(p) == (
        f"POST contacts({C1})/new_contact_new_event/$ref",
        {"@odata.id": f"new_events({E1})"},
    )
    p = await plan(
        store,
        None,
        meta,
        rows,
        entity="contact",
        action="disassociate",
        columns={"id": "contactid"},
        params={"relationship": "new_contact_new_event", "related": "ev"},
    )
    assert request(p) == (f"DELETE contacts({C1})/new_contact_new_event({E1})/$ref", None)
    with pytest.raises(WriteSpecError, match="No relationship 'nope'"):
        await plan(
            store,
            None,
            meta,
            rows,
            entity="contact",
            action="associate",
            columns={"id": "contactid"},
            params={"relationship": "nope", "related": "ev"},
        )
    p = await plan(
        store,
        None,
        meta,
        [{"id": C1}],
        entity="account",
        action="calculate_rollup",
        columns={"id": "accountid"},
        params={"field": "new_total"},
    )
    assert unquote(request(p)[0]) == (
        "GET CalculateRollupField(Target=@t,FieldName=@f)"
        f'?@t={{"@odata.id":"accounts({C1})"}}&@f=\'new_total\''
    )
    p = await plan(
        store,
        None,
        meta,
        [{"id": C1}],
        entity="email",
        action="send_email",
        columns={"id": "activityid"},
    )
    assert request(p) == (
        f"POST emails({C1})/Microsoft.Dynamics.CRM.SendEmail",
        {"IssueSend": True, "TrackingToken": ""},
    )


def test_action_params_are_required():
    with pytest.raises(ValidationError, match="needs params.subordinate"):
        WriteSpec(entity="contact", action="merge")
    with pytest.raises(ValidationError, match="params.principal, params.access"):
        WriteSpec(entity="contact", action="grant_access")


# Execution


@respx.mock
async def test_bulk_delete_converts_fetchxml_and_returns_the_job_id(
    store, client, meta, profile, tmp_path
):
    fx = (
        "<fetch><entity name='contact'><filter>"
        "<condition attribute='lastname' operator='eq' value='x' />"
        "</filter></entity></fetch>"
    )
    conv = respx.get(url__startswith=BASE + "FetchXmlToQueryExpression").mock(
        return_value=httpx.Response(200, json={"Query": {"EntityName": "contact"}})
    )
    batch = BatchFake(handler=lambda part: (200, {}, {"JobId": JOB}))
    respx.post(BASE + "$batch").mock(side_effect=batch)
    async with client:
        p = await plan(
            store,
            client,
            meta,
            [{"a": 1}, {"a": 2}],
            entity="contact",
            action="bulk_delete",
            params={"fetchxml": fx, "job_name": "Tidy"},
        )
        assert p.counts["bulk_delete"] == 1 and p.skipped[0].code == "DUPLICATE_QUERY"
        result = await execute(store, client, profile, p, tmp_path)
    assert "FetchXml=@p" in unquote(str(conv.calls[0].request.url))
    [part] = batch.parts
    assert part.path == "BulkDelete"
    assert part.body["QuerySet"] == [
        {"@odata.type": "Microsoft.Dynamics.CRM.QueryExpression", "EntityName": "contact"}
    ]
    assert part.body["JobName"] == "Tidy" and part.body["ToRecipients"] == []
    assert ops(result)[1]["result"] == "submitted" and ops(result)[1]["record_id"] == JOB
    with pytest.raises(WriteSpecError, match="needs a connection"):
        await plan(
            store,
            None,
            meta,
            [{"a": 1}],
            entity="contact",
            action="bulk_delete",
            params={"fetchxml": fx},
        )


@respx.mock
async def test_actions_run_through_batch_with_per_row_results(
    store, client, meta, profile, tmp_path
):
    def answer(part: Part):
        if C2 in part.path:
            return 400, {}, {"error": {"code": "0x8", "message": "Locked"}}
        return 204, {}, None

    batch = BatchFake(handler=answer)
    respx.post(BASE + "$batch").mock(side_effect=batch)
    rows = [{"id": C1, "ev": E1}, {"id": C2, "ev": E1}]
    async with client:
        p = await plan(
            store,
            client,
            meta,
            rows,
            entity="contact",
            action="associate",
            columns={"id": "contactid"},
            params={"relationship": "new_contact_new_event", "related": "ev"},
            errors={"mode": "redirect"},
        )
        result = await execute(store, client, profile, p, tmp_path)
    assert batch.parts[0].body == {"@odata.id": f"{BASE}new_events({E1})"}
    assert [o["result"] for o in ops(result)] == ["associated", "failed"]
    assert result.counts == {"associated": 1, "failed": 1}
    assert result.written == 1


@respx.mock
async def test_convert_reports_the_new_record_id(store, client, meta, profile, tmp_path):
    batch = BatchFake(handler=lambda part: (200, {}, {"salesorderid": NEW}))
    respx.post(BASE + "$batch").mock(side_effect=batch)
    async with client:
        p = await plan(
            store,
            client,
            meta,
            [{"id": C1}],
            entity="quote",
            action="convert",
            columns={"id": "quoteid"},
            params={"to": "order"},
        )
        result = await execute(store, client, profile, p, tmp_path)
    [op] = ops(result)
    assert op["result"] == "converted" and op["record_id"] == NEW
    assert op["message"] == f"from {C1}"


# Files and attachments


async def test_note_attachment_from_path_fills_name_and_mime(store, meta, tmp_path):
    (tmp_path / "plan.pdf").write_bytes(b"%PDF-1")
    rows = [{"subject": "s", "doc": "plan.pdf"}, {"subject": "t", "doc": "missing.pdf"}]
    p = await plan_write(
        rows,
        WriteSpec(
            entity="annotation",
            action="create",
            columns={"subject": "subject"},
            fields={"documentbody": {"column": "doc", "content": "path"}},
            errors={"mode": "redirect"},
        ),
        store=store,
        profile_name="dev",
        metadata=meta,
        base_dir=tmp_path,
    )
    t = p.samples[0]["target"]
    assert base64.b64decode(t["documentbody"]) == b"%PDF-1"
    assert t["filename"] == "plan.pdf" and t["mimetype"] == "application/pdf"
    assert p.invalid[0].code == "FILE_NOT_FOUND"


async def test_image_column_from_base64(store, meta):
    data = base64.b64encode(b"\x89PNG").decode()
    p = await plan(
        store,
        None,
        meta,
        [{"lastname": "a", "img": data}, {"lastname": "b", "img": "!!"}],
        entity="contact",
        action="create",
        columns={"lastname": "lastname"},
        fields={"entityimage": {"column": "img", "content": "base64"}},
        errors={"mode": "redirect"},
    )
    assert p.samples[0]["target"]["entityimage"] == data
    assert p.invalid[0].code == "INVALID_BASE64"
    with pytest.raises(WriteSpecError, match="set content: path"):
        await plan(
            store,
            None,
            meta,
            [{"lastname": "a", "img": data}],
            entity="contact",
            action="create",
            columns={"lastname": "lastname", "img": "entityimage"},
        )


@respx.mock
async def test_file_column_small_and_chunked_uploads(
    store, client, meta, profile, tmp_path, monkeypatch
):
    (tmp_path / "small.txt").write_bytes(b"hello")
    (tmp_path / "big.bin").write_bytes(b"0123456789" * 3)
    monkeypatch.setattr(executor_mod, "SINGLE_UPLOAD_MAX", 10)
    monkeypatch.setattr(executor_mod, "UPLOAD_BLOCK", 12)
    respx.post(BASE + "contacts/Microsoft.Dynamics.CRM.UpdateMultiple").mock(
        return_value=httpx.Response(204)
    )
    small = respx.patch(BASE + f"contacts({C1})/new_cv").mock(return_value=httpx.Response(204))
    init = respx.post(BASE + "InitializeFileBlocksUpload").mock(
        return_value=httpx.Response(200, json={"FileContinuationToken": "tok"})
    )
    blocks = respx.post(BASE + "UploadBlock").mock(return_value=httpx.Response(204))
    commit = respx.post(BASE + "CommitFileBlocksUpload").mock(
        return_value=httpx.Response(200, json={"FileId": NEW, "FileSizeInBytes": 30})
    )
    rows = [
        {"id": C1, "lastname": "a", "cv": "small.txt"},
        {"id": C2, "lastname": "b", "cv": "big.bin"},
    ]
    async with client:
        p = await plan_write(
            rows,
            WriteSpec(
                entity="contact",
                action="update",
                columns={"id": "contactid", "lastname": "lastname"},
                fields={"new_cv": {"column": "cv", "content": "path"}},
            ),
            store=store,
            profile_name="dev",
            client=client,
            metadata=meta,
            base_dir=tmp_path,
        )
        assert p.samples[0]["then_upload"] == ["new_cv: small.txt"]
        result = await execute(store, client, profile, p, tmp_path)
    req = small.calls[0].request
    assert req.content == b"hello" and req.headers["x-ms-file-name"] == "small.txt"
    assert req.headers["content-type"] == "application/octet-stream"
    assert json.loads(init.calls[0].request.content) == {
        "Target": {"@odata.type": "Microsoft.Dynamics.CRM.contact", "contactid": C2},
        "FileName": "big.bin",
        "FileAttributeName": "new_cv",
    }
    sent = [json.loads(c.request.content) for c in blocks.calls]
    assert b"".join(base64.b64decode(b["BlockData"]) for b in sent) == b"0123456789" * 3
    assert len({len(b["BlockId"]) for b in sent}) == 1
    done = json.loads(commit.calls[0].request.content)
    assert (
        done["BlockList"] == [b["BlockId"] for b in sent] and done["FileContinuationToken"] == "tok"
    )
    assert result.counts == {"updated": 2}
