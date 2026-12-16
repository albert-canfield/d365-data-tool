"""Requests for actions other than create / update / upsert / delete.

Each input row becomes one Web API call, built at plan time so a dry run shows it.
Merge, GrantAccess, ModifyAccess, RevokeAccess and BulkDelete follow the Dataverse Web API
reference. The Sales messages (QualifyLead, WinOpportunity, LoseOpportunity, WinQuote,
CloseQuote, ConvertQuoteToSalesOrder, ConvertSalesOrderToInvoice,
GenerateQuoteFromOpportunity, GenerateSalesOrderFromOpportunity,
GenerateInvoiceFromOpportunity, ReviseQuote) need Dynamics 365 Sales; their parameters
follow the SDK request classes.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree as ET

from d365tool.metadata.models import EntityMeta, MetadataProvider
from d365tool.write.coerce import CoercionError, is_empty, to_guid
from d365tool.write.payloads import ActionRequest, Record
from d365tool.write.prepare import RowIssue, WriteSpecError
from d365tool.write.spec import ACCESS_RIGHTS, Action, ParamValue, WriteSpec

MERGEABLE = ("account", "contact", "lead", "incident")
PRINCIPAL_PK = {"systemuser": "systemuserid", "team": "teamid"}
PRINCIPAL_SET = {"systemuser": "systemusers", "team": "teams"}

# (entity, params.to) -> (message, record-id parameter or close entity, result id, default status)
CONVERT: dict[tuple[str, str], tuple[str, str, str | None, int | None]] = {
    ("opportunity", "quote"): ("GenerateQuoteFromOpportunity", "OpportunityId", "quoteid", None),
    ("opportunity", "order"): (
        "GenerateSalesOrderFromOpportunity",
        "OpportunityId",
        "salesorderid",
        None,
    ),
    ("opportunity", "invoice"): (
        "GenerateInvoiceFromOpportunity",
        "OpportunityId",
        "invoiceid",
        None,
    ),
    ("quote", "order"): ("ConvertQuoteToSalesOrder", "QuoteId", "salesorderid", None),
    ("salesorder", "invoice"): ("ConvertSalesOrderToInvoice", "SalesOrderId", "invoiceid", None),
    ("opportunity", "won"): ("WinOpportunity", "opportunityclose", None, 3),
    ("opportunity", "lost"): ("LoseOpportunity", "opportunityclose", None, 4),
    ("quote", "won"): ("WinQuote", "quoteclose", None, 4),
    ("quote", "closed"): ("CloseQuote", "quoteclose", None, 5),
}
RESULT_FIELD = {"quote": "quoteid", "salesorder": "salesorderid", "invoice": "invoiceid"}

QueryExpressionFn = Callable[[str], Awaitable[dict[str, Any]]]


def _ref(entity: EntityMeta | str, pk: str, rid: str) -> dict[str, Any]:
    name = entity if isinstance(entity, str) else entity.logical_name
    return {"@odata.type": f"Microsoft.Dynamics.CRM.{name}", pk: rid}


def related_entities(spec: WriteSpec, entity: EntityMeta) -> set[str]:
    """Entities whose metadata the action's requests need."""
    out: set[str] = set()
    p = spec.params
    if spec.action in (Action.ASSOCIATE, Action.DISASSOCIATE):
        out.add(relationship(spec, entity)[1])
    for v in p.parameters.values():
        if isinstance(v, ParamValue) and v.type == "entity" and v.entity:
            out.add(v.entity.lower())
    return out


def relationship(spec: WriteSpec, entity: EntityMeta) -> tuple[str, str]:
    """(collection navigation property, related entity) named by params.relationship."""
    want = (spec.params.relationship or "").lower()
    me = entity.logical_name.lower()
    for r in entity.many_to_many:
        navs = {
            r.schema_name.lower(),
            (r.entity1_navigation_property or "").lower(),
            (r.entity2_navigation_property or "").lower(),
        }
        if want in navs:
            if r.entity1.lower() == me and (
                want != (r.entity2_navigation_property or "").lower() or r.entity2.lower() != me
            ):
                return r.entity1_navigation_property or r.schema_name, r.entity2.lower()
            return r.entity2_navigation_property or r.schema_name, r.entity1.lower()
    for r in entity.one_to_many:
        if want in (r.schema_name.lower(), (r.referenced_navigation_property or "").lower()):
            return r.referenced_navigation_property or r.schema_name, r.referencing_entity.lower()
    names = [r.schema_name for r in entity.many_to_many] + [
        r.schema_name for r in entity.one_to_many
    ]
    raise WriteSpecError(
        f"No relationship '{spec.params.relationship}' on {entity.logical_name}"
        + (f"; relationships: {', '.join(sorted(names)[:20])}" if names else "")
    )


