"""Designer editor for a destination's `guards:` (numeric safety rules, `jobs.guards`).

One row per guard, posted as `gd.<field>` lists (one value per row). The kind decides what
a row means: a field guard's rules (min, max, the change caps, direction, decimals,
multiple_of), an expression guard's expression, or a total guard's checks as YAML
(`sum_change: {field: price, max: 5000}`). A hidden `gd.present` marks a form that carries
the editor, so other forms never drop a destination's guards.
"""

from __future__ import annotations

from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from d365tool.jobs.guards import FLAG_RULES, ON_FAIL, Guard
from d365tool.ui.forms import FormErrors

KINDS = ["field", "expression", "total"]
NUMBERS = (
    "min",
    "max",
    "max_change_pct",
    "min_change_pct",
    "max_change_abs",
    "min_change_abs",
    "multiple_of",
)
FIELDS = (
    "kind",
    "name",
    "field",
    "expression",
    *NUMBERS,
    "direction",
    "decimals",
    "when",
    "on_fail",
    "total",
    "description",
)
DIRECTIONS = ["", *FLAG_RULES]
ACTIONS = ["", *ON_FAIL]
ACTION_HELP = {
    "stop": "the run fails before writing anything (a dry run says a real run would stop)",
    "review": "the row is held back, not written, and listed in the review",
    "skip": "the row is held back silently (only counted)",
    "clamp": "the violated bound is written instead (field guards)",
    "warn": "the row is written and reported",
}
KIND_HELP = {
    "field": "Rules on one destination field: its new value (min, max, decimals, "
    "multiple_of) and its change from the current value (max / min change in % or "
    "amount, no decrease, no increase, unchanged).",
    "expression": "An expression that must be true on every row, over new_<field>, "
    "was_<field>, change_<field>, change_pct_<field> and the input columns, e.g. "
    "new_total <= new_subtotal.",
    "total": "Checks of all the planned rows together, as YAML: sum_change / avg_change / "
    "max_change {field, times, min, max}, changed_rows {min, max}, share_changed_pct "
    "{min, max}, outliers {field, change_vs_median}.",
}


def has_guards(model: type[BaseModel]) -> bool:
    return "guards" in model.model_fields


def hook(model: type[BaseModel], skip: set[str]) -> set[str]:
    """`skip` for the model-driven form: the editor below it handles `guards`."""
    return set(skip) | {"guards"} if has_guards(model) else set(skip)


def _text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def view(guards: Any) -> list[dict[str, Any]]:
    """Rows for the editor (at least one, blank, so a guard can be added)."""
    rows = []
    for g in guards if isinstance(guards, list) else []:
        if not isinstance(g, dict):
            continue
        kind = (
            "total"
            if g.get("total") is not None
            else "expression"
            if g.get("expression")
            else "field"
        )
        direction = next((f for f in FLAG_RULES if g.get(f)), "")
        total = ""
        if g.get("total") is not None:
            total = yaml.safe_dump(g["total"], default_flow_style=None, sort_keys=False).strip()
        rows.append(
            {
                "kind": kind,
                "name": _text(g.get("name")),
                "field": _text(g.get("field")),
                "expression": _text(g.get("expression")),
                **{k: _text(g.get(k)) for k in NUMBERS},
                "direction": direction,
                "decimals": _text(g.get("decimals")),
                "when": _text(g.get("when")),
                "on_fail": _text(g.get("on_fail")),
                "total": total,
                "description": _text(g.get("description")),
            }
        )
    return rows or [blank()]


def blank() -> dict[str, Any]:
    return {k: "" for k in FIELDS} | {"kind": "field"}


def summary(row: dict[str, Any]) -> str:
    """One line describing a guard row (the list above the form)."""
    if row["kind"] == "expression":
        what = row["expression"]
    elif row["kind"] == "total":
        what = "total: " + " ".join(row["total"].split())
    else:
        parts = [f"{k} {row[k]}" for k in (*NUMBERS, "decimals") if row.get(k)]
        if row.get("direction"):
            parts.append(row["direction"])
        what = f"{row['field'] or '?'}: " + (", ".join(parts) or "no rule")
    if row.get("when"):
        what += f" when {row['when']}"
    return f"{what} → {row.get('on_fail') or 'default'}"


