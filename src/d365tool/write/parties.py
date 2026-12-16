"""Party lists (to, cc, required attendees, ...) of existing activities.

Activity parties can only be written through their activity: a PATCH of the activity with
the `<activity>_activity_parties` collection sets its parties
(https://learn.microsoft.com/power-apps/developer/data-platform/activityparty-entity). That
collection is treated as the complete list, so before an update the current parties are
read and kept for every party list the row doesn't write; `party_mode: append` keeps the
current parties of the written lists too (new ones are added, exact repeats dropped), and
`replace` (the default) swaps them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from d365tool.metadata.models import EntityMeta
from d365tool.write.payloads import Record
from d365tool.write.prepare import party_collection
from d365tool.write.spec import Action

CHUNK = 20
LOGICAL = "@Microsoft.Dynamics.CRM.lookuplogicalname"
QueryFn = Callable[[str, dict[str, Any]], Awaitable[list[dict[str, Any]]]]


def needs_merge(rec: Record) -> bool:
    return (
        bool(rec.party_modes) and rec.op in (Action.UPDATE, Action.UPSERT) and bool(rec.record_id)
    )


async def read_parties(
    records: list[Record], query: QueryFn
) -> tuple[dict[str, list[dict[str, Any]]], int]:
    """Current parties by activity id (lower case), and the requests made."""
    ids = list(dict.fromkeys(str(r.record_id).lower() for r in records if needs_merge(r)))
    out: dict[str, list[dict[str, Any]]] = {i: [] for i in ids}
    requests = 0
    for start in range(0, len(ids), CHUNK):
        chunk = ids[start : start + CHUNK]
        params = {
            "$select": "participationtypemask,_partyid_value,addressused,_activityid_value",
            "$filter": " or ".join(f"_activityid_value eq {i}" for i in chunk),
        }
        for p in await query("activityparties", params):
            aid = str(p.get("_activityid_value") or "").lower()
            if aid in out:
                out[aid].append(p)
        requests += 1
    return out, requests


def party_types(existing: dict[str, list[dict[str, Any]]]) -> set[str]:
    return {
        str(p[f"_partyid_value{LOGICAL}"])
        for ps in existing.values()
        for p in ps
        if p.get("_partyid_value") and p.get(f"_partyid_value{LOGICAL}")
    }


def _as_item(p: dict[str, Any], sets: dict[str, str]) -> dict[str, Any] | None:
    mask = p.get("participationtypemask")
    pid = p.get("_partyid_value")
    if pid:
        kind = str(p.get(f"_partyid_value{LOGICAL}") or "")
        es = sets.get(kind)
        if not es:
            return None
        return {"participationtypemask": mask, f"partyid_{kind}@odata.bind": f"/{es}({pid})"}
    if p.get("addressused"):
        return {"participationtypemask": mask, "addressused": p["addressused"]}
    return None


def _key(item: dict[str, Any]) -> tuple[Any, ...]:
    binds = sorted((k, str(v).lower()) for k, v in item.items() if k.endswith("@odata.bind"))
    return (
        item.get("participationtypemask"),
        tuple(binds),
        str(item.get("addressused") or "").lower(),
    )


def merge(
    entity: EntityMeta,
    records: list[Record],
    existing: dict[str, list[dict[str, Any]]],
    sets: dict[str, str],
) -> list[str]:
    """Put the kept current parties into each update's party collection; returns warnings."""
    coll = party_collection(entity)
    warnings: list[str] = []
    for r in records:
        if not needs_merge(r):
            continue
        new = list(r.body.get(coll) or [])
        kept: list[dict[str, Any]] = []
        for p in existing.get(str(r.record_id).lower(), []):
            mode = r.party_modes.get(str(p.get("participationtypemask")))
            if mode == "replace":
                continue
            item = _as_item(p, sets)
            if item is None:
                warnings.append(f"row {r.row}: a current party couldn't be kept (unknown type)")
                continue
            kept.append(item)
        seen = {_key(i) for i in kept}
        r.body[coll] = kept + [i for i in new if _key(i) not in seen]
    return warnings