def check_action(spec: WriteSpec, entity: EntityMeta) -> list[str]:
    """Metadata checks for the action; raises WriteSpecError, returns warnings."""
    a, p, name = spec.action, spec.params, entity.logical_name
    warnings: list[str] = []
    if a == Action.MERGE and name not in MERGEABLE:
        raise WriteSpecError(f"merge works on {', '.join(MERGEABLE)}, not {name}")
    if a == Action.QUALIFY_LEAD and name != "lead":
        raise WriteSpecError("qualify_lead works on lead")
    if a == Action.SEND_EMAIL and name != "email":
        raise WriteSpecError("send_email works on email")
    if a == Action.REVISE_QUOTE and name != "quote":
        raise WriteSpecError("revise_quote works on quote")
    if a == Action.CONVERT and (name, p.to) not in CONVERT:
        ok = ", ".join(f"{e} -> {t}" for e, t in CONVERT)
        raise WriteSpecError(f"convert {name} -> {p.to} isn't supported; supported: {ok}")
    if a == Action.CALCULATE_ROLLUP:
        if entity.attribute(p.field or "") is None:
            raise WriteSpecError(f"No attribute '{p.field}' on {name}")
    if a in (Action.ASSOCIATE, Action.DISASSOCIATE):
        relationship(spec, entity)
    if p.access:
        bad = [r for r in p.access if r not in ACCESS_RIGHTS]
        if bad:
            raise WriteSpecError(f"Unknown access rights: {', '.join(bad)}")
    if a == Action.BULK_DELETE and p.fetchxml:
        _fetch_entity(p.fetchxml, name)
    return warnings


def _fetch_entity(fetchxml: str, expected: str) -> None:
    try:
        root = ET.fromstring(fetchxml)
    except ET.ParseError as e:
        raise CoercionError("INVALID_FETCHXML", f"FetchXML does not parse: {e}") from None
    ent = root.find("entity")
    got = (ent.get("name") if ent is not None else "") or ""
    if got.lower() != expected:
        raise CoercionError(
            "INVALID_FETCHXML", f"FetchXML queries '{got}', but the destination is {expected}"
        )


def param_value(v: ParamValue | str, row: dict[str, Any], metadata: MetadataProvider) -> Any:
    pv = ParamValue(column=v) if isinstance(v, str) else v
    raw = row.get(pv.column) if pv.column else pv.value
    if is_empty(raw):
        return None
    t = pv.type
    try:
        if t == "string":
            return str(raw)
        if t == "integer":
            return int(float(raw))
        if t == "decimal":
            return float(raw)
        if t == "boolean":
            if isinstance(raw, bool | int):
                return bool(raw)
            return str(raw).strip().lower() in ("true", "1", "yes", "y", "t")
        if t == "guid":
            return to_guid(pv.column or "value", raw)
        if t == "datetime":
            return str(raw)
        if t == "json":
            return json.loads(raw) if isinstance(raw, str) else raw
        if t == "entity":
            assert pv.entity
            meta = metadata.get_entity(pv.entity)
            return _ref(meta, meta.primary_id_attribute, to_guid(pv.column or "value", raw))
    except (ValueError, TypeError) as e:
        raise CoercionError("INVALID_PARAMETER", f"{pv.column or 'value'}: {e}") from None
    return raw


def _principal(spec: WriteSpec, row: dict[str, Any]) -> tuple[str, str]:
    p = spec.params
    kind = p.principal_type
    if p.principal_type_from:
        kind = str(row.get(p.principal_type_from) or "").strip().lower()
        if kind not in PRINCIPAL_PK:
            raise CoercionError(
                "INVALID_TARGET", f"principal type '{kind}' is not systemuser or team"
            )
    raw = row.get(p.principal or "")
    if is_empty(raw):
        raise CoercionError("MISSING_VALUE", f"{p.principal} is empty")
    return kind, to_guid(p.principal or "principal", raw)


def _access(spec: WriteSpec, row: dict[str, Any]) -> str:
    rights = list(spec.params.access)
    if spec.params.access_from:
        raw = str(row.get(spec.params.access_from) or "")
        rights = [r.strip() for r in raw.replace(";", ",").split(",") if r.strip()]
    by_low = {r.lower(): r for r in ACCESS_RIGHTS}
    out = []
    for r in rights:
        key = r.lower() if r.lower().endswith("access") else r.lower() + "access"
        if key not in by_low:
            raise CoercionError("INVALID_ACCESS", f"unknown access right '{r}'")
        out.append(by_low[key])
    if not out:
        raise CoercionError("MISSING_VALUE", "no access rights given")
    return ",".join(dict.fromkeys(out))


def _alias(v: Any) -> str:
    """A function parameter alias value, URL-encoded."""
    if isinstance(v, str):
        lit = "'" + v.replace("'", "''") + "'"
    else:
        lit = json.dumps(v, separators=(",", ":"))
    return quote(lit, safe="")


