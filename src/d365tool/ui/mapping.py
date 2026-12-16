"""Mapping editor: input columns <-> Dataverse attributes for one destination.

Rows are attributes. Each row has a mode (a source column, a fixed value, a SQL
expression, a lookup or an option-set label column) and is checked against the
attribute metadata and the sample rows of the destination's input.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from d365tool.metadata.models import AttributeMeta, EntityMeta
from d365tool.write.coerce import (
    LOOKUP_TYPES,
    OPTION_TYPES,
    CoercionError,
    coerce,
    flag_value,
    is_empty,
    option_value,
)

MODES = ("none", "column", "value", "expression", "lookup", "optionset")
MODE_LABELS = {
    "none": "(not mapped)",
    "column": "Column",
    "value": "Fixed value",
    "expression": "Expression",
    "lookup": "Lookup by field",
    "optionset": "Option label",
}
ON_UNKNOWN = ("error", "null", "skip_row", "create")
ON_MISSING = ("", "error", "null", "skip_row")
NUMERIC_TYPES = {"Integer", "BigInt", "Decimal", "Double", "Money", "Boolean", *OPTION_TYPES}
REQUIRED_LEVELS = {"systemrequired", "applicationrequired"}
SKIP_TYPES = {"Virtual", "EntityName", "CalendarRules", "ManagedProperty", "PartyList"}
GUID_RE = re.compile(r"^\{?[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\}?$")


@dataclass
class MapRow:
    attr: str
    display: str = ""
    type: str = "?"
    required: bool = False
    create: bool = True
    update: bool = True
    primary_id: bool = False
    targets: list[str] = field(default_factory=list)
    options: list[tuple[int, str]] = field(default_factory=list)
    known: bool = True
    mode: str = "none"
    column: str = ""
    value: str = ""
    expression: str = ""
    lookup_entity: str = ""
    lookup_by: str = ""
    lookup_value: str = ""
    on_missing: str = ""
    label_column: str = ""
    on_unknown: str = "error"
    target: str = ""
    # Input column saying whether the value changed (false: leave it out of the write).
    changed_from: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    auto: bool = False
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unknown_labels: list[str] = field(default_factory=list)

    @property
    def mapped(self) -> bool:
        return self.mode != "none"

    @property
    def is_lookup(self) -> bool:
        return self.type in LOOKUP_TYPES

    @property
    def is_option(self) -> bool:
        return self.type in OPTION_TYPES or self.type == "MultiSelectPicklist"

    def source_columns(self) -> list[str]:
        flag = [self.changed_from] if self.changed_from and self.mapped else []
        if self.mode == "column":
            return [self.column, *flag]
        if self.mode == "optionset":
            return [self.label_column, *flag]
        if self.mode == "lookup":
            return [x.strip() for x in self.lookup_value.split(",") if x.strip()] + flag
        return flag


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def required(a: AttributeMeta) -> bool:
    level = getattr(a, "required_level", None)
    if isinstance(level, str) and level.replace(" ", "").lower() in REQUIRED_LEVELS:
        return True
    return bool(getattr(a, "is_required", False))


def writable(a: AttributeMeta) -> bool:
    return (a.is_valid_for_create or a.is_valid_for_update) and a.attribute_type not in SKIP_TYPES


def _row_for(a: AttributeMeta) -> MapRow:
    return MapRow(
        attr=a.logical_name,
        display=a.display_name or "",
        type=a.attribute_type,
        required=required(a) and a.is_valid_for_create,
        create=a.is_valid_for_create,
        update=a.is_valid_for_update,
        primary_id=a.is_primary_id,
        targets=list(a.targets),
        options=[(o.value, o.label) for o in a.options],
    )


def _fill(row: MapRow, m: Any) -> None:
    if isinstance(m, str):
        row.mode, row.column = "column", m
        return
    if not isinstance(m, dict):
        return
    row.target = str(m.get("target") or "")
    row.on_missing = str(m.get("on_missing") or "")
    row.changed_from = str(m.get("changed_from") or "")
    if m.get("lookup") is not None:
        lk = m["lookup"] or {}
        row.mode = "lookup"
        row.lookup_entity = str(lk.get("entity") or "")
        row.lookup_by = _csv(lk.get("by"))
        row.lookup_value = _csv(lk.get("value"))
    elif m.get("optionset") is not None:
        os_ = m["optionset"] or {}
        row.mode = "optionset"
        row.label_column = str(os_.get("from_label") or "")
        row.on_unknown = str(os_.get("on_unknown") or "error")
    elif m.get("expression") is not None:
        row.mode, row.expression = "expression", str(m["expression"])
    elif m.get("column") is not None:
        row.mode, row.column = "column", str(m["column"])
    elif "value" in m:
        row.mode = "value"
        v = m["value"]
        row.value = "" if v is None else str(v).lower() if isinstance(v, bool) else str(v)
    known = {
        "column",
        "value",
        "expression",
        "lookup",
        "optionset",
        "on_missing",
        "target",
        "changed_from",
    }
    row.extra = {k: v for k, v in m.items() if k not in known}


def _csv(v: Any) -> str:
    if isinstance(v, list):
        return ", ".join(map(str, v))
    return "" if v is None else str(v)


def build_rows(meta: EntityMeta | None, columns: dict[str, Any]) -> list[MapRow]:
    """Rows: mapped attributes in file order, then the rest of the writable attributes."""
    rows: dict[str, MapRow] = {}
    for attr, m in columns.items():
        a = meta.attribute(attr) if meta else None
        row = _row_for(a) if a else MapRow(attr=attr, known=meta is None)
        _fill(row, m)
        rows[attr.lower()] = row
    if meta is not None:
        rest = [
            a
            for a in meta.attributes.values()
            if a.logical_name.lower() not in rows and (writable(a) or a.is_primary_id)
        ]
        rest.sort(key=lambda a: (not required(a), (a.display_name or a.logical_name).lower()))
        for a in rest:
            rows[a.logical_name.lower()] = _row_for(a)
    return list(rows.values())


def _looks_numeric(values: list[Any]) -> bool:
    vals = [v for v in values if not is_empty(v)]
    return bool(vals) and all(
        isinstance(v, int | float) or re.fullmatch(r"-?\d+", str(v).strip()) for v in vals
    )


def _looks_guid(values: list[Any]) -> bool:
    vals = [v for v in values if not is_empty(v)]
    return bool(vals) and all(GUID_RE.match(str(v).strip()) for v in vals)


def auto_map(rows: list[MapRow], input_columns: list[str], samples: list[dict[str, Any]]) -> int:
    """Map unmapped input columns to attributes with the same name or display name."""
    used = {c.lower() for r in rows for c in r.source_columns()}
    by_key: dict[str, MapRow] = {}
    for r in rows:
        if r.mapped or not (r.create or r.update) or r.type in SKIP_TYPES:
            continue
        keys = [norm(r.attr), norm(r.display)]
        if "_" in r.attr:
            keys.append(norm(r.attr.split("_", 1)[1]))
        for k in keys:
            if k:
                by_key.setdefault(k, r)
    n = 0
    for col in input_columns:
        if col.lower() in used:
            continue
        r = by_key.get(norm(col))
        if r is None or r.mapped:
            continue
        values = [s.get(col) for s in samples]
        if r.is_option and not _looks_numeric(values) and r.type != "MultiSelectPicklist":
            r.mode, r.label_column = "optionset", col
        elif r.is_lookup and values and not _looks_guid(values):
            r.mode, r.lookup_value = "lookup", col
            r.lookup_entity = r.targets[0] if r.targets else ""
        else:
            r.mode, r.column = "column", col
        r.auto = True
        used.add(col.lower())
        n += 1
    return n


def check_rows(
    rows: list[MapRow],
    input_columns: list[str],
    samples: list[dict[str, Any]],
    action: str,
    meta: EntityMeta | None,
) -> None:
    """Fill each row's errors / warnings from the metadata and the sample rows."""
    have = {c.lower(): c for c in input_columns}
    for r in rows:
        r.errors, r.warnings, r.unknown_labels = [], [], []
        a = meta.attribute(r.attr) if meta else None
        if not r.mapped:
            if r.required and action in ("create", "upsert"):
                r.errors.append("required for create and not mapped")
            continue
        if meta is not None and a is None:
            r.errors.append(f"{meta.logical_name} has no attribute '{r.attr}'")
            continue
        if a is not None and not r.primary_id:
            if action == "create" and not a.is_valid_for_create:
                r.errors.append("can't be set on create")
            elif action == "update" and not a.is_valid_for_update:
                r.errors.append("can't be set on update")
            elif action == "upsert" and not (a.is_valid_for_create and a.is_valid_for_update):
                r.warnings.append(
                    "only valid for " + ("create" if a.is_valid_for_create else "update")
                )
        for c in r.source_columns():
            if c.lower() not in have:
                r.errors.append(f"column '{c}' is not in the input")
        if r.errors or a is None:
            continue
        if r.changed_from:
            bad = 0
            for s in samples:
                try:
                    flag_value(r.changed_from, s.get(have[r.changed_from.lower()]))
                except CoercionError:
                    bad += 1
            if bad:
                r.errors.append(
                    f"{bad} sample value(s) of change flag '{r.changed_from}' aren't true/false"
                )
        if r.mode == "column":
            _check_values(r, a, [s.get(have[r.column.lower()]) for s in samples])
            if r.is_lookup and len(r.targets) > 1 and not r.target:
                r.warnings.append(f"polymorphic lookup: pick the target ({', '.join(r.targets)})")
        elif r.mode == "value":
            _check_values(r, a, [parse_value(r.value, a.attribute_type)])
        elif r.mode == "optionset":
            labels = {str(lbl).lower() for _, lbl in r.options}
            vals = [s.get(have[r.label_column.lower()]) for s in samples]
            seen = []
            for v in vals:
                if is_empty(v):
                    continue
                s = str(v).strip()
                if s.lower() not in labels and s not in seen:
                    try:
                        option_value(a, s)
                    except CoercionError:
                        seen.append(s)
            r.unknown_labels = seen
            if seen:
                lvl = r.errors if r.on_unknown == "error" else r.warnings
                lvl.append(f"labels not in the option set: {', '.join(seen[:8])}")
        elif r.mode == "lookup":
            if not r.lookup_entity:
                r.errors.append("pick the lookup's target entity")
            if not r.lookup_by.strip():
                r.errors.append("pick the field to match the lookup by")
            if not r.lookup_value.strip():
                r.errors.append("pick the input column holding the value")
        elif r.mode == "expression" and not r.expression.strip():
            r.errors.append("enter a SQL expression")


