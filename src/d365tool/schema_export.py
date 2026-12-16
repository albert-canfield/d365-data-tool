"""JSON Schemas of the job, flow, checks and connections files.

Generated from the pydantic models (`model_json_schema`) and enriched with the one-line
descriptions, formats and examples of `ui/help/fields.yaml` where a field has an entry.
The text is stable (sorted keys), so it can be committed or pointed at from an editor
(`# yaml-language-server: $schema=...`) and through MCP (`d365://schema/<kind>`).
"""

from __future__ import annotations

import json
import typing
from typing import Any

from pydantic import BaseModel, TypeAdapter

KINDS = ("job", "flow", "checks", "connections")
DRAFT = "https://json-schema.org/draft/2020-12/schema"
TITLES = {
    "job": "D365 Data Tools job",
    "flow": "D365 Data Tools flow",
    "checks": "D365 Data Tools checks",
    "connections": "D365 Data Tools connections",
}
DESCRIPTIONS = {
    "job": "A YAML job: named sources, SQL steps and destinations.",
    "flow": "A YAML control flow: tasks, loops and branches that run jobs and other work.",
    "checks": "A list of data-quality checks, as written under `checks:` in a job.",
    "connections": "The connections.yaml file: named data connections that jobs refer to.",
}


class UnknownSchema(ValueError):
    pass


def _models_in(annotation: Any, seen: dict[str, type[BaseModel]]) -> None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation.__name__ in seen:
            return
        seen[annotation.__name__] = annotation
        for f in annotation.model_fields.values():
            _models_in(f.annotation, seen)
        return
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        _models_in(typing.get_args(annotation)[0], seen)
        return
    if origin is not None:
        for a in typing.get_args(annotation):
            _models_in(a, seen)


def _json_safe(value: Any) -> bool:
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return False
    return True


def _enrich_property(prop: dict[str, Any], entry: Any, text: str) -> None:
    desc = (prop.get("description") or "").strip()
    if not desc and text:
        desc = text
    if desc:
        prop["description"] = desc
    if entry is not None and entry.examples:
        values = [e.value for e in entry.examples if _json_safe(e.value)]
        if values:
            prop["examples"] = values


def _enrich(
    node: dict[str, Any], model: type[BaseModel], prefix: str | None, fieldhelp: Any
) -> None:
    props = node.get("properties") or {}
    by_alias = {(f.alias or n): f for n, f in model.model_fields.items()}
    for key, prop in props.items():
        if not isinstance(prop, dict):
            continue
        field = by_alias.get(key)
        name = next((n for n, f in model.model_fields.items() if f is field), key)
        entry, text = None, ""
        if prefix:
            for candidate in dict.fromkeys((key, name)):
                entry, text = fieldhelp.resolve(
                    f"{prefix}.{candidate}", prefix, prop.get("description")
                )
                if entry is not None or text:
                    break
        _enrich_property(prop, entry, text)


def build_schema(kind: str) -> dict[str, Any]:
    """The JSON Schema (draft 2020-12) for `kind`: job, flow, checks or connections."""
    from d365tool.config import DataConnectionsFile
    from d365tool.jobs.flow_models import Flow
    from d365tool.jobs.models import Check, Job
    from d365tool.ui import fieldhelp

    if kind == "job":
        root: Any = Job
    elif kind == "flow":
        root = Flow
    elif kind == "connections":
        root = DataConnectionsFile
    elif kind == "checks":
        root = list[Check]
    else:
        raise UnknownSchema(f"Unknown schema '{kind}'. Choose one of: {', '.join(KINDS)}.")

    if isinstance(root, type) and issubclass(root, BaseModel):
        schema = root.model_json_schema()
        top: type[BaseModel] | None = root
    else:
        schema = TypeAdapter(root).json_schema()
        top = None

    models: dict[str, type[BaseModel]] = {}
    _models_in(root if top else Check, models)
    if top is not None:
        _enrich(schema, top, fieldhelp.model_prefix(top), fieldhelp)
    for name, node in (schema.get("$defs") or {}).items():
        model = models.get(name)
        if model is not None and isinstance(node, dict):
            _enrich(node, model, fieldhelp.model_prefix(model), fieldhelp)

    schema["$schema"] = DRAFT
    schema["title"] = TITLES[kind]
    schema.setdefault("description", DESCRIPTIONS[kind])
    return schema


def schema_text(kind: str, *, compact: bool = False) -> str:
    """`build_schema(kind)` as stable JSON (sorted keys) ending in a newline; `compact`
    drops the indentation."""
    return (
        json.dumps(
            build_schema(kind),
            indent=None if compact else 2,
            separators=(",", ":") if compact else None,
            sort_keys=True,
            ensure_ascii=False,
        )
        + "\n"
    )
