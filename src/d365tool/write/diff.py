"""Ignore unchanged columns: read matched records and drop values that already hold."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from d365tool.metadata.models import AttributeMeta, EntityMeta
from d365tool.write.payloads import Record
from d365tool.write.prepare import STATE_ATTRS, Binding, LookupFn, RowIssue
from d365tool.write.spec import Action

DIFF_CHUNK = 100
_BIND = "@odata.bind"


def _dt(v: Any) -> Any:
    s = str(v)
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return s
    if len(str(v)) <= 10:
        return d.date()
    return (d.replace(tzinfo=UTC) if d.tzinfo is None else d.astimezone(UTC)).replace(microsecond=0)


def same(attr: AttributeMeta, new: Any, current: Any) -> bool:
    if new is None or current is None:
        return new is None and current is None
    t = attr.attribute_type
    if attr.is_lookup:
        guid = str(new).rsplit("(", 1)[-1].rstrip(")")
        return guid.lower() == str(current).lower()
    if t == "MultiSelectPicklist":
        return {s.strip() for s in str(new).split(",")} == {
            s.strip() for s in str(current).split(",")
        }
    if t == "DateTime":
        return _dt(new) == _dt(current)
    if t in ("Decimal", "Double", "Money", "Integer", "BigInt", "Picklist", "State", "Status"):
        try:
            return abs(float(new) - float(current)) < 1e-9
        except (TypeError, ValueError):
            return False
    if t == "Uniqueidentifier":
        return str(new).lower() == str(current).lower()
    return new == current


def _keys(rec: Record, by_key: dict[str, Binding], entity: EntityMeta) -> dict[str, AttributeMeta]:
    """Body key -> attribute, for the keys that can be compared."""
    out: dict[str, AttributeMeta] = {}
    for k in rec.body:
        if k.endswith(_BIND):
            b = by_key.get(k)
            if b is not None:
                out[k] = b.attr
            else:
                b = next(
                    (x for x in by_key.values() if x.navs and k[: -len(_BIND)] in x.navs.values()),
                    None,
                )
                if b is not None:
                    out[k] = b.attr
        else:
            a = entity.attribute(k)
            if a is not None and a.attribute_type != "PartyList" and not a.is_image:
                out[k] = a
    return out


async def drop_unchanged(
    entity: EntityMeta,
    bindings: list[Binding],
    records: list[Record],
    query: LookupFn,
) -> tuple[list[Record], list[RowIssue], int]:
    """Remove values equal to the current ones. Records with nothing left are returned as
    UNCHANGED issues. Returns kept records, unchanged rows and the number of reads."""
    pk = entity.primary_id_attribute.lower()
    by_key = {b.body_key: b for b in bindings if b.nav or b.lookup is None}
    cands = [r for r in records if r.op in (Action.UPDATE, Action.UPSERT) and r.record_id]
    if not cands:
        return records, [], 0
    select: set[str] = set()
    for r in cands:
        for a in _keys(r, by_key, entity).values():
            select.add(f"_{a.logical_name}_value" if a.is_lookup else a.logical_name)
        if r.state:
            select.update(k for k in STATE_ATTRS if k in r.state)
    current: dict[str, dict[str, Any]] = {}
    ids = list(dict.fromkeys(r.record_id.lower() for r in cands if r.record_id))
    reads = 0
    for start in range(0, len(ids), DIFF_CHUNK):
        chunk = ids[start : start + DIFF_CHUNK]
        vals = ",".join(f"'{i}'" for i in chunk)
        params = {
            "$select": ",".join(sorted({pk, *select})),
            "$filter": f"Microsoft.Dynamics.CRM.In(PropertyName='{pk}',PropertyValues=[{vals}])",
        }
        reads += 1
        for rec in await query(entity.entity_set_name, params):
            current[str(rec.get(pk)).lower()] = rec
    kept: list[Record] = []
    unchanged: list[RowIssue] = []
    cand_rows = {r.row for r in cands}
    for r in records:
        cur = current.get((r.record_id or "").lower()) if r.row in cand_rows else None
        if cur is None:
            kept.append(r)
            continue
        for k, a in _keys(r, by_key, entity).items():
            col = f"_{a.logical_name}_value" if a.is_lookup else a.logical_name
            if col in cur and same(a, r.body[k], cur[col]):
                del r.body[k]
        if r.state and all(
            k in cur and cur[k] is not None and int(cur[k]) == v for k, v in r.state.items()
        ):
            r.state = None
        if not r.body and not r.has_followups:
            unchanged.append(
                RowIssue(
                    row=r.row,
                    code="UNCHANGED",
                    message="no column differs from the current record",
                    match_key=r.match_key,
                    record_id=r.record_id,
                )
            )
            continue
        if r.op == Action.UPSERT:
            r.op = Action.UPDATE
        kept.append(r)
    return kept, unchanged, reads
