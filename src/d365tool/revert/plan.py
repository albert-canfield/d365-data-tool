"""The revert plan: what undoing a run would write, built from its revert data.

Per record the run wrote (`revert.data`):

- an update (or an upsert that found its record) writes back the values the record had
  before the run, only in the columns the run wrote;
- a create (or an upsert that made its record) deletes the record;
- a delete recreates the record with the same id and its values before the run;
- other operations (merge, assign, actions...) can't be undone automatically: listed.

A record changed again since the run is skipped and listed ("changed since the run"):
its current values in the columns the run wrote must still be the ones the run wrote (a
record the run created must still hold them too, and one it deleted must still be gone).
Each kept record carries its current version, so the revert is written with `If-Match`.

Local files the run replaced go back to their earlier version, files it made are
removed, each only while it is still as the run left it. What went outside is listed:
it can't be recalled.

Job runs are undone in reverse order (a flow's last job first), and within a job run its
destinations in reverse order. The plan is plain JSON (`revert-plan.json`).
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from d365tool.jobs.revert_run import NOT_SENT_TYPES, readable_attrs
from d365tool.metadata.models import AttributeMeta, EntityMeta
from d365tool.revert.data import RevertData, file_hash
from d365tool.revert.status import UNDOABLE
from d365tool.write.changes import is_placeholder, record_values
from d365tool.write.compare import (
    LOOKUP_NAME,
    CurrentValues,
    column_attrs,
    compare_values,
    result_column,
    shown,
    values_same,
    version_of,
)
from d365tool.write.prepare import STATE_ATTRS

PLAN_FILE = "revert-plan.json"
FORMAT = 1
BIND = "@odata.bind"
NO_RECORD = "(no record)"
DELETED = "(deleted)"
# What each revert operation is called in the confirmation and the workbook.
OP_LABELS = {"restore": "restore", "delete": "delete created", "recreate": "recreate deleted"}

Fetch = Callable[[str, str], Awaitable[list[dict[str, Any]]]]
# Logical name -> entity set (None when unknown).
SetOf = Callable[[str], Awaitable[str | None]]


class PlanError(Exception):
    """The revert can't be planned (the reason is shown)."""


def nav_for(meta: EntityMeta, attr: AttributeMeta, target: str | None) -> str:
    """The single-valued navigation property a write binds `attr` to `target` through."""
    rels = [
        r for r in meta.many_to_one if r.referencing_attribute.lower() == attr.logical_name.lower()
    ]
    for r in rels:
        if target and r.referenced_entity.lower() == target.lower():
            if r.referencing_navigation_property:
                return r.referencing_navigation_property
    if len(rels) == 1 and rels[0].referencing_navigation_property:
        return rels[0].referencing_navigation_property
    if attr.attribute_type == "Owner":
        return "ownerid"
    if len(attr.targets) > 1 and target:
        return f"{attr.logical_name}_{target}"
    return attr.logical_name


def _lookup_target(attr: AttributeMeta, rec: dict[str, Any]) -> str | None:
    col = result_column(attr)
    t = rec.get(col + LOOKUP_NAME)
    if not t and len(attr.targets) == 1:
        t = attr.targets[0]
    return str(t) if t else None


def _skippable(a: AttributeMeta) -> str | None:
    """Why a written column can't be written back, if so."""
    if a.is_file or a.is_image:
        return "file and image columns can't be restored"
    if a.attribute_type == "PartyList":
        return "party lists (activity parties) can't be restored"
    if a.attribute_type in ("Virtual", "EntityName"):
        return "computed column"
    return None