def _list(form: Any, name: str) -> list[str]:
    if hasattr(form, "getlist"):
        return [str(x).replace("\r\n", "\n") for x in form.getlist(name)]
    v = form.get(name)
    return [] if v is None else [str(x) for x in v] if isinstance(v, list) else [str(v)]


def _number(text: str, what: str, errors: list[str], whole: bool = False) -> Any:
    if not text:
        return None
    try:
        v = float(text)
    except ValueError:
        errors.append(f"{what}: '{text}' is not a number")
        return None
    if whole:
        if not v.is_integer():
            errors.append(f"{what}: '{text}' is not a whole number")
            return None
        return int(v)
    return int(v) if v.is_integer() and "." not in text else v


def parse(form: Any) -> list[dict[str, Any]] | None:
    """The guards posted by the editor (None when the form has no editor)."""
    if not _list(form, "gd.present"):
        return None
    cols = {f: _list(form, f"gd.{f}") for f in FIELDS}
    width = max((len(v) for v in cols.values()), default=0)
    out: list[dict[str, Any]] = []
    errors: list[str] = []
    for i in range(width):
        row = {f: (v[i].strip() if i < len(v) else "") for f, v in cols.items()}
        kind = row["kind"] or "field"
        filled = [f for f in FIELDS if f not in ("kind", "on_fail") and row[f]]
        if not filled:
            continue
        n = len(out) + 1
        g: dict[str, Any] = {}
        if row["name"]:
            g["name"] = row["name"]
        if kind == "field":
            g["field"] = row["field"]
            for k in NUMBERS:
                v = _number(row[k], f"Guard {n} {k}", errors)
                if v is not None:
                    g[k] = v
            if row["direction"]:
                if row["direction"] not in FLAG_RULES:
                    errors.append(f"Guard {n}: unknown direction '{row['direction']}'")
                else:
                    g[row["direction"]] = True
            d = _number(row["decimals"], f"Guard {n} decimals", errors, whole=True)
            if d is not None:
                g["decimals"] = d
        elif kind == "expression":
            g["expression"] = row["expression"]
        elif kind == "total":
            try:
                total = yaml.safe_load(row["total"]) if row["total"] else None
            except yaml.YAMLError as e:
                errors.append(f"Guard {n} total: not YAML ({str(e).splitlines()[0]})")
                total = None
            if not isinstance(total, dict):
                errors.append(f"Guard {n} total: give e.g. sum_change: {{field: price, max: 5000}}")
                total = {}
            g["total"] = total
        else:
            errors.append(f"Guard {n}: unknown kind '{kind}'")
            continue
        if kind != "field":
            stray = [k for k in (*NUMBERS, "decimals", "direction") if row[k]]
            if stray:
                errors.append(f"Guard {n} ({kind}): {', '.join(stray)} go with a field guard")
        if row["when"]:
            g["when"] = row["when"]
        if row["on_fail"]:
            g["on_fail"] = row["on_fail"]
        if row["description"]:
            g["description"] = row["description"]
        try:
            Guard.model_validate(g)
        except ValidationError as e:
            for err in e.errors():
                where = ".".join(str(x) for x in err["loc"])
                msg = str(err["msg"]).removeprefix("Value error, ")
                errors.append(f"Guard {n}{' ' + where if where else ''}: {msg}")
        out.append(g)
    if errors:
        raise FormErrors(errors)
    return out


def apply(form: Any, vals: dict[str, Any], managed: set[str]) -> None:
    """Put the posted guards into `vals` (and mark `guards` managed, so none removes it)."""
    guards = parse(form)
    if guards is None:
        return
    managed.add("guards")
    if guards:
        vals["guards"] = guards


def context(model: type[BaseModel], data: dict[str, Any]) -> dict[str, Any]:
    """Template context of the editor (`guards` None: the destination type has none)."""
    if not has_guards(model):
        return {"guards": None}
    rows = view(data.get("guards"))
    return {
        "guards": rows,
        "guard_summaries": [summary(r) for r in rows if any(r[f] for f in FIELDS if f != "kind")],
        "guard_kinds": KINDS,
        "guard_kind_help": KIND_HELP,
        "guard_actions": ACTIONS,
        "guard_action_help": ACTION_HELP,
        "guard_directions": DIRECTIONS,
        "guard_has_was": str(data.get("type") or "dataverse") in ("dataverse", "fo", "bc"),
    }
