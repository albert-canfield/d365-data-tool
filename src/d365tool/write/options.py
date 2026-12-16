"""Add choice options that the input uses but the option set lacks (on_unknown: create)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from d365tool.client import DataverseClient
from d365tool.metadata.models import EntityMeta, OptionMeta
from d365tool.store import Store
from d365tool.write.payloads import Record
from d365tool.write.prepare import NEW_OPTION, NewOption


def _kv_key(plan_id: str) -> str:
    return f"write_plan:{plan_id}:new_options"


async def insert_new_options(
    client: DataverseClient,
    store: Store,
    plan_id: str,
    entity: str,
    new: list[NewOption],
    language_code: int,
    log: Callable[[str], None] = lambda m: None,
) -> dict[int, int]:
    """InsertOptionValue for each new option; returns token index -> option value.

    Values already added for this plan (a resumed run) are reused, so options are never
    added twice. The entity (and any global option set) is published afterwards so the new
    labels show in apps; the cached metadata learns the new options too.
    """
    raw = store.kv_get(_kv_key(plan_id))
    done: dict[int, int] = {int(k): v for k, v in json.loads(raw).items()} if raw else {}
    global_sets: set[str] = set()
    for i, n in enumerate(new):
        if i in done:
            continue
        label = {
            "@odata.type": "Microsoft.Dynamics.CRM.Label",
            "LocalizedLabels": [
                {
                    "@odata.type": "Microsoft.Dynamics.CRM.LocalizedLabel",
                    "Label": n.label,
                    "LanguageCode": language_code,
                }
            ],
        }
        body: dict[str, Any] = {"Label": label}
        if n.option_set:
            body["OptionSetName"] = n.option_set
            global_sets.add(n.option_set)
        else:
            body["EntityLogicalName"] = entity
            body["AttributeLogicalName"] = n.attribute
        res = await client.invoke_action("InsertOptionValue", body)
        done[i] = int(res["NewOptionValue"])
        store.kv_set(_kv_key(plan_id), json.dumps(done))
        log(f"added option {n.attribute}='{n.label}' = {done[i]}")
        _remember(store, entity, n, done[i])
    if new:
        parts = f"<entities><entity>{entity}</entity></entities>"
        if global_sets:
            parts += (
                "<optionsets>"
                + "".join(f"<optionset>{s}</optionset>" for s in sorted(global_sets))
                + "</optionsets>"
            )
        try:
            await client.invoke_action(
                "PublishXml", {"ParameterXml": f"<importexportxml>{parts}</importexportxml>"}
            )
        except Exception as e:  # publishing is cosmetic; the values already work for data
            log(f"publishing the new options failed: {e}")
    return done


def _remember(store: Store, entity: str, n: NewOption, value: int) -> None:
    raw = store.get_meta_json(entity, None)
    if raw is None:
        return
    meta = EntityMeta.model_validate_json(raw)
    a = meta.attribute(n.attribute)
    if a is None or any(o.value == value for o in a.options):
        return
    a.options.append(OptionMeta(value=value, label=n.label))
    store.put_meta_json(entity, meta.entity_set_name, meta.model_dump_json())


def apply_new_options(records: list[Record], values: dict[int, int]) -> None:
    """Swap option tokens in record bodies for the added option values."""

    def sub(v: Any) -> Any:
        if not isinstance(v, str) or "new:" not in v:
            return v
        whole = NEW_OPTION.fullmatch(v)
        if whole and not whole.group(1):
            return values[int(whole.group(2))]
        return NEW_OPTION.sub(lambda m: str(values[int(m.group(2))]), v)

    for r in records:
        r.body = {k: sub(v) for k, v in r.body.items()}