def _check_values(r: MapRow, a: AttributeMeta, values: list[Any]) -> None:
    bad, first = 0, ""
    for v in values:
        if is_empty(v):
            continue
        try:
            coerce(a, v)
        except CoercionError as e:
            bad += 1
            first = first or e.message
    if bad:
        r.errors.append(
            f"{bad} of {len(values)} sample value(s) don't fit {a.attribute_type}: {first}"
        )


def parse_value(text: str, attr_type: str) -> Any:
    """A typed fixed value: numbers and booleans for numeric types, text otherwise."""
    if text == "":
        return None
    if attr_type in NUMERIC_TYPES:
        try:
            v = yaml.safe_load(text)
        except yaml.YAMLError:
            return text
        if isinstance(v, bool | int | float):
            return v
    return text


def rows_from_form(form: Any, rows: list[MapRow]) -> list[MapRow]:
    """Rows updated from the mapping editor's form fields (`m.<attr>.<part>`)."""
    by_attr = {r.attr.lower(): r for r in rows}
    attrs = [str(v) for v in form.getlist("attr")] if hasattr(form, "getlist") else []
    out = []
    for attr in attrs:
        r = by_attr.get(attr.lower()) or MapRow(attr=attr, known=False)

        def g(part: str, r: MapRow = r) -> str:
            return str(form.get(f"m.{r.attr}.{part}") or "").strip()

        mode = g("mode") or "none"
        r.mode = mode if mode in MODES else "none"
        r.column = g("column")
        r.value = str(form.get(f"m.{r.attr}.value") or "")
        r.expression = str(form.get(f"m.{r.attr}.expression") or "").strip()
        r.lookup_entity = g("lookup_entity")
        r.lookup_by = g("lookup_by")
        r.lookup_value = g("lookup_value")
        r.on_missing = g("on_missing")
        r.label_column = g("label_column")
        r.on_unknown = g("on_unknown") or "error"
        r.target = g("target")
        r.changed_from = g("changed_from")
        out.append(r)
    seen = {r.attr.lower() for r in out}
    out += [r for r in rows if r.attr.lower() not in seen]
    return out


