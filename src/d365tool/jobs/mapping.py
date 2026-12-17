"""Turn a job's Dataverse destination into a write-engine spec.

Plain column mappings pass straight through. Constants, SQL expressions and source
columns used by more than one attribute become synthetic input columns (`@<attribute>`),
so the write engine sees one input column per attribute. Text lookups, option-set
policies, per-row lookup targets and file content become `WriteSpec.fields` settings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from d365tool.jobs.models import ColumnMap, DataverseDestination
from d365tool.write.prepare import referenced_columns
from d365tool.write.spec import Bypass, WriteSpec

SYNTHETIC = "@"


class MappingError(ValueError):
    """The destination can't be turned into a write (unknown column, unsupported mapping)."""


@dataclass
class WriteMapping:
    spec: WriteSpec
    # Synthetic column -> constant value / SQL expression over the `from` table.
    constants: dict[str, Any] = field(default_factory=dict)
    expressions: dict[str, str] = field(default_factory=dict)
    # Synthetic column -> source column it copies.
    copies: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    # For upserts matched on the primary key: the write-row column holding the key.
    key_column: str | None = None

    @property
    def synthetic(self) -> list[str]:
        return [*self.constants, *self.expressions, *self.copies]


def option_warnings(d: DataverseDestination) -> tuple[list[Bypass], list[str]]:
    """Bypass flags to send, and warnings about options with side effects."""
    o = d.options
    warnings: list[str] = []
    disabled = [
        n
        for n, on in (
            ("plug-in steps", o.disable_plugins),
            ("workflows", o.disable_workflows),
            ("auditing", o.disable_auditing),
        )
        if on
    ]
    if disabled:
        warnings.append(
            f"turns {d.entity} {', '.join(disabled)} off while it writes, for every user of "
            "the environment; they are turned back on afterwards"
        )
    return list(o.bypass), warnings


