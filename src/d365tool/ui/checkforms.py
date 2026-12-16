"""Designer editor for `checks:` (data-quality checks) on sources, steps and the job
(and switched-on optional sections such as a Dataverse destination's `verify:`).

One row per check, posted as `ck.<field>` lists (one value per row). The type decides what
the shared inputs mean: `Columns` is `columns` for not_null / unique and `column` for
accepted_values / references / freshness; `Rule` is `values` (comma-separated),
`to` (table.column), `expression`, `sql` or `max_age`. A hidden `ck.present` marks a form
that carries the editor, so other forms never drop a node's checks.
"""

from __future__ import annotations

from typing import Any, get_args

import yaml
from pydantic import BaseModel, ValidationError

from d365tool.jobs.models import Check
from d365tool.ui.forms import FormErrors

TYPES: list[str] = list(get_args(Check.model_fields["type"].annotation))
SEVERITIES = ["error", "warn"]
MULTI_COLUMN = frozenset({"not_null", "unique"})
ONE_COLUMN = frozenset({"accepted_values", "references", "freshness"})
RULE = {
    "accepted_values": "values",
    "references": "to",
    "expression": "expression",
    "sql": "sql",
    "freshness": "max_age",
}
RULE_HELP = {
    "row_count": "Min and / or max rows.",
    "not_null": "Columns that must have a value (empty text counts as null).",
    "unique": "Columns whose values together must be unique.",
    "accepted_values": "Column, and the allowed values in Rule (comma-separated).",
    "references": "Column, and in Rule the table.column that must hold each value.",
    "expression": "Rule: an expression that must be true on every row, e.g. amount >= 0.",
    "sql": "Rule: a query that must return no rows.",
    "freshness": "Date column, and in Rule the maximum age: 30m, 12h, 2d or 1w.",
}
FIELDS = ("type", "name", "severity", "table", "columns", "min", "max", "rule", "sample")


def has_checks(model: type[BaseModel]) -> bool:
    return "checks" in model.model_fields


def hook(model: type[BaseModel], skip: set[str]) -> set[str]:
    """`skip` for the model-driven form: the editor below it handles `checks`."""
    return set(skip) | {"checks"} if has_checks(model) else set(skip)


def view(checks: Any) -> list[dict[str, Any]]:
    """Rows for the editor (at least one, blank, so a check can be added)."""
    rows = []
    for c in checks if isinstance(checks, list) else []:
        if not isinstance(c, dict):
            continue
        typ = str(c.get("type") or "")
        if typ in MULTI_COLUMN:
            cols = ", ".join(str(x) for x in c.get("columns") or [])
        else:
            cols = str(c.get("column") or "")
        key = RULE.get(typ)
        rule = c.get(key) if key else None
        if key == "values":
            rule = ", ".join(str(x) for x in rule or [])
        rows.append(
            {
                "type": typ,
                "name": str(c.get("name") or ""),
                "severity": str(c.get("severity") or "error"),
                "table": str(c.get("table") or ""),
                "columns": cols,
                "min": "" if c.get("min") is None else str(c["min"]),
                "max": "" if c.get("max") is None else str(c["max"]),
                "rule": "" if rule is None else str(rule),
                "sample": "" if not c.get("sample") else str(c["sample"]),
                "description": str(c.get("description") or ""),
            }
        )
    return rows or [blank()]


def blank() -> dict[str, Any]:
    return {k: "" for k in FIELDS} | {"severity": "error", "description": ""}


def _list(form: Any, name: str) -> list[str]:
    if hasattr(form, "getlist"):
        return [str(x).replace("\r\n", "\n") for x in form.getlist(name)]
    v = form.get(name)
    return [] if v is None else [str(x) for x in v] if isinstance(v, list) else [str(v)]


def _split(text: str) -> list[str]:
    return [p.strip() for p in text.replace("\n", ",").split(",") if p.strip()]


def _scalar(text: str) -> Any:
    try:
        v = yaml.safe_load(text)
    except yaml.YAMLError:
        return text
    return v if isinstance(v, str | int | float | bool) else text


def _int(text: str, what: str, errors: list[str]) -> int | None:
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        errors.append(f"{what}: '{text}' is not a whole number")
        return None


def parse(form: Any) -> list[dict[str, Any]] | None:
    """The checks posted by the editor (None when the form has no editor)."""
    if not _list(form, "ck.present"):
        return None
    cols = {f: _list(form, f"ck.{f}") for f in (*FIELDS, "description")}
    width = len(cols["type"])
    out: list[dict[str, Any]] = []
    errors: list[str] = []
    for i in range(width):
        row = {f: (v[i].strip() if i < len(v) else "") for f, v in cols.items()}
        if not row["type"]:
            if any(row[f] for f in ("name", "table", "columns", "min", "max", "rule")):
                errors.append(f"Check {i + 1}: choose a type")
            continue
        n = len(out) + 1
        typ = row["type"]
        c: dict[str, Any] = {"type": typ}
        if row["name"]:
            c["name"] = row["name"]
        if row["severity"] and row["severity"] != "error":
            c["severity"] = row["severity"]
        if row["table"]:
            c["table"] = row["table"]
        names = _split(row["columns"])
        if typ in MULTI_COLUMN:
            if names:
                c["columns"] = names
        elif typ in ONE_COLUMN:
            if len(names) > 1:
                errors.append(f"Check {n} ({typ}): one column, got {', '.join(names)}")
            elif names:
                c["column"] = names[0]
        elif names:
            errors.append(f"Check {n} ({typ}): takes no columns")
        for k in ("min", "max"):
            v = _int(row[k], f"Check {n} {k}", errors)
            if v is not None:
                c[k] = v
        key = RULE.get(typ)
        if key == "values":
            if row["rule"]:
                c["values"] = [_scalar(x) for x in _split(row["rule"])]
        elif key and row["rule"]:
            c[key] = row["rule"]
        elif row["rule"]:
            errors.append(f"Check {n} ({typ}): takes no rule")
        sample = _int(row["sample"], f"Check {n} sample", errors)
        if sample:
            c["sample"] = sample
        if row["description"]:
            c["description"] = row["description"]
        try:
            Check.model_validate(c)
        except ValidationError as e:
            for err in e.errors():
                where = ".".join(str(x) for x in err["loc"])
                errors.append(f"Check {n} ({typ}){' ' + where if where else ''}: {err['msg']}")
        out.append(c)
    if errors:
        raise FormErrors(errors)
    return out


def apply(form: Any, vals: dict[str, Any], managed: set[str]) -> None:
    """Put the posted checks into `vals` (and mark `checks` managed, so none removes it).

    Also keeps an optional section that was switched on with all its defaults (e.g. a
    Dataverse destination's `verify`), which the generic form leaves out as empty."""
    for name in form.keys() if hasattr(form, "keys") else ():
        parts = str(name).split(".")
        if len(parts) == 3 and parts[0] == "f" and parts[2] == "__use":
            used = _list(form, name)
            if used and used[-1] == "1" and parts[1] not in vals:
                vals[parts[1]] = {}
    checks = parse(form)
    if checks is None:
        return
    managed.add("checks")
    if checks:
        vals["checks"] = checks
