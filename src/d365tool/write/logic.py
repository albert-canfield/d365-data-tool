"""Switch a table's plug-in steps, classic workflows and auditing off for a load, then on.

Each item is recorded in the profile's store before it is switched off and marked restored
once it is back on, so a crash in between leaves a record: the next job run against the
profile, or `d365 runs restore-logic`, switches it back on.

What is switched off:

- plug-ins: the table's enabled custom (not system) SDK message processing steps for the
  messages the action sends (every message for actions without a fixed list), but not the
  steps of real-time workflows (`SYNC_WORKFLOW_PLUGIN`): Dataverse owns those, deleting the
  step when its workflow is switched off and making a new one when it is switched on;
- workflows: the table's activated classic workflows (processes) with a trigger the
  action fires;
- auditing: the table's IsAuditEnabled setting (organization auditing is left alone).
"""

from __future__ import annotations

import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal
from xml.sax.saxutils import escape

from pydantic import BaseModel

from d365tool.asyncutil import finish
from d365tool.client import DataverseClient, DataverseError
from d365tool.oscompat import pid_alive
from d365tool.store import Store

Kind = Literal["plugin_step", "workflow", "auditing"]
KIND_LABELS = {"plugin_step": "plug-in step", "workflow": "workflow", "auditing": "auditing"}
ACTION_MESSAGES: dict[str, list[str]] = {
    "create": ["Create", "CreateMultiple"],
    "update": ["Update", "UpdateMultiple"],
    "upsert": ["Create", "CreateMultiple", "Update", "UpdateMultiple", "Upsert", "UpsertMultiple"],
    "delete": ["Delete", "DeleteMultiple"],
    "merge": ["Merge", "Update"],
    "assign": ["Assign", "Update"],
    "setstate": ["SetState", "SetStateDynamicEntity", "Update"],
}
_CREATE = "triggeroncreate eq true"
_UPDATE = "triggeronupdateattributelist ne null"
_DELETE = "triggerondelete eq true"
WORKFLOW_TRIGGERS: dict[str, str] = {
    "create": _CREATE,
    "update": _UPDATE,
    "upsert": f"({_CREATE} or {_UPDATE})",
    "delete": _DELETE,
}
ANY_TRIGGER = f"({_CREATE} or {_UPDATE} or {_DELETE})"
# The plug-in type of the steps that run real-time workflows.
SYNC_WORKFLOW_PLUGIN = "Microsoft.Crm.ObjectModel.SyncWorkflowExecutionPlugin"
GONE_NOTE = "no longer exists in the environment; nothing to switch back on"
_HOST = socket.gethostname()
# (store path, toggle id) of items switched off by a load running in this process.
_HELD: set[tuple[str, int]] = set()


class LogicSwitchError(Exception):
    """Something couldn't be switched off; the load must not run."""


class Toggle(BaseModel):
    kind: Kind
    entity: str
    object_id: str
    name: str

    @property
    def label(self) -> str:
        if self.kind == "auditing":
            return f"auditing on {self.entity}"
        return f"{KIND_LABELS[self.kind]} '{self.name}'"


def describe(toggles: list[Toggle]) -> str:
    """'2 plug-in steps (A, B), auditing on account'."""
    parts = []
    for kind in ("plugin_step", "workflow"):
        names = [t.name for t in toggles if t.kind == kind]
        if names:
            what = KIND_LABELS[kind] + ("s" if len(names) > 1 else "")
            shown = ", ".join(names[:5]) + (", ..." if len(names) > 5 else "")
            parts.append(f"{len(names)} {what} ({shown})")
    parts += [t.label for t in toggles if t.kind == "auditing"]
    return ", ".join(parts) or "nothing"


