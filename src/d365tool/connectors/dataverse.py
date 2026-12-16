"""Dataverse reads besides FetchXML: change tracking, audit history and metadata tables."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from d365tool.client import DataverseClient, DataverseError
from d365tool.jobs.dvsource import (
    FORMATTED,
    FetchColumn,
    all_attribute_columns,
    record_row,
    to_cell,
)
from d365tool.metadata.models import EntityMeta

# Change tracking


@dataclass
class Changes:
    columns: list[str]
    rows: list[dict[str, Any]]
    deleted: list[dict[str, Any]]
    delta_link: str | None
    pages: int = 0


class ChangeTrackingError(ValueError):
    pass


def _is_deleted(rec: dict[str, Any]) -> bool:
    return "$deletedEntity" in str(rec.get("@odata.context", "")) or "@removed" in rec


def tracked_columns(meta: EntityMeta, columns: list[str]) -> tuple[list[str], list[FetchColumn]]:
    """($select names, output columns) for the requested attributes plus the primary id."""
    pk = meta.primary_id_attribute.lower()
    names = [pk] + [c.lower() for c in columns if c.lower() != pk]
    unknown = [n for n in names if meta.attribute(n) is None]
    if unknown:
        raise ChangeTrackingError(f"{meta.logical_name} has no attribute(s) {', '.join(unknown)}")
    select: list[str] = []
    cols: list[FetchColumn] = []
    for n in names:
        a = meta.attribute(n)
        key = f"_{n}_value" if a is not None and a.is_lookup else n
        select.append(key)
        cols.append(FetchColumn(n, (key,)))
    return select, cols


def is_expired_token(e: DataverseError) -> bool:
    text = f"{e.code or ''} {e.message}".lower()
    return e.status in (400, 404, 410, 412) and ("expire" in text or "token" in text)


@dataclass
class ChangesPage:
    columns: list[str]
    rows: list[dict[str, Any]]
    deleted: list[dict[str, Any]]
    delta_link: str | None  # with the last page only


async def iter_changes(
    client: DataverseClient,
    meta: EntityMeta,
    columns: list[str],
    delta_link: str | None = None,
) -> AsyncIterator[ChangesPage]:
    """`read_changes` page by page (one page in memory). Without `columns`, each page's
    columns are the primary id plus the attributes its records carry."""
    if columns:
        select, cols = tracked_columns(meta, columns)
        params: dict[str, Any] | None = {"$select": ",".join(select)}
    else:
        cols, params = [], None
    path = delta_link or meta.entity_set_name
    pk = meta.primary_id_attribute.lower()
    async for page, dl in client.iter_tracked_pages(path, None if delta_link else params):
        records: list[dict[str, Any]] = []
        deleted: list[dict[str, Any]] = []
        for rec in page:
            if _is_deleted(rec):
                rid = rec.get("id") or rec.get(meta.primary_id_attribute)
                reason = rec.get("reason") or (rec.get("@removed") or {}).get("reason")
                deleted.append({"id": rid, "reason": reason or "deleted"})
            else:
                records.append(rec)
        page_cols = cols
        if not cols:
            found = all_attribute_columns(records)
            page_cols = [FetchColumn(pk, (pk,))] + [c for c in found if c.name.lower() != pk]
        yield ChangesPage(
            [c.name for c in page_cols], [record_row(r, page_cols) for r in records], deleted, dl
        )


async def read_changes(
    client: DataverseClient,
    meta: EntityMeta,
    columns: list[str],
    delta_link: str | None = None,
) -> Changes:
    """A full read (no `delta_link`) or the changes since it; returns the next delta link."""
    if columns:
        select, cols = tracked_columns(meta, columns)
        params: dict[str, Any] | None = {"$select": ",".join(select)}
    else:
        cols, params = [], None
    path = delta_link or meta.entity_set_name
    records: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []
    link: str | None = None
    pages = 0
    async for page, dl in client.iter_tracked_pages(path, None if delta_link else params):
        pages += 1
        for rec in page:
            if _is_deleted(rec):
                rid = rec.get("id") or rec.get(meta.primary_id_attribute)
                reason = rec.get("reason") or (rec.get("@removed") or {}).get("reason")
                deleted.append({"id": rid, "reason": reason or "deleted"})
            else:
                records.append(rec)
        link = dl or link
    if not cols:
        pk = meta.primary_id_attribute.lower()
        found = all_attribute_columns(records)
        cols = [FetchColumn(pk, (pk,))] + [c for c in found if c.name.lower() != pk]
    return Changes(
        [c.name for c in cols], [record_row(r, cols) for r in records], deleted, link, pages
    )


# Audit

AUDIT_COLUMNS = [
    "audit_id",
    "created_on",
    "operation",
    "action",
    "record_id",
    "user_id",
    "user_name",
    "attribute",
    "old_value",
    "new_value",
    "old_label",
    "new_label",
]


def odata_datetime(value: str) -> str:
    """An ISO date or date-time as an OData DateTimeOffset literal (UTC when no zone)."""
    v = value.strip()
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"'{value}' is not an ISO 8601 date or date-time") from None
    if dt.tzinfo is None:
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return dt.isoformat()


def audit_filter(entity: str, since: str | None, until: str | None, operations: list[int]) -> str:
    parts = [f"objecttypecode eq '{entity}'"]
    if since:
        parts.append(f"createdon ge {odata_datetime(since)}")
    if until:
        parts.append(f"createdon lt {odata_datetime(until)}")
    if operations:
        parts.append("(" + " or ".join(f"operation eq {o}" for o in operations) + ")")
    return " and ".join(parts)


def _changed(detail: dict[str, Any]) -> list[tuple[str, Any, Any, Any, Any]]:
    """(attribute, old, new, old label, new label) for each attribute in an audit detail."""
    old = detail.get("OldValue") or {}
    new = detail.get("NewValue") or {}
    names: dict[str, str] = {}
    for rec in (old, new):
        for k in rec:
            if "@" in k:
                continue
            name = k[1:-6] if k.startswith("_") and k.endswith("_value") else k
            names.setdefault(name.lower(), k)
    out = []
    for name, key in names.items():
        out.append(
            (
                name,
                to_cell(old.get(key)),
                to_cell(new.get(key)),
                old.get(key + FORMATTED),
                new.get(key + FORMATTED),
            )
        )
    return out


@dataclass
class AuditResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    audits: int = 0
    detail_requests: int = 0
    warnings: list[str] = field(default_factory=list)


async def read_audit(
    client: DataverseClient,
    entity: str,
    *,
    since: str | None,
    until: str | None,
    operations: list[int],
    attributes: list[str],
    details: bool = True,
    concurrency: int = 4,
) -> AuditResult:
    res = AuditResult(AUDIT_COLUMNS, [])
    async for rows in iter_audit(
        client,
        entity,
        since=since,
        until=until,
        operations=operations,
        attributes=attributes,
        details=details,
        concurrency=concurrency,
        stats=res,
    ):
        res.rows += rows
    return res


async def iter_audit(
    client: DataverseClient,
    entity: str,
    *,
    since: str | None,
    until: str | None,
    operations: list[int],
    attributes: list[str],
    details: bool = True,
    concurrency: int = 4,
    stats: AuditResult | None = None,
) -> AsyncIterator[list[dict[str, Any]]]:
    """Audit rows one page of audit records at a time (their details fetched with that
    page); `stats` counts audits and detail requests as they go."""
    params = {
        "$select": "auditid,createdon,operation,action,_objectid_value,_userid_value",
        "$filter": audit_filter(entity, since, until, operations),
        "$orderby": "createdon asc",
    }
    st = stats if stats is not None else AuditResult(AUDIT_COLUMNS, [])
    wanted = {a.lower() for a in attributes}
    sem = asyncio.Semaphore(concurrency)

    async def detail(aid: str) -> dict[str, Any]:
        async with sem:
            st.detail_requests += 1
            data = await client.get(f"audits({aid})/Microsoft.Dynamics.CRM.RetrieveAuditDetails()")
            return data.get("AuditDetail") or {}

    async for audits in client.iter_pages("audits", params):
        st.audits += len(audits)
        found: list[Any] = [{}] * len(audits)
        if details and audits:
            found = await asyncio.gather(*(detail(a["auditid"]) for a in audits))
        rows: list[dict[str, Any]] = []
        for a, d in zip(audits, found, strict=True):
            base = {
                "audit_id": a.get("auditid"),
                "created_on": a.get("createdon"),
                "operation": a.get("operation" + FORMATTED) or a.get("operation"),
                "action": a.get("action" + FORMATTED) or a.get("action"),
                "record_id": a.get("_objectid_value"),
                "user_id": a.get("_userid_value"),
                "user_name": a.get("_userid_value" + FORMATTED),
            }
            changes = [c for c in _changed(d) if not wanted or c[0] in wanted]
            if not changes:
                if not wanted:
                    rows.append({**base, **dict.fromkeys(AUDIT_COLUMNS[7:])})
                continue
            for name, old, new, old_l, new_l in changes:
                rows.append(
                    {
                        **base,
                        "attribute": name,
                        "old_value": old,
                        "new_value": new,
                        "old_label": old_l,
                        "new_label": new_l,
                    }
                )
        yield rows


# Metadata tables

METADATA_COLUMNS: dict[str, list[str]] = {
    "entities": [
        "logical_name",
        "entity_set_name",
        "display_name",
        "primary_id_attribute",
        "primary_name_attribute",
        "object_type_code",
        "change_tracking_enabled",
        "attribute_count",
    ],
    "attributes": [
        "entity",
        "logical_name",
        "display_name",
        "attribute_type",
        "attribute_type_name",
        "is_primary_id",
        "is_primary_name",
        "valid_for_read",
        "valid_for_create",
        "valid_for_update",
        "max_length",
        "targets",
        "option_set_name",
        "datetime_behavior",
    ],
    "optionsets": [
        "entity",
        "attribute",
        "option_set_name",
        "is_global",
        "value",
        "label",
        "state",
    ],
    "relationships": [
        "entity",
        "kind",
        "schema_name",
        "referenced_entity",
        "referenced_attribute",
        "referencing_entity",
        "referencing_attribute",
        "navigation_property",
        "intersect_entity",
    ],
    "keys": ["entity", "key_name", "key_attributes"],
}


def _b(v: bool | None) -> int | None:
    return None if v is None else int(v)


def metadata_rows(kind: str, metas: list[EntityMeta]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for m in metas:
        e = m.logical_name
        if kind == "entities":
            rows.append(
                {
                    "logical_name": e,
                    "entity_set_name": m.entity_set_name,
                    "display_name": m.display_name,
                    "primary_id_attribute": m.primary_id_attribute,
                    "primary_name_attribute": m.primary_name_attribute,
                    "object_type_code": m.object_type_code,
                    "change_tracking_enabled": _b(m.change_tracking_enabled),
                    "attribute_count": len(m.attributes) or None,
                }
            )
        elif kind == "attributes":
            for a in sorted(m.attributes.values(), key=lambda x: x.logical_name):
                rows.append(
                    {
                        "entity": e,
                        "logical_name": a.logical_name,
                        "display_name": a.display_name,
                        "attribute_type": a.attribute_type,
                        "attribute_type_name": a.attribute_type_name,
                        "is_primary_id": int(a.is_primary_id),
                        "is_primary_name": int(a.is_primary_name),
                        "valid_for_read": int(a.is_valid_for_read),
                        "valid_for_create": int(a.is_valid_for_create),
                        "valid_for_update": int(a.is_valid_for_update),
                        "max_length": a.max_length,
                        "targets": ",".join(a.targets) or None,
                        "option_set_name": a.option_set_name,
                        "datetime_behavior": a.datetime_behavior,
                    }
                )
        elif kind == "optionsets":
            for a in sorted(m.attributes.values(), key=lambda x: x.logical_name):
                for o in a.options:
                    rows.append(
                        {
                            "entity": e,
                            "attribute": a.logical_name,
                            "option_set_name": a.option_set_name,
                            "is_global": int(a.option_set_is_global),
                            "value": o.value,
                            "label": o.label,
                            "state": o.state,
                        }
                    )
        elif kind == "relationships":
            for k, rels in (("many_to_one", m.many_to_one), ("one_to_many", m.one_to_many)):
                for r in rels:
                    nav = (
                        r.referencing_navigation_property
                        if k == "many_to_one"
                        else r.referenced_navigation_property
                    )
                    rows.append(
                        {
                            "entity": e,
                            "kind": k,
                            "schema_name": r.schema_name,
                            "referenced_entity": r.referenced_entity,
                            "referenced_attribute": r.referenced_attribute,
                            "referencing_entity": r.referencing_entity,
                            "referencing_attribute": r.referencing_attribute,
                            "navigation_property": nav,
                            "intersect_entity": None,
                        }
                    )
            for r in m.many_to_many:
                mine = r.entity1.lower() == e.lower()
                rows.append(
                    {
                        "entity": e,
                        "kind": "many_to_many",
                        "schema_name": r.schema_name,
                        "referenced_entity": r.entity1,
                        "referenced_attribute": None,
                        "referencing_entity": r.entity2,
                        "referencing_attribute": None,
                        "navigation_property": r.entity1_navigation_property
                        if mine
                        else r.entity2_navigation_property,
                        "intersect_entity": r.intersect_entity,
                    }
                )
        else:
            for key in m.keys:
                rows.append(
                    {
                        "entity": e,
                        "key_name": key.logical_name,
                        "key_attributes": ",".join(key.key_attributes),
                    }
                )
    return rows