def build_write_mapping(
    d: DataverseDestination,
    input_columns: list[str],
    *,
    job: str | None = None,
    max_records: int | None = None,
) -> WriteMapping:
    by_lower = {c.lower(): c for c in input_columns}
    used: set[str] = set()
    columns: dict[str, str] = {}
    constants: dict[str, Any] = {}
    expressions: dict[str, str] = {}
    copies: dict[str, str] = {}
    attr_source: dict[str, str] = {}

    def source(attr: str, col: str) -> str:
        actual = by_lower.get(col.lower())
        if actual is None:
            raise MappingError(f"{attr}: column '{col}' is not in '{d.from_}'")
        if actual.lower() in used:
            syn = SYNTHETIC + attr
            copies[syn] = actual
            return syn
        used.add(actual.lower())
        return actual

    fields: dict[str, dict[str, Any]] = {}

    def actual(attr: str, col: str) -> str:
        a = by_lower.get(col.lower())
        if a is None:
            raise MappingError(f"{attr}: column '{col}' is not in '{d.from_}'")
        return a

    for attr, m in d.columns.items():
        target = ""
        settings: dict[str, Any] = {}
        col: str | None
        if isinstance(m, str):
            col = source(attr, m)
        else:
            cm: ColumnMap = m
            if cm.lookup is not None:
                lk = cm.lookup
                by = [lk.by] if isinstance(lk.by, str) else list(lk.by)
                vals = [lk.value] if isinstance(lk.value, str) else list(lk.value)
                settings["lookup"] = {
                    "entity": lk.entity,
                    "by": by,
                    "columns": [actual(attr, v) for v in vals],
                    "case_sensitive": lk.case_sensitive,
                    "ignore_diacritics": lk.ignore_diacritics,
                    "on_missing": cm.on_missing or lk.on_missing or "error",
                    "on_multiple": lk.on_multiple,
                }
                col = None
            elif cm.optionset is not None:
                col = source(attr, cm.optionset.from_label)
                if cm.optionset.on_unknown != "error":
                    settings["on_unknown"] = cm.optionset.on_unknown
                if cm.optionset.allow_global:
                    settings["allow_global"] = True
            elif cm.column is not None:
                col = source(attr, cm.column)
            elif cm.expression is not None:
                col = SYNTHETIC + attr
                expressions[col] = cm.expression
            else:
                col = SYNTHETIC + attr
                constants[col] = cm.value
            if cm.target:
                target = ":" + cm.target.lower()
            if cm.target_from:
                settings["target_from"] = actual(attr, cm.target_from)
            if cm.content:
                settings["content"] = cm.content
            if cm.file_name_from:
                settings["file_name_from"] = actual(attr, cm.file_name_from)
            if cm.party_mode != "replace":
                settings["party_mode"] = cm.party_mode
            if cm.changed_from:
                settings["changed_from"] = actual(attr, cm.changed_from)
        if col is not None and col.lower() in {c.lower() for c in columns}:
            raise MappingError(f"{attr}: column '{col}' is mapped twice")
        if settings:
            if col is not None:
                settings["column"] = col
                if target:
                    settings["target"] = target[1:]
            fields[attr.lower()] = settings
        elif col is not None:
            columns[col] = attr.lower() + target
        if col is not None:
            attr_source[attr.lower()] = col

    match: dict[str, Any] = {}
    key_column = None
    if d.match.primary_key:
        match["primary_key"] = d.match.primary_key
        key_column = attr_source.get(d.match.primary_key.lower())
    elif d.match.alternate_key:
        ak = d.match.alternate_key
        match["alternate_key"] = [ak] if isinstance(ak, str) else ak
    elif d.match.fields:
        f = d.match.fields
        match["fields"] = [f] if isinstance(f, str) else f
    elif d.match.duplicate_rule:
        match["duplicate_rule"] = d.match.duplicate_rule
    if d.match.on_multiple:
        match["on_multiple"] = d.match.on_multiple
    if d.match.on_none:
        match["on_none"] = d.match.on_none
    match["on_duplicate_input"] = d.match.on_duplicate_input
    bypass, warnings = option_warnings(d)
    o = d.options
    cap = o.max_records
    if max_records is not None:
        cap = max_records if cap is None else min(cap, max_records)
    # Batch size and concurrency the job leaves unset come from the connection's pacing
    # (write.engine.plan_write), so only explicit ones are passed on.
    pace = {k: getattr(o, k) for k in ("batch_size", "concurrency") if k in o.model_fields_set}
    try:
        spec = WriteSpec.model_validate(
            {
                "entity": d.entity,
                "action": d.action,
                "match": match,
                "columns": columns,
                "options": {
                    **pace,
                    "bypass": bypass,
                    "max_records": cap,
                    "empty_as_null": o.empty_as_null,
                    "ignore_unchanged": o.ignore_unchanged,
                    "ignore_nulls": o.ignore_nulls,
                    "duplicate_detection": o.duplicate_detection,
                    "impersonate": o.impersonate,
                    "input_time_zone": o.input_time_zone,
                    "strip_invalid_chars": o.strip_invalid_chars,
                    "truncate_text": o.truncate_text,
                },
                "fields": fields,
                "params": d.params.model_dump(exclude_defaults=True),
                "errors": {"mode": d.errors.mode, "max_errors": d.errors.max_errors},
                "job": job or d.name,
                "map_by_name": not d.columns,
            }
        )
    except ValueError as e:
        raise MappingError(str(e)) from None
    missing = [c for c in referenced_columns(spec) if c.lower() not in by_lower]
    if missing:
        raise MappingError(f"column(s) not in '{d.from_}': {', '.join(dict.fromkeys(missing))}")
    return WriteMapping(
        spec=spec,
        constants=constants,
        expressions=expressions,
        copies=copies,
        warnings=warnings,
        key_column=key_column if d.action == "upsert" else None,
    )