def _lit(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


async def find_toggles(
    client: DataverseClient,
    entity: str,
    action: str,
    *,
    plugins: bool = False,
    workflows: bool = False,
    auditing: bool = False,
) -> tuple[list[Toggle], list[str]]:
    """What a load would switch off (read-only), and warnings."""
    out: list[Toggle] = []
    warnings: list[str] = []
    if plugins:
        f = [
            "statecode eq 0",
            "customizationlevel eq 1",
            # pre-validation, pre-operation, post-operation: the main operation (30) is the
            # platform's own and can't be switched off
            "(stage eq 10 or stage eq 20 or stage eq 40)",
            f"sdkmessagefilterid/primaryobjecttypecode eq {_lit(entity)}",
        ]
        msgs = ACTION_MESSAGES.get(action)
        if msgs:
            f.append("(" + " or ".join(f"sdkmessageid/name eq {_lit(m)}" for m in msgs) + ")")
        params = {
            "$select": "sdkmessageprocessingstepid,name,_plugintypeid_value",
            "$filter": " and ".join(f),
            "$expand": "plugintypeid($select=typename)",
        }
        async for r in client.iter_records("sdkmessageprocessingsteps", params):
            if (r.get("plugintypeid") or {}).get("typename") == SYNC_WORKFLOW_PLUGIN:
                continue
            out.append(
                Toggle(
                    kind="plugin_step",
                    entity=entity,
                    object_id=str(r["sdkmessageprocessingstepid"]),
                    name=str(r.get("name") or r["sdkmessageprocessingstepid"]),
                )
            )
    if workflows:
        f = [
            f"primaryentity eq {_lit(entity)}",
            "category eq 0",
            "type eq 1",
            "statecode eq 1",
            WORKFLOW_TRIGGERS.get(action, ANY_TRIGGER),
        ]
        params = {"$select": "workflowid,name", "$filter": " and ".join(f)}
        async for r in client.iter_records("workflows", params):
            out.append(
                Toggle(
                    kind="workflow",
                    entity=entity,
                    object_id=str(r["workflowid"]),
                    name=str(r.get("name") or r["workflowid"]),
                )
            )
    if auditing:
        data = await client.get(
            f"EntityDefinitions(LogicalName={_lit(entity)})",
            {"$select": "MetadataId,IsAuditEnabled"},
        )
        audit = data.get("IsAuditEnabled") or {}
        if audit.get("Value"):
            if audit.get("CanBeChanged") is False:
                warnings.append(f"auditing on {entity} can't be changed here; it stays on")
            else:
                out.append(
                    Toggle(
                        kind="auditing",
                        entity=entity,
                        object_id=str(data["MetadataId"]),
                        name=entity,
                    )
                )
    return out, warnings


def _without_annotations(v: Any) -> Any:
    if isinstance(v, dict):
        return {
            k: _without_annotations(x) for k, x in v.items() if "@" not in k or k == "@odata.type"
        }
    if isinstance(v, list):
        return [_without_annotations(x) for x in v]
    return v


# A PATCH of a record that doesn't exist would create it; with this it is a 404 instead.
_EXISTING = {"If-Match": "*"}


async def switch(client: DataverseClient, t: Toggle, on: bool) -> None:
    if t.kind == "plugin_step":
        await client.request(
            "PATCH",
            f"sdkmessageprocessingsteps({t.object_id})",
            json={"statecode": 0 if on else 1, "statuscode": 1 if on else 2},
            headers=_EXISTING,
        )
    elif t.kind == "workflow":
        await client.request(
            "PATCH",
            f"workflows({t.object_id})",
            json={"statecode": 1 if on else 0, "statuscode": 2 if on else 1},
            headers=_EXISTING,
        )
    else:
        # Entity metadata is updated with a PUT of the whole definition, then published.
        path = f"EntityDefinitions({t.object_id})"
        body = _without_annotations(await client.get(path))
        body["IsAuditEnabled"] = {**(body.get("IsAuditEnabled") or {}), "Value": on}
        await client.request("PUT", path, json=body, headers={"MSCRM.MergeLabels": "true"})
        xml = (
            "<importexportxml><entities><entity>"
            f"{escape(t.entity)}</entity></entities></importexportxml>"
        )
        await client.request("POST", "PublishXml", json={"ParameterXml": xml})


def _reason(e: Exception) -> str:
    return e.message if isinstance(e, DataverseError) else str(e) or type(e).__name__


@dataclass
class Switched:
    """What a load switched off, and what couldn't be switched back on."""

    off: list[Toggle] = field(default_factory=list)
    restore_failed: list[str] = field(default_factory=list)
    # Switched off, then gone from the environment by the time it was to go back on.
    gone: list[str] = field(default_factory=list)
    _ids: list[tuple[int, Toggle]] = field(default_factory=list)


@asynccontextmanager
async def switched_off(
    client: DataverseClient,
    store: Store,
    toggles: list[Toggle],
    *,
    owner: str,
    run_id: int | None = None,
) -> AsyncIterator[Switched]:
    """Switch `toggles` off for the body of the block and back on when it exits, however
    it exits. Raises LogicSwitchError (after switching back on what was already off) when
    one can't be switched off. Items that can't be switched back on stay recorded in the
    store (`Switched.restore_failed` says which)."""
    sw = Switched()
    try:
        for t in toggles:
            tid = store.add_logic_toggle(
                owner=owner,
                run_id=run_id,
                kind=t.kind,
                entity=t.entity,
                object_id=t.object_id,
                name=t.name,
                host=_HOST,
                pid=os.getpid(),
            )
            _HELD.add((store.path, tid))
            # Listed before the request: a timeout or a cancellation leaves it unknown
            # whether it went off, so it is switched back on to be sure.
            sw._ids.append((tid, t))
            try:
                await switch(client, t, on=False)
            except DataverseError as e:
                if e.status:
                    # Refused: nothing changed.
                    sw._ids.pop()
                    _HELD.discard((store.path, tid))
                    store.finish_logic_toggle(tid)
                raise LogicSwitchError(f"could not switch off {t.label}: {e.message}") from None
            sw.off.append(t)
        yield sw
    finally:
        # Finished even when the run is cancelled (again) meanwhile: a second Ctrl+C must
        # not leave plug-ins off. What a killed process leaves off stays recorded in the
        # store for the next run (`restore_open`).
        await finish(_restore(client, store, sw))


async def _restore(client: DataverseClient, store: Store, sw: Switched) -> None:
    for tid, t in reversed(sw._ids):
        try:
            await switch(client, t, on=True)
        except Exception as e:  # noqa: BLE001 - every item gets its attempt
            if isinstance(e, DataverseError) and e.status == 404:
                store.finish_logic_toggle(tid, note=GONE_NOTE)
                sw.gone.append(t.label)
            else:
                store.finish_logic_toggle(tid, error=_reason(e))
                sw.restore_failed.append(f"{t.label}: {_reason(e)}")
        else:
            store.finish_logic_toggle(tid)
        finally:
            _HELD.discard((store.path, tid))


def _maybe_live(store: Store, row: dict[str, Any]) -> bool:
    """Whether the load that switched this off may still be running."""
    if (store.path, int(row["id"])) in _HELD:
        return True
    if row["host"] != _HOST:
        return True
    return row["pid"] != os.getpid() and pid_alive(row["pid"])


@dataclass
class Restored:
    restored: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    # Left alone: their load may still be running (another process or machine).
    held: list[str] = field(default_factory=list)


async def restore_open(
    client: DataverseClient | None,
    store: Store,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> Restored:
    """Switch back on what earlier loads left switched off (a crash, a failed restore).
    Items whose load may still be running are left alone unless `force`."""
    out = Restored()
    for row in store.open_logic_toggles():
        t = Toggle(
            kind=row["kind"], entity=row["entity"], object_id=row["object_id"], name=row["name"]
        )
        live = (store.path, int(row["id"])) in _HELD or (not force and _maybe_live(store, row))
        if live:
            out.held.append(t.label)
            continue
        if dry_run or client is None:
            out.restored.append(t.label)
            continue
        try:
            await switch(client, t, on=True)
        except Exception as e:  # noqa: BLE001 - every item gets its attempt
            if isinstance(e, DataverseError) and e.status == 404:
                store.finish_logic_toggle(int(row["id"]), note=GONE_NOTE)
                out.restored.append(f"{t.label} ({GONE_NOTE})")
            else:
                store.finish_logic_toggle(int(row["id"]), error=_reason(e))
                out.failed.append(f"{t.label}: {_reason(e)}")
        else:
            store.finish_logic_toggle(int(row["id"]))
            out.restored.append(t.label)
    return out