def _one(
    spec: WriteSpec,
    entity: EntityMeta,
    rec: Record,
    row: dict[str, Any],
    metadata: MetadataProvider,
    queries: dict[str, dict[str, Any]],
) -> ActionRequest:
    a, p = spec.action, spec.params
    pk = entity.primary_id_attribute
    es = entity.entity_set_name
    rid = rec.record_id or ""
    target = _ref(entity, pk, rid)
    if a == Action.MERGE:
        raw = row.get(p.subordinate or "")
        if is_empty(raw):
            raise CoercionError("MISSING_VALUE", f"{p.subordinate} is empty")
        sub = to_guid(p.subordinate or "subordinate", raw)
        if sub == rid:
            raise CoercionError("INVALID_VALUE", "a record can't be merged into itself")
        body: dict[str, Any] = {
            "Target": target,
            "Subordinate": _ref(entity, pk, sub),
            "PerformParentingChecks": p.perform_parenting_checks,
        }
        if rec.body:
            body["UpdateContent"] = {"@odata.type": target["@odata.type"], **rec.body}
        return ActionRequest(path="Merge", body=body)
    if a == Action.ASSIGN:
        owner = {k: v for k, v in rec.body.items() if k.startswith("ownerid")}
        if not owner:
            kind, pid = _principal(spec, row)
            owner = {"ownerid@odata.bind": f"/{PRINCIPAL_SET[kind]}({pid})"}
        return ActionRequest(method="PATCH", path=f"{es}({rid})", body=owner)
    if a == Action.SETSTATE:
        if not rec.state:
            raise CoercionError("MISSING_VALUE", "statecode / statuscode are empty")
        return ActionRequest(method="PATCH", path=f"{es}({rid})", body=dict(rec.state))
    if a == Action.QUALIFY_LEAD:
        body = {
            "CreateAccount": p.create_account,
            "CreateContact": p.create_contact,
            "CreateOpportunity": p.create_opportunity,
            "Status": p.status if p.status is not None else 3,
        }
        body.update(_params(p.parameters, row, metadata))
        return ActionRequest(path=f"{es}({rid})/Microsoft.Dynamics.CRM.QualifyLead", body=body)
    if a == Action.CONVERT:
        assert p.to
        message, arg, result, status = CONVERT[(entity.logical_name, p.to)]
        if arg.endswith("close"):
            close: dict[str, Any] = {
                "@odata.type": f"Microsoft.Dynamics.CRM.{arg}",
                "subject": p.subject or f"{entity.logical_name} {p.to}",
                f"{pk}@odata.bind": f"/{es}({rid})",
            }
            key = "OpportunityClose" if arg == "opportunityclose" else "QuoteClose"
            body = {key: close, "Status": p.status if p.status is not None else status}
            return ActionRequest(path=message, body=body)
        body = {arg: rid, "ColumnSet": {"AllColumns": False, "Columns": [result]}}
        return ActionRequest(path=message, body=body, id_field=result)
    if a == Action.EXECUTE:
        if p.workflow_id:
            return ActionRequest(
                path=f"workflows({p.workflow_id})/Microsoft.Dynamics.CRM.ExecuteWorkflow",
                body={"EntityId": rid},
            )
        assert p.name
        args = _params(p.parameters, row, metadata)
        base = f"{es}({rid})/Microsoft.Dynamics.CRM.{p.name}" if p.bound else p.name
        if p.function:
            names = list(args)
            sig = ",".join(f"{n}=@p{i}" for i, n in enumerate(names))
            qs = "&".join(f"@p{i}={_alias(args[n])}" for i, n in enumerate(names))
            return ActionRequest(
                method="GET", path=f"{base}({sig})" + (f"?{qs}" if qs else ""), id_field=p.result
            )
        return ActionRequest(path=base, body=args, id_field=p.result)
    if a == Action.BULK_DELETE:
        fx = p.fetchxml or str(row.get(p.fetchxml_from or "") or "")
        if not fx.strip():
            raise CoercionError("MISSING_VALUE", f"{p.fetchxml_from} is empty")
        q = queries[fx]
        return ActionRequest(
            path="BulkDelete",
            body={
                "QuerySet": [{"@odata.type": "Microsoft.Dynamics.CRM.QueryExpression", **q}],
                "JobName": p.job_name or f"Bulk delete {entity.logical_name}",
                "SendEmailNotification": False,
                "ToRecipients": [],
                "CCRecipients": [],
                "RecurrencePattern": "",
                "StartDateTime": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            id_field="JobId",
        )
    if a == Action.CALCULATE_ROLLUP:
        tid = quote(json.dumps({"@odata.id": f"{es}({rid})"}, separators=(",", ":")), safe="")
        return ActionRequest(
            method="GET",
            path=f"CalculateRollupField(Target=@t,FieldName=@f)?@t={tid}&@f={_alias(p.field)}",
        )
    if a in (Action.ASSOCIATE, Action.DISASSOCIATE):
        nav, rel_entity = relationship(spec, entity)
        raw = row.get(p.related or "")
        if is_empty(raw):
            raise CoercionError("MISSING_VALUE", f"{p.related} is empty")
        rel_id = to_guid(p.related or "related", raw)
        rel_set = metadata.get_entity(rel_entity).entity_set_name
        if a == Action.ASSOCIATE:
            return ActionRequest(
                path=f"{es}({rid})/{nav}/$ref",
                body={"@odata.id": f"{rel_set}({rel_id})"},
                absolute_ref=True,
            )
        return ActionRequest(method="DELETE", path=f"{es}({rid})/{nav}({rel_id})/$ref")
    if a in (Action.GRANT_ACCESS, Action.MODIFY_ACCESS):
        kind, pid = _principal(spec, row)
        message = "GrantAccess" if a == Action.GRANT_ACCESS else "ModifyAccess"
        return ActionRequest(
            path=message,
            body={
                "Target": target,
                "PrincipalAccess": {
                    "Principal": _ref(kind, PRINCIPAL_PK[kind], pid),
                    "AccessMask": _access(spec, row),
                },
            },
        )
    if a == Action.REVOKE_ACCESS:
        kind, pid = _principal(spec, row)
        return ActionRequest(
            path="RevokeAccess",
            body={"Target": target, "Revokee": _ref(kind, PRINCIPAL_PK[kind], pid)},
        )
    if a == Action.SEND_EMAIL:
        token = row.get(p.tracking_token_from or "") if p.tracking_token_from else ""
        return ActionRequest(
            path=f"{es}({rid})/Microsoft.Dynamics.CRM.SendEmail",
            body={"IssueSend": p.issue_send, "TrackingToken": "" if is_empty(token) else token},
        )
    if a == Action.REVISE_QUOTE:
        return ActionRequest(
            path="ReviseQuote",
            body={"QuoteId": rid, "ColumnSet": {"AllColumns": False, "Columns": ["quoteid"]}},
            id_field="quoteid",
        )
    raise WriteSpecError(f"{a} has no request builder")


def _params(
    params: dict[str, str | ParamValue], row: dict[str, Any], metadata: MetadataProvider
) -> dict[str, Any]:
    out = {}
    for name, v in params.items():
        val = param_value(v, row, metadata)
        if val is not None:
            out[name] = val
    return out


async def build_requests(
    spec: WriteSpec,
    entity: EntityMeta,
    records: list[Record],
    rows: list[dict[str, Any]],
    metadata: MetadataProvider,
    to_query_expression: QueryExpressionFn | None = None,
) -> tuple[list[Record], list[RowIssue], list[RowIssue]]:
    """Attach the Web API request to each record. Returns kept, invalid and skipped rows."""
    queries: dict[str, dict[str, Any]] = {}
    invalid: list[RowIssue] = []
    skipped: list[RowIssue] = []
    if spec.action == Action.BULK_DELETE:
        texts = (
            [spec.params.fetchxml]
            if spec.params.fetchxml
            else [str(rows[r.row - 1].get(spec.params.fetchxml_from or "") or "") for r in records]
        )
        for fx in dict.fromkeys(t for t in texts if t and t.strip()):
            try:
                _fetch_entity(fx, entity.logical_name)
            except CoercionError:
                continue
            if to_query_expression is None:
                raise WriteSpecError("bulk_delete needs a connection to convert FetchXML")
            queries[fx] = await to_query_expression(fx)
    kept: list[Record] = []
    first_constant: int | None = None
    for rec in records:
        row = rows[rec.row - 1]
        if spec.action == Action.BULK_DELETE and spec.params.fetchxml:
            if first_constant is not None:
                skipped.append(
                    RowIssue(
                        row=rec.row,
                        code="DUPLICATE_QUERY",
                        message=f"same bulk delete query as row {first_constant}",
                    )
                )
                continue
            first_constant = rec.row
        try:
            if spec.action == Action.BULK_DELETE and spec.params.fetchxml_from:
                _fetch_entity(str(row.get(spec.params.fetchxml_from) or ""), entity.logical_name)
            rec.request = _one(spec, entity, rec, row, metadata, queries)
        except CoercionError as e:
            invalid.append(
                RowIssue(row=rec.row, code=e.code, message=e.message, match_key=rec.match_key)
            )
            continue
        if not rec.match_key:
            rec.match_key = rec.record_id or f"row {rec.row}"
        rec.state = None
        kept.append(rec)
    return kept, invalid, skipped