class _Dataverse:
    """Plans one Dataverse destination of one job run."""

    def __init__(
        self,
        target: dict[str, Any],
        meta: EntityMeta,
        fetch: Fetch,
        set_of: SetOf,
    ) -> None:
        self.t = target
        self.meta = meta
        self.fetch = fetch
        self.set_of = set_of
        self.cols = column_attrs(meta)
        self.pk = meta.primary_id_attribute.lower()
        self.sets: dict[str, str] = {}

    async def _set(self, logical: str | None) -> str | None:
        if not logical:
            return None
        key = logical.lower()
        if key not in self.sets:
            got = await self.set_of(key)
            if got:
                self.sets[key] = got
        return self.sets.get(key)

    async def _sets_for(self, recs: list[dict[str, Any]], attrs: list[AttributeMeta]) -> None:
        for a in attrs:
            if not a.is_lookup:
                continue
            for r in recs:
                await self._set(_lookup_target(a, r or {}))

    def _written_attrs(self, written: dict[str, Any]) -> tuple[dict[str, list[str]], list[str]]:
        """(attribute -> body keys that wrote it, notes on columns that can't go back)."""
        out: dict[str, list[str]] = {}
        notes: list[str] = []
        body = written.get("body") or {}
        for key in body:
            if key.startswith("@"):
                continue
            if key.endswith(BIND):
                a = self.cols.get(key[: -len(BIND)].lower())
            elif "@" in key:
                continue
            else:
                a = self.meta.attribute(key)
            if a is None or a.is_primary_id:
                continue
            why = _skippable(a)
            if why:
                notes.append(f"{a.logical_name}: {why}")
                continue
            out.setdefault(a.logical_name, []).append(key)
        for key in written.get("state") or {}:
            if self.meta.attribute(key) is not None:
                out.setdefault(key.lower(), [])
        for f in written.get("files") or []:
            name = f.get("attribute") if isinstance(f, dict) else None
            if name:
                notes.append(f"{name}: file and image columns can't be restored")
        return out, notes

    def _values(self, written: dict[str, Any]) -> dict[str, Any]:
        """The written columns the change check compares (file, image and party columns
        left out)."""
        out = {}
        for col, v in record_values(written).items():
            a = self.cols.get(str(col).lower())
            if a is not None and _skippable(a):
                continue
            out[col] = v
        return out

    def _show(self, a: AttributeMeta, rec: dict[str, Any] | None) -> Any:
        return shown(a, rec, self.sets) if rec else None

    async def _bind(self, a: AttributeMeta, rec: dict[str, Any]) -> tuple[str, Any] | None:
        """(body key, value) that sets lookup `a` to its value in `rec`; None when the
        target's entity set isn't known."""
        guid = rec.get(result_column(a))
        target = _lookup_target(a, rec)
        es = await self._set(target)
        if guid is None or not es:
            return None
        return f"{nav_for(self.meta, a, target)}{BIND}", f"/{es}({guid})"

    async def restore_body(
        self, written: dict[str, Any], before: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, int], list[str]]:
        """(body, state, notes) that write back the values before the run."""
        attrs, notes = self._written_attrs(written)
        read = {c.lower() for c in (self.t.get("options") or {}).get("read") or []}
        body: dict[str, Any] = {}
        state: dict[str, int] = {}
        for name, keys in attrs.items():
            a = self.meta.attribute(name)
            assert a is not None
            if read and name not in read:
                notes.append(f"{name}: its value before the run wasn't kept")
                continue
            if name in STATE_ATTRS:
                v = before.get(name)
                if v is not None:
                    state[name] = int(v)
                continue
            if a.is_lookup:
                if before.get(result_column(a)) is None:
                    for k in [k for k in keys if k.endswith(BIND)] or [
                        f"{nav_for(self.meta, a, None)}{BIND}"
                    ]:
                        body[k] = None
                    continue
                # A polymorphic lookup goes back through its earlier target's property.
                got = await self._bind(a, before)
                if got is None:
                    notes.append(f"{name}: the table of its value isn't known")
                else:
                    body[got[0]] = got[1]
                continue
            body[a.logical_name] = before.get(a.logical_name)
        return body, state, notes

    async def recreate_body(
        self, before: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, int], list[str]]:
        """(body, state, notes) that create the record again as it was."""
        body: dict[str, Any] = {}
        notes: list[str] = []
        for a in readable_attrs(self.meta):
            name = a.logical_name
            if (
                a.is_primary_id
                or not a.is_valid_for_create
                or name in STATE_ATTRS
                or a.attribute_type in NOT_SENT_TYPES
            ):
                continue
            raw = before.get(result_column(a))
            if raw is None:
                continue
            if a.is_lookup:
                got = await self._bind(a, before)
                if got is None:
                    notes.append(f"{name}: the table of its value isn't known")
                else:
                    body[got[0]] = got[1]
                continue
            body[name] = raw
        over = self.meta.attribute("overriddencreatedon")
        if over is not None and over.is_valid_for_create and before.get("createdon"):
            body.setdefault("overriddencreatedon", before["createdon"])
        state: dict[str, int] = {}
        code, reason = before.get("statecode"), before.get("statuscode")
        if code not in (None, 0):
            state = {"statecode": int(code)}
            if reason is not None:
                state["statuscode"] = int(reason)
        elif reason is not None and self.meta.attribute("statuscode") is not None:
            body["statuscode"] = int(reason)
        return body, state, notes

    def _reader(self, attrs: list[AttributeMeta]) -> CurrentValues:
        return CurrentValues(self.meta, attrs, self.fetch, versions=True)

    async def plan(self, records: list[dict[str, Any]]) -> tuple[list[Any], list[Any]]:
        """(actions, skipped) for this destination's written records."""
        t = self.t
        actions: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        def skip(r: dict[str, Any], why: str, fields: list[Any] | None = None) -> None:
            skipped.append(
                {
                    "record_id": r.get("record_id"),
                    "key": r.get("key_path"),
                    "was": _was(r),
                    "why": why,
                    "fields": fields or [],
                }
            )

        restore: list[dict[str, Any]] = []
        delete: list[dict[str, Any]] = []
        recreate: list[dict[str, Any]] = []
        for r in records:
            if r.get("result") not in UNDOABLE:
                continue
            w = r.get("written") or {}
            op = r["op"]
            if not r.get("record_id") and isinstance(r.get("before"), dict):
                # Addressed by an alternate key: the id the record had when it was read.
                r["record_id"] = r["before"].get(self.pk)
            if t.get("state") != "ok":
                skip(r, f"not revertible: {t.get('note') or 'its revert data is incomplete'}")
            elif w.get("request") or op not in ("create", "update", "upsert", "delete"):
                skip(r, f"a {op} can't be undone automatically")
            elif w.get("also_ids"):
                skip(r, "the row wrote several records (on_multiple: update_all)")
            elif not r.get("record_id") or is_placeholder(r["record_id"]):
                skip(r, "the record's id isn't known")
            elif op == "delete":
                if r.get("before") is None:
                    skip(r, "its values before the run weren't kept")
                else:
                    recreate.append(r)
            elif op == "create" or (op == "upsert" and r.get("found") is False):
                delete.append(r)
            elif op == "upsert" and r.get("found") is None:
                skip(r, "it isn't known whether the upsert created or updated the record")
            elif r.get("before") is None:
                skip(r, "its values before the run weren't kept")
            else:
                restore.append(r)

        def probe(rs: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [
                {"row": k, "op": "update", "record_id": r["record_id"]} for k, r in enumerate(rs)
            ]

        written_attrs: dict[str, AttributeMeta] = {}
        for r in [*restore]:
            names, _ = self._written_attrs(r.get("written") or {})
            for n in names:
                a = self.meta.attribute(n)
                if a is not None and a.is_valid_for_read:
                    written_attrs[n] = a
        for r in delete:
            for n in self._written_attrs(r.get("written") or {})[0]:
                a = self.meta.attribute(n)
                if a is not None and a.is_valid_for_read:
                    written_attrs.setdefault(n, a)
        now_restore = await self._reader(list(written_attrs.values())).read(probe(restore))
        now_delete = await self._reader(readable_attrs(self.meta)).read(probe(delete))
        now_recreate = await self._reader([]).read(probe(recreate))
        await self._sets_for(
            [*(r.get("before") or {} for r in restore), *now_restore.values()],
            list(written_attrs.values()),
        )
        await self._sets_for(
            [*(r.get("before") or {} for r in recreate), *now_delete.values()],
            [a for a in readable_attrs(self.meta) if a.is_lookup and a.is_valid_for_create],
        )

        for k, r in enumerate(restore):
            cur = now_restore.get(k)
            w = r.get("written") or {}
            before = r["before"] or {}
            names, _ = self._written_attrs(w)
            fields = [
                [n, self._show(a, cur), self._show(a, before)]
                for n in names
                if (a := self.meta.attribute(n)) is not None
            ]
            if cur is None:
                skip(r, "the record no longer exists", fields)
                continue
            _, changed = compare_values(self.cols, self._values(w), cur, {})
            if changed:
                skip(r, "changed since the run: " + ", ".join(changed), fields)
                continue
            body, state, notes = await self.restore_body(w, before)
            if not body and not state:
                skip(r, "nothing it wrote can be written back" + _notes(notes), fields)
                continue
            if all(
                values_same(a, before.get(result_column(a)), cur.get(result_column(a)))
                for n in names
                if (a := self.meta.attribute(n)) is not None
            ):
                skip(r, "already holds the values it had before the run", fields)
                continue
            actions.append(
                _action("restore", r, body, state, version_of(cur), fields, notes, now=cur)
            )
        for k, r in enumerate(delete):
            cur = now_delete.get(k)
            w = r.get("written") or {}
            names, _ = self._written_attrs(w)
            fields = [
                [n, self._show(a, cur), DELETED]
                for n in names
                if (a := self.meta.attribute(n)) is not None
            ]
            if cur is None:
                skip(r, "the record it created no longer exists", fields)
                continue
            _, changed = compare_values(self.cols, self._values(w), cur, {})
            if changed:
                skip(r, "changed since the run: " + ", ".join(changed), fields)
                continue
            actions.append(_action("delete", r, {}, {}, version_of(cur), fields, [], now=cur))
        for k, r in enumerate(recreate):
            cur = now_recreate.get(k)
            before = r["before"] or {}
            body, state, notes = await self.recreate_body(before)
            fields = []
            for col in [*body, *state]:
                name = col[: -len(BIND)] if col.endswith(BIND) else col
                a = self.cols.get(name.lower())
                if a is not None:
                    fields.append([a.logical_name, NO_RECORD, self._show(a, before)])
            if cur is not None:
                skip(r, "a record with its id exists again", fields)
                continue
            actions.append(_action("recreate", r, body, state, None, fields, notes, now=None))
        return actions, skipped


def _notes(notes: list[str]) -> str:
    return f" ({'; '.join(notes)})" if notes else ""


def _was(r: dict[str, Any]) -> str:
    op = r["op"]
    if op == "upsert":
        return "upsert (created)" if r.get("found") is False else "upsert (updated)"
    return op


def _action(
    op: str,
    r: dict[str, Any],
    body: dict[str, Any],
    state: dict[str, int],
    etag: str | None,
    fields: list[Any],
    notes: list[str],
    *,
    now: dict[str, Any] | None,
) -> dict[str, Any]:
    w = r.get("written") or {}
    return {
        "op": op,
        "record_id": r["record_id"],
        "key": r.get("key_path"),
        "partition_id": w.get("partition_id"),
        "was": _was(r),
        "body": body,
        "state": state,
        "etag": etag,
        "fields": fields,
        "notes": notes,
        "now": {k: v for k, v in (now or {}).items() if k != "@odata.etag"} if now else None,
    }


class _OData:
    """Plans one Finance & Operations / Business Central destination of one job run."""

    def __init__(self, target: dict[str, Any], client: Any) -> None:
        from d365tool.metadata.odata import ODataEntity

        self.t = target
        self.entity = ODataEntity.model_validate(target["meta"])
        self.client = client
        self.types = self.entity.types()

    async def read(self, keys: dict[str, Any]) -> dict[str, Any] | None:
        from d365tool.connectors.odata import ODataError, key_predicate

        path = await self.client.entity_path(self.entity.name) + key_predicate(keys, self.types)
        try:
            resp = await self.client.request("GET", path)
        except ODataError as e:
            if e.status == 404:
                return None
            raise
        return resp.json() if resp.content else None

    def _writable(self, name: str) -> bool:
        p = self.entity.prop(name)
        return p is not None and not p.read_only

    async def plan(self, records: list[dict[str, Any]]) -> tuple[list[Any], list[Any]]:
        actions: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        keys_of = set(self.entity.keys)
        for r in records:
            if r.get("result") not in UNDOABLE:
                continue
            keys = json.loads(r["record_id"]) if r.get("record_id") else {}
            values = (r.get("written") or {}).get("values") or {}
            fields_w = [f for f in values if f not in keys_of]

            def skip(why: str, fields: list[Any], r: dict[str, Any] = r) -> None:
                skipped.append(
                    {
                        "record_id": r.get("key_path"),
                        "key": r.get("key_path"),
                        "was": r["op"],
                        "why": why,
                        "fields": fields,
                    }
                )

            if self.t.get("state") != "ok":
                skip(f"not revertible: {self.t.get('note') or 'incomplete'}", [])
                continue
            if not keys:
                skip("the record's key isn't known", [])
                continue
            cur = await self.read(keys)
            before = r.get("before") or {}
            op = r["op"]
            if op == "delete":
                fields = [[f, NO_RECORD, v] for f, v in before.items() if not f.startswith("@")]
                if cur is not None:
                    skip("a record with its key exists again", fields)
                    continue
                body = {
                    f: v
                    for f, v in before.items()
                    if not f.startswith("@") and v is not None and self._writable(f)
                }
                actions.append(_odata_action("recreate", r, keys, body, None, fields))
                continue
            changed = [f for f in fields_w if cur is not None and not _same(values[f], cur.get(f))]
            if op == "create":
                fields = [[f, (cur or {}).get(f), DELETED] for f in fields_w]
                if cur is None:
                    skip("the record it created no longer exists", fields)
                elif changed:
                    skip("changed since the run: " + ", ".join(changed), fields)
                else:
                    actions.append(
                        _odata_action("delete", r, keys, {}, cur.get("@odata.etag"), fields, cur)
                    )
                continue
            fields = [[f, (cur or {}).get(f), before.get(f)] for f in fields_w]
            if not r.get("before"):
                skip("its values before the run weren't kept", fields)
            elif cur is None:
                skip("the record no longer exists", fields)
            elif changed:
                skip("changed since the run: " + ", ".join(changed), fields)
            else:
                body = {f: before.get(f) for f in fields_w if self._writable(f)}
                actions.append(
                    _odata_action("restore", r, keys, body, cur.get("@odata.etag"), fields, cur)
                )
        return actions, skipped


def _same(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return (a in (None, "")) and (b in (None, ""))
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return str(a) == str(b)


def _odata_action(
    op: str,
    r: dict[str, Any],
    keys: dict[str, Any],
    body: dict[str, Any],
    etag: str | None,
    fields: list[Any],
    now: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "op": op,
        "record_id": r.get("record_id"),
        "keys": keys,
        "key": r.get("key_path"),
        "was": r["op"],
        "body": body,
        "state": {},
        "etag": etag,
        "fields": fields,
        "notes": [],
        "now": now,
    }


def plan_files(rd: RevertData, source: dict[str, Any]) -> tuple[list[Any], list[Any]]:
    """(file actions, files skipped) of one job run."""
    acts: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for f in rd.files():
        path = Path(f["path"])
        common = {**source, "label": f.get("label") or "", "path": str(path)}
        now = file_hash(path) or ""
        if now != (f.get("hash_after") or ""):
            why = "it is gone" if not now else "it changed since the run"
            skipped.append({**common, "why": why})
            continue
        if f["existed"]:
            backup = rd.folder / str(f["backup"]) if f.get("backup") else None
            if backup is None or not backup.is_file():
                skipped.append({**common, "why": "its earlier version kept by the run is gone"})
                continue
            acts.append({**common, "op": "restore", "backup": str(backup), "hash": now})
        elif now:
            acts.append({**common, "op": "remove", "backup": None, "hash": now})
        else:
            skipped.append({**common, "why": "the run made it and it is already gone"})
    return acts, skipped


async def build_plan(
    run: dict[str, Any],
    sources: list[tuple[int | None, Path]],
    *,
    conns: Any,
    metadata: Any = None,
    log: Callable[[str], None] = lambda m: None,
) -> dict[str, Any]:
    """The revert plan of `run` (a job, flow or revert run) from the revert data of its
    job runs (`sources`: (job run id, run folder) in the order they ran)."""
    plan: dict[str, Any] = {
        "format": FORMAT,
        "run_id": int(run["id"]),
        "kind": run["kind"],
        "name": run.get("target") or "",
        "created_at": time.time(),
        "steps": [],
        "files": [],
        "files_skipped": [],
        "sent": [],
        "warnings": [],
    }
    steps: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for job_run, folder in sources:
        rd = RevertData.open(folder)
        if rd is None:
            plan["warnings"].append(f"run {job_run}: kept no revert data")
            continue
        try:
            info = rd.info()
            source = {"source_run": job_run, "job": info.get("job") or ""}
            for t in rd.targets():
                records = rd.records(t["dest"])
                if not any(r.get("result") in UNDOABLE for r in records):
                    continue
                log(f"planning {t['label']} ({t['entity']}) of run {job_run}")
                if t["kind"] == "dataverse":
                    if t.get("meta") is None:
                        acts: list[Any] = []
                        skipped = [
                            {
                                "record_id": r.get("record_id"),
                                "key": r.get("key_path"),
                                "was": r["op"],
                                "why": "not revertible: the table's metadata wasn't kept",
                                "fields": [],
                            }
                            for r in records
                            if r.get("result") in UNDOABLE
                        ]
                    else:
                        client, set_of = await conns.dataverse(t["profile"], metadata)
                        meta = EntityMeta.model_validate(t["meta"])
                        p = _Dataverse(t, meta, _fetcher(client), set_of)
                        acts, skipped = await p.plan(records)
                else:
                    client = await conns.odata(t["profile"])
                    acts, skipped = await _OData(t, client).plan(records)
                steps.append(
                    {
                        **source,
                        "dest": t["dest"],
                        "label": t["label"],
                        "kind": t["kind"],
                        "profile": t["profile"],
                        "url": t.get("url") or "",
                        "entity": t["entity"],
                        "entity_set": t.get("entity_set"),
                        "primary_id": t.get("primary_id"),
                        "options": t.get("options") or {},
                        "meta": t.get("meta"),
                        "actions": acts,
                        "skipped": skipped,
                    }
                )
            got, gone = plan_files(rd, source)
            files += got
            plan["files_skipped"] += gone
            plan["sent"] += [{**source, **s} for s in rd.sent()]
        finally:
            rd.close()
    plan["steps"] = list(reversed(steps))
    plan["files"] = list(reversed(files))
    return plan


def _fetcher(client: Any) -> Fetch:
    async def fetch(entity_set: str, xml: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        async for page in client.fetchxml(entity_set, xml):
            out.extend(page)
        return out

    return fetch


def totals(plan: dict[str, Any]) -> dict[str, int]:
    """Counts of the whole plan: restore / delete / recreate, files and what's listed."""
    out = {"restore": 0, "delete": 0, "recreate": 0, "skipped": 0}
    for s in plan["steps"]:
        for a in s["actions"]:
            out[a["op"]] += 1
        out["skipped"] += len(s["skipped"])
    out["files_restore"] = sum(1 for f in plan["files"] if f["op"] == "restore")
    out["files_remove"] = sum(1 for f in plan["files"] if f["op"] == "remove")
    out["files_skipped"] = len(plan["files_skipped"])
    out["sent"] = len(plan["sent"])
    return out


def has_work(plan: dict[str, Any]) -> bool:
    return any(s["actions"] for s in plan["steps"]) or bool(plan["files"])


def lines(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """The confirmation's lines: per table (and environment) what the revert writes."""
    out = []
    for s in plan["steps"]:
        counts = {"restore": 0, "delete": 0, "recreate": 0}
        for a in s["actions"]:
            counts[a["op"]] += 1
        what = []
        if counts["restore"]:
            what.append(f"restore {counts['restore']} updated")
        if counts["delete"]:
            what.append(f"delete {counts['delete']} created")
        if counts["recreate"]:
            what.append(f"recreate {counts['recreate']} deleted")
        out.append(
            {
                "table": s["entity"],
                "label": s["label"],
                "job": s.get("job") or "",
                "source_run": s.get("source_run"),
                "profile": s["profile"],
                "url": s.get("url") or "",
                "counts": counts,
                "what": ", ".join(what) or "nothing to write",
                "skipped": len(s["skipped"]),
                "writes": bool(s["actions"]),
            }
        )
    return out


def save(plan: dict[str, Any], folder: Path) -> Path:
    from d365tool.oscompat import atomic_write_text

    path = folder / PLAN_FILE
    atomic_write_text(path, json.dumps(plan, default=str))
    return path


def load(folder: Path | str) -> dict[str, Any]:
    path = Path(folder) / PLAN_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise PlanError(f"the revert plan in {folder} can't be read ({e})") from None
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise PlanError(f"{path} isn't a revert plan this version can apply")
    return data
