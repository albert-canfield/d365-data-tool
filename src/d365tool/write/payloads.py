"""Request payloads for xMultiple messages and `$batch` parts."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, Field

from d365tool.write.spec import Action

MULTIPLE_MESSAGE = {
    Action.CREATE: "CreateMultiple",
    Action.UPDATE: "UpdateMultiple",
    Action.UPSERT: "UpsertMultiple",
}


class Target(BaseModel):
    logical_name: str
    entity_set: str
    primary_id: str


class ActionRequest(BaseModel):
    """One message call; `path` is relative to the API root and already URL-encoded."""

    method: str = "POST"
    path: str
    body: dict[str, Any] | None = None
    # Response property reported as the record id (e.g. "JobId", "salesorderid").
    id_field: str | None = None
    # The body's "@odata.id" is relative and must be made absolute before sending.
    absolute_ref: bool = False


class FileUpload(BaseModel):
    """A file column value, sent after the record is written."""

    attribute: str
    name: str
    mime: str = "application/octet-stream"
    path: str | None = None
    data: str | None = None  # base64


class Record(BaseModel):
    """One validated write, ready to send."""

    row: int  # 1-based data row in the input
    op: Action
    body: dict[str, Any] = {}
    record_id: str | None = None
    # Alternate-key address relative to the API root, e.g. "contacts(emailaddress1='a@b.c')".
    key_path: str | None = None
    match_key: str = ""
    # statecode / statuscode set with a PATCH after the main write.
    state: dict[str, int] | None = None
    files: list[FileUpload] = Field(default_factory=list)
    request: ActionRequest | None = None
    # Send through $batch even when an xMultiple message exists (deep insert of party lists).
    batch_only: bool = False
    # More records the same row writes (match.on_multiple: update_all).
    also_ids: list[str] = Field(default_factory=list)
    # record_id was assigned client-side (deterministic create id): a "duplicate key" reply
    # to a retried create means an earlier attempt already made it (see Executor).
    client_id: bool = False
    # Elastic tables: the record's partition (addressed as pk + partitionid).
    partition_id: str | None = None
    # Party lists written: participation type mask -> replace / append (update merges).
    party_modes: dict[str, str] = Field(default_factory=dict)
    # Change check: the record's version (`@odata.etag`) when it was read. The write is sent
    # with `If-Match` and refused (412) when the record changed since.
    etag: str | None = None
    # Change check of an upsert whose record didn't exist when it was read:
    # `If-None-Match: *`, refused when the record was made since.
    if_none_match: bool = False

    @property
    def checked(self) -> bool:
        """The write carries a change check (it goes through `$batch`, whose requests take
        `If-Match` one by one)."""
        return bool(self.etag or self.if_none_match)

    @property
    def has_followups(self) -> bool:
        return bool(self.state or self.files)


def multiple_target(t: Target, rec: Record) -> dict[str, Any]:
    """One item of the `Targets` array of CreateMultiple / UpdateMultiple / UpsertMultiple."""
    item: dict[str, Any] = {"@odata.type": f"Microsoft.Dynamics.CRM.{t.logical_name}"}
    if rec.key_path and rec.op == Action.UPSERT:
        # UpsertMultiple reads @odata.id as an alternate key; the key columns stay in the body
        # too, so a created record gets them even if the service doesn't copy them over.
        item["@odata.id"] = rec.key_path
    elif rec.record_id:
        item[t.primary_id] = rec.record_id
    item.update(rec.body)
    return item


def multiple_body(t: Target, recs: list[Record]) -> dict[str, Any]:
    return {"Targets": [multiple_target(t, r) for r in recs]}


def _encode_path(path: str) -> str:
    return quote(path, safe="()=',-_.~!$*:@")


def _key(t: Target, rid: str, partition_id: str | None) -> str:
    if partition_id is None:
        return f"{t.entity_set}({rid})"
    # https://learn.microsoft.com/power-apps/developer/data-platform/use-elastic-tables#use-the-alternate-key
    pid = partition_id.replace("'", "''")
    return f"{t.entity_set}({t.primary_id}={rid},partitionid='{pid}')"


def address(t: Target, rec: Record, record_id: str | None = None) -> str | None:
    rid = record_id or rec.record_id
    if rid:
        return _key(t, rid, rec.partition_id)
    return rec.key_path


def batch_request(t: Target, rec: Record) -> tuple[str, str, dict[str, str], dict[str, Any] | None]:
    """(method, path relative to the API root, extra headers, JSON body) for one `$batch` part."""
    if rec.request is not None:
        r = rec.request
        return r.method, r.path, {}, None if r.body is None else dict(r.body)
    addr = rec.key_path or (_key(t, rec.record_id, rec.partition_id) if rec.record_id else None)
    if rec.op == Action.CREATE:
        body = dict(rec.body)
        if rec.record_id:
            body = {t.primary_id: rec.record_id, **body}
        return "POST", t.entity_set, {}, body
    if addr is None:
        raise ValueError(f"row {rec.row}: no record id or key for {rec.op}")
    path = _encode_path(addr)
    body = dict(rec.body)
    if rec.partition_id is not None and rec.record_id and not rec.key_path:
        body.pop("partitionid", None)  # part of the address; it can't be changed
    if rec.op == Action.UPDATE:
        return "PATCH", path, {"If-Match": rec.etag or "*"}, body
    if rec.op == Action.UPSERT:
        return "PATCH", path, _version_headers(rec), body
    return "DELETE", path, _version_headers(rec), None


def _version_headers(rec: Record) -> dict[str, str]:
    """The change check of an upsert or delete (see `Record.etag`)."""
    if rec.etag:
        return {"If-Match": rec.etag}
    if rec.if_none_match and rec.op == Action.UPSERT:
        return {"If-None-Match": "*"}
    return {}


def delete_multiple_body(t: Target, recs: list[Record]) -> dict[str, Any]:
    """`DeleteMultiple` (elastic tables only) targets: primary key plus partitionid.

    https://learn.microsoft.com/power-apps/developer/data-platform/bulk-operations#deletemultiple
    """
    targets = []
    for r in recs:
        item: dict[str, Any] = {
            "@odata.type": f"Microsoft.Dynamics.CRM.{t.logical_name}",
            t.primary_id: r.record_id,
        }
        if r.partition_id is not None:
            item["partitionid"] = r.partition_id
        targets.append(item)
    return {"Targets": targets}