def _one_or_list(text: str) -> str | list[str]:
    parts = [x.strip() for x in text.split(",") if x.strip()]
    return parts[0] if len(parts) == 1 else parts


def to_columns(rows: list[MapRow]) -> dict[str, Any]:
    """The destination's `columns:` mapping for the mapped rows."""
    out: dict[str, Any] = {}
    for r in rows:
        m: dict[str, Any]
        if r.mode == "column" and r.column:
            if not r.target and not r.extra and not r.changed_from:
                out[r.attr] = r.column
                continue
            m = {"column": r.column}
        elif r.mode == "value":
            m = {"value": parse_value(r.value, r.type)}
        elif r.mode == "expression" and r.expression:
            m = {"expression": r.expression}
        elif r.mode == "lookup":
            m = {
                "lookup": {
                    "entity": r.lookup_entity,
                    "by": _one_or_list(r.lookup_by),
                    "value": _one_or_list(r.lookup_value),
                }
            }
            if r.on_missing:
                m["on_missing"] = r.on_missing
        elif r.mode == "optionset" and r.label_column:
            m = {"optionset": {"from_label": r.label_column}}
            if r.on_unknown and r.on_unknown != "error":
                m["optionset"]["on_unknown"] = r.on_unknown
        else:
            continue
        if r.target and r.mode in ("column", "value", "expression"):
            m["target"] = r.target
        if r.changed_from:
            m["changed_from"] = r.changed_from
        m.update(r.extra)
        out[r.attr] = m
    return out
