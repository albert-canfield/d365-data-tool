"""Tailored designer forms for transform steps: defaults for new nodes, and parsing the
posted form back into the plain `transform:` mapping.

Form fields are named `t.<field>`; repeated rows (derived columns, split outputs, keys,
aggregations, ...) post one value per row under the same name, read with `getlist`.
A column picker posts a select value, or (when the columns aren't known) a text box
with one name per line; both parse the same way.
"""

from __future__ import annotations

from typing import Any

import yaml

from d365tool.jobs.transforms import (
    AUDIT_ITEMS,
    MASK_STRATEGIES,
    RULES,
    SCD_CHANGE_TYPES,
    TRANSFORM_LABELS,
    WINDOW_FUNCTIONS,
)
from d365tool.ui.forms import FormErrors

ADJUST_ROUNDING_LABELS = [
    ("half_up", "half up (1.175 to 1.18)"),
    ("half_even", "half even (1.165 to 1.16)"),
    ("half_down", "half down (1.175 to 1.17)"),
    ("up", "up (toward +infinity)"),
    ("down", "down (toward -infinity)"),
    ("toward_zero", "toward zero"),
    ("away_from_zero", "away from zero"),
    ("none", "no rounding"),
]

PREFIXES = {
    "derived_column": "derived",
    "conditional_split": "split",
    "lookup": "lookup",
    "sort": "sorted",
    "aggregate": "totals",
    "merge_join": "joined",
    "union_all": "combined",
    "data_conversion": "converted",
    "pivot": "pivoted",
    "unpivot": "unpivoted",
    "row_count": "counted",
    "select_columns": "selected",
    "distinct": "unique_rows",
    "sample": "sample",
    "compare": "compared",
    "fingerprint": "hashed",
    "mask": "masked",
    "validate": "validated",
    "dedupe": "deduped",
    "row_number": "numbered",
    "split_rows": "split_rows",
    "join_rows": "joined_rows",
    "json_extract": "from_json",
    "json_build": "to_json",
    "xml_extract": "from_xml",
    "audit_columns": "audited",
    "fuzzy_lookup": "fuzzy_matched",
    "fuzzy_group": "fuzzy_grouped",
    "scd": "dimension",
    "profile": "profiled",
    "net_changes": "changes",
    "adjust": "adjusted",
}

SCRIPT_TEMPLATE = {
    "rows": (
        "def process(row, ctx):\n"
        "    # row: dict of column -> value. Return the row (changed or not), a list of\n"
        "    # rows, or None to drop it. ctx.vars: job vars; ctx.log(...): write to the log.\n"
        "    return row\n"
    ),
    "table": (
        "def process(rows, ctx):\n"
        "    # rows: list of dicts. Return the output rows.\n"
        "    return rows\n"
    ),
}

SCRIPT_TEMPLATES = {
    "python": SCRIPT_TEMPLATE["rows"],
    "csharp": (
        "public override void PreExecute()\n"
        "{\n"
        "    base.PreExecute();\n"
        "}\n"
        "\n"
        "public override void Input0_ProcessInputRow(Input0Buffer Row)\n"
        "{\n"
        "    // Row.Column reads and sets a column; Row.Column_IsNull is true for a missing\n"
        "    // value. Variables.Name holds the job vars.\n"
        "}\n"
        "\n"
        "public override void PostExecute()\n"
        "{\n"
        "    base.PostExecute();\n"
        "}\n"
    ),
    "vb": (
        "Public Overrides Sub Input0_ProcessInputRow(ByVal Row As Input0Buffer)\n"
        "    ' Row.Column reads and sets a column; Variables.Name holds the job vars.\n"
        "End Sub\n"
    ),
}
TASK_TEMPLATES = {
    "python": (
        "def process(rows, ctx):\n"
        "    # rows[0] holds the flow's vars; return a dict of the vars to change.\n"
        "    return {}\n"
    ),
    "csharp": (
        "public void Main()\n"
        "{\n"
        '    // Dts.Variables["User::Name"].Value reads and sets flow vars.\n'
        "    Dts.TaskResult = (int)ScriptResults.Success;\n"
        "}\n"
    ),
    "vb": (
        "Public Sub Main()\n"
        '    \' Dts.Variables("User::Name").Value reads and sets flow vars.\n'
        "    Dts.TaskResult = ScriptResults.Success\n"
        "End Sub\n"
    ),
}

PALETTE = [
    (
        "Rows",
        ["derived_column", "conditional_split", "data_conversion", "row_count", "sample"]
        + ["split_rows", "adjust"],
    ),
    (
        "Columns",
        ["select_columns", "pivot", "unpivot", "fingerprint", "audit_columns"]
        + ["json_extract", "json_build", "xml_extract"],
    ),
    ("Combine", ["lookup", "merge_join", "union_all", "compare", "scd", "net_changes"]),
    ("Order and group", ["sort", "distinct", "aggregate", "dedupe", "row_number", "join_rows"]),
    ("Data quality", ["validate", "mask", "fuzzy_lookup", "fuzzy_group", "profile"]),
]


def palette() -> list[tuple[str, list[tuple[str, str]]]]:
    return [(g, [(t, TRANSFORM_LABELS[t]) for t in types]) for g, types in PALETTE]


def default_transform(
    typ: str, tables: list[str], columns: list[str] | None, taken_vars: set[str]
) -> dict[str, Any]:
    """A valid starting point for a new transform node reading the last table."""
    if typ not in PREFIXES:
        raise ValueError(f"unknown transform type '{typ}'")
    if not tables:
        raise ValueError("add a source first: a transform reads a table")
    last = tables[-1]
    prev = tables[-2] if len(tables) > 1 else last
    cols = list(columns or []) or ["id", "name", "value"]
    c0 = cols[0]
    c1 = cols[1] if len(cols) > 1 else c0
    c2 = cols[2] if len(cols) > 2 else c1
    t: dict[str, Any] = {"type": typ}
    if typ == "merge_join":
        return t | {"left": prev, "right": last, "join": "inner", "keys": {c0: c0}}
    if typ == "union_all":
        return t | {"inputs": [prev, last]}
    t["input"] = last
    if typ == "derived_column":
        t["columns"] = {"new_column": "NULL"}
    elif typ == "conditional_split":
        t["outputs"] = [{"name": "output1", "condition": "TRUE"}]
    elif typ == "lookup":
        t |= {"input": last, "reference": prev, "keys": {c0: c0}}
    elif typ == "sort":
        t["by"] = [c0]
    elif typ == "aggregate":
        t |= {"group_by": [c0], "aggregations": [{"name": "rows", "function": "count_all"}]}
    elif typ == "data_conversion":
        t["conversions"] = [{"column": c0, "to": "text"}]
    elif typ == "pivot":
        t |= {"keys": [c0], "pivot_column": c1, "value_column": c2, "values": ["value1"]}
    elif typ == "unpivot":
        t["columns"] = [c1]
    elif typ == "row_count":
        name, n = "row_count", 1
        while name.lower() in taken_vars:
            n += 1
            name = f"row_count_{n}"
        t["variable"] = name
    elif typ == "sample":
        t["rows"] = 100
    elif typ == "compare":
        t |= {"compare_to": prev, "keys": [c0]}
    elif typ == "mask":
        t["columns"] = [{"column": c1, "strategy": "redact"}]
    elif typ == "validate":
        t["rules"] = [{"column": c0, "rule": "required"}]
    elif typ == "dedupe":
        t["keys"] = [c0]
    elif typ == "row_number":
        t["order_by"] = [c0]
    elif typ == "split_rows":
        t["column"] = c1
    elif typ == "join_rows":
        t |= {"group_by": [c0], "column": c1}
    elif typ == "json_extract":
        t |= {"column": c1, "fields": {"json_value": "$.value"}}
    elif typ == "json_build":
        t |= {"name": "json", "fields": {c0: c0, c1: c1}}
    elif typ == "xml_extract":
        t |= {"column": c1, "fields": {"xml_value": "value"}}
    elif typ == "fuzzy_lookup":
        t |= {"reference": prev, "match": {c1: c1}}
    elif typ == "fuzzy_group":
        t["columns"] = [c1]
    elif typ == "scd":
        t |= {"dimension": prev, "keys": [c0], "columns": {c1: "changing"}}
    elif typ == "net_changes":
        t["keys"] = [c0]
    elif typ == "adjust":
        t |= {"rules": prev, "match": [c0], "value": c2}
    return t


# Parsing


def _all(form: Any, name: str) -> list[str]:
    if hasattr(form, "getlist"):
        vals = [str(x) for x in form.getlist(name)]
    else:
        v = form.get(name)
        vals = [] if v is None else v if isinstance(v, list) else [str(v)]
    return [v.replace("\r\n", "\n") for v in vals]


def _one(form: Any, name: str, default: str = "") -> str:
    vals = _all(form, name)
    return vals[0].strip() if vals else default


def _names(form: Any, name: str) -> list[str]:
    """Column names from checkboxes or a one-per-line text box, in order, without repeats."""
    out: list[str] = []
    for v in _all(form, name):
        for line in v.split("\n"):
            line = line.strip()
            if line and line not in out:
                out.append(line)
    return out


def _rows(form: Any, *names: str) -> list[tuple[str, ...]]:
    cols = [_all(form, n) for n in names]
    width = max((len(c) for c in cols), default=0)
    rows = []
    for i in range(width):
        row = tuple((c[i] if i < len(c) else "").strip() for c in cols)
        if any(row):
            rows.append(row)
    return rows


def _flag(form: Any, name: str) -> bool:
    return "1" in _all(form, name)


def _int(v: str, what: str) -> int | None:
    if not v:
        return None
    try:
        return int(v)
    except ValueError:
        raise FormErrors([f"{what}: '{v}' is not a whole number"]) from None


def _pairs(form: Any, a: str, b: str, what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for x, y in _rows(form, a, b):
        if not x or not y:
            raise FormErrors([f"{what}: fill in both columns of every row"])
        out[x] = y
    return out


def parse_transform(typ: str, form: Any) -> dict[str, Any]:
    """The plain `transform:` mapping for a posted transform form (validated later by the
    job model when the file is saved)."""
    t: dict[str, Any] = {"type": typ}
    errors: list[str] = []
    if typ not in ("merge_join", "union_all"):
        t["input"] = _one(form, "t.input")
    if typ == "derived_column":
        cols: dict[str, str] = {}
        for name, expr in _rows(form, "t.col.name", "t.col.expr"):
            if not name or not expr:
                errors.append("derived columns: every row needs a name and an expression")
            elif name in cols:
                errors.append(f"derived columns: '{name}' is listed twice")
            else:
                cols[name] = expr
        t["columns"] = cols
    elif typ == "conditional_split":
        outs = []
        for name, cond in _rows(form, "t.out.name", "t.out.cond"):
            if not name or not cond:
                errors.append("outputs: every row needs a name and a condition")
            outs.append({"name": name, "condition": cond})
        t["outputs"] = outs
        default = _one(form, "t.default_output")
        if default and default != "default":
            t["default_output"] = default
    elif typ == "lookup":
        t["reference"] = _one(form, "t.reference")
        t["keys"] = _pairs(form, "t.key.in", "t.key.ref", "keys")
        copy = {}
        for name, ref in _rows(form, "t.copy.name", "t.copy.ref"):
            if not ref:
                errors.append("columns to copy: pick a reference column in every row")
            copy[name or ref] = ref
        if copy:
            t["columns"] = copy
        for k, default in (("match", "first"), ("no_match", "null")):
            v = _one(form, f"t.{k}", default)
            if v != default:
                t[k] = v
        if _flag(form, "t.ignore_case"):
            t["ignore_case"] = True
    elif typ == "sort":
        rows = _rows(form, "t.by.col", "t.by.dir")
        t["by"] = [c + (" desc" if d == "desc" else "") for c, d in rows if c]
        if _flag(form, "t.remove_duplicates"):
            t["remove_duplicates"] = True
    elif typ == "aggregate":
        group = _names(form, "t.group_by")
        if group:
            t["group_by"] = group
        aggs = []
        for name, fn, col in _rows(form, "t.agg.name", "t.agg.fn", "t.agg.col"):
            a = {"name": name or (f"{fn}_{col}" if col else fn), "function": fn or "count_all"}
            if col and a["function"] != "count_all":
                a["column"] = col
            aggs.append(a)
        if aggs:
            t["aggregations"] = aggs
    elif typ == "merge_join":
        t["left"] = _one(form, "t.left")
        t["right"] = _one(form, "t.right")
        t["join"] = _one(form, "t.join", "inner") or "inner"
        t["keys"] = _pairs(form, "t.key.left", "t.key.right", "keys")
        for k in ("left_columns", "right_columns"):
            v = _names(form, f"t.{k}")
            if v:
                t[k] = v
        if _flag(form, "t.nulls_equal"):
            t["nulls_equal"] = True
    elif typ == "union_all":
        t["inputs"] = [r[0] for r in _rows(form, "t.in.table") if r[0]]
        cols_ = _names(form, "t.columns")
        if cols_:
            t["columns"] = cols_
        text = _one(form, "t.mapping")
        if text:
            try:
                m = yaml.safe_load(text)
            except yaml.YAMLError as e:
                raise FormErrors([f"mapping: not valid YAML: {str(e).splitlines()[0]}"]) from None
            if not isinstance(m, dict):
                raise FormErrors(["mapping: expected input -> {output column: input column}"])
            t["mapping"] = m
    elif typ == "data_conversion":
        convs = []
        for col, to, name, scale in _rows(form, "t.cv.col", "t.cv.to", "t.cv.name", "t.cv.scale"):
            c: dict[str, Any] = {"column": col, "to": to or "text"}
            if name:
                c["name"] = name
            s = _int(scale, "scale")
            if s is not None:
                c["scale"] = s
            convs.append(c)
        t["conversions"] = convs
    elif typ == "pivot":
        t["keys"] = _names(form, "t.keys")
        t["pivot_column"] = _one(form, "t.pivot_column")
        t["value_column"] = _one(form, "t.value_column")
        t["values"] = _names(form, "t.values")
        agg = _one(form, "t.aggregate", "max")
        if agg != "max":
            t["aggregate"] = agg
        prefix = _one(form, "t.prefix")
        if prefix:
            t["prefix"] = prefix
    elif typ == "unpivot":
        t["columns"] = _names(form, "t.columns")
        keep = _names(form, "t.keep")
        if keep:
            t["keep"] = keep
        for k, default in (("name_column", "attribute"), ("value_column", "value")):
            v = _one(form, f"t.{k}", default) or default
            if v != default:
                t[k] = v
        if not _flag(form, "t.skip_nulls"):
            t["skip_nulls"] = False
    elif typ == "row_count":
        t["variable"] = _one(form, "t.variable")
    elif typ == "select_columns":
        _select(form, t)
    elif typ == "distinct":
        cols_ = _names(form, "t.columns")
        if cols_:
            t["columns"] = cols_
    elif typ == "sample":
        mode = _one(form, "t.mode", "rows")
        amount = _one(form, "t.amount")
        if mode == "percent":
            try:
                t["percent"] = float(amount)
            except ValueError:
                errors.append(f"percent: '{amount}' is not a number")
        else:
            t["rows"] = _int(amount, "rows") or 0
        if _flag(form, "t.random"):
            t["random"] = True
            seed = _int(_one(form, "t.seed"), "seed")
            if seed:
                t["seed"] = seed
    elif typ in DATA_PARSERS:
        DATA_PARSERS[typ](form, t, errors)
    else:
        raise FormErrors([f"unknown transform type '{typ}'"])
    if errors:
        raise FormErrors(list(dict.fromkeys(errors)))
    return t


def _select(form: Any, t: dict[str, Any]) -> None:
    rows = _rows(form, "t.sel.col", "t.sel.new", "t.sel.pos")
    if rows:
        kept = set(_all(form, "t.sel.keep"))
        chosen = []
        for i, (col, new, pos) in enumerate(rows):
            if col in kept:
                p = _int(pos, f"position of {col}")
                chosen.append((p if p is not None else i + 1, i, col, new))
        chosen.sort()
        order = [c for _, _, c, _ in chosen]
        all_cols = [r[0] for r in rows]
        if order != all_cols:
            t["columns"] = order
        rename = {c: n for _, _, c, n in chosen if n and n != c}
        if rename:
            t["rename"] = rename
        return
    for k in ("columns", "drop"):
        v = _names(form, f"t.{k}")
        if v:
            t[k] = v
    rename = {}
    for line in _one(form, "t.rename").split("\n"):
        if line.strip():
            old, sep, new = line.partition("=")
            if not sep:
                raise FormErrors([f"rename: expected 'old = new', got '{line.strip()}'"])
            rename[old.strip()] = new.strip()
    if rename:
        t["rename"] = rename


# The data transforms (compare, mask, validate, fuzzy, ...)


def _opts(text: str, what: str) -> dict[str, Any]:
    """`key: value, key: value` (a YAML flow mapping without braces) as a dict."""
    text = text.strip()
    if not text:
        return {}
    src = text if text.startswith("{") else "{" + text + "}"
    try:
        v = yaml.safe_load(src)
    except yaml.YAMLError:
        raise FormErrors(
            [f"{what}: expected 'name: value, name: value'; quote text with : , [ ] {{ }}"]
        ) from None
    if not isinstance(v, dict):
        raise FormErrors([f"{what}: expected 'name: value, name: value'"])
    return {str(k): x for k, x in v.items()}


def opts_text(d: dict[str, Any], skip: tuple[str, ...]) -> str:
    """The inverse of `_opts`: the settings other than `skip`, one line."""
    parts = []
    for k, v in d.items():
        if k in skip or v is None:
            continue
        val = yaml.safe_dump(v, default_flow_style=True, allow_unicode=True, width=4096)
        parts.append(f"{k}: {val.strip().removesuffix('...').strip()}")
    return ", ".join(parts)


def _set(t: dict[str, Any], key: str, value: Any, default: Any) -> None:
    if value != default:
        t[key] = value


def _order_by(form: Any) -> list[str]:
    return [
        c + (" desc" if d == "desc" else "") for c, d in _rows(form, "t.ord.col", "t.ord.dir") if c
    ]


def _float(v: str, what: str) -> float | None:
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        raise FormErrors([f"{what}: '{v}' is not a number"]) from None


def _p_compare(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    t["compare_to"] = _one(form, "t.compare_to")
    t["keys"] = _names(form, "t.keys")
    _set(t, "columns", _names(form, "t.columns"), [])
    _set(t, "ignore_case", _flag(form, "t.ignore_case"), False)
    _set(t, "ignore_whitespace", _flag(form, "t.ignore_whitespace"), False)
    _set(t, "empty_as_null", _flag(form, "t.empty_as_null"), True)
    _set(t, "changes_column", _one(form, "t.changes_column") or None, None)


def _p_fingerprint(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    _set(t, "columns", _names(form, "t.columns"), [])
    _set(t, "name", _one(form, "t.name") or "_hash", "_hash")
    _set(t, "algorithm", _one(form, "t.algorithm", "sha256") or "sha256", "sha256")
    for k, default in (
        ("trim", True),
        ("ignore_case", False),
        ("normalize_numbers", True),
        ("empty_as_null", True),
    ):
        _set(t, k, _flag(form, f"t.{k}"), default)


def _p_mask(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    cols = []
    for col, strategy, opts in _rows(form, "t.mk.col", "t.mk.strategy", "t.mk.opts"):
        if not col:
            errors.append("masked columns: pick a column in every row")
            continue
        cols.append({"column": col, "strategy": strategy or "redact", **_opts(opts, col)})
    t["columns"] = cols
    _set(t, "seed", _one(form, "t.seed") or "env:D365TOOL_MASK_SEED", "env:D365TOOL_MASK_SEED")


def _p_validate(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    rules = []
    for col, rule, opts in _rows(form, "t.rule.col", "t.rule.rule", "t.rule.opts"):
        if not col:
            errors.append("rules: pick a column in every row")
            continue
        rules.append({"column": col, "rule": rule or "required", **_opts(opts, col)})
    t["rules"] = rules
    _set(t, "errors_column", _one(form, "t.errors_column") or "_errors", "_errors")


def _p_dedupe(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    t["keys"] = _names(form, "t.keys")
    _set(t, "order_by", _order_by(form), [])
    _set(t, "keep", _one(form, "t.keep", "first") or "first", "first")
    _set(t, "ignore_case", _flag(form, "t.ignore_case"), False)


def _p_row_number(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    _set(t, "partition_by", _names(form, "t.partition_by"), [])
    _set(t, "order_by", _order_by(form), [])
    cols = []
    for name, fn, col, opts in _rows(form, "t.win.name", "t.win.fn", "t.win.col", "t.win.opts"):
        c: dict[str, Any] = {"name": name or fn or "row_number", "function": fn or "row_number"}
        if col and c["function"] not in ("row_number", "rank", "dense_rank"):
            c["column"] = col
        c.update(_opts(opts, c["name"]))
        cols.append(c)
    if cols != [{"name": "row_number", "function": "row_number"}]:
        t["columns"] = cols


def _p_split_rows(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    t["column"] = _one(form, "t.column")
    vals = _all(form, "t.separator")
    _set(t, "separator", vals[0] if vals else ";", ";")
    _set(t, "name", _one(form, "t.name") or None, None)
    _set(t, "position_column", _one(form, "t.position_column") or None, "_position")
    _set(t, "trim", _flag(form, "t.trim"), True)
    _set(t, "skip_empty", _flag(form, "t.skip_empty"), True)
    _set(t, "keep_empty_rows", _flag(form, "t.keep_empty_rows"), False)


def _p_join_rows(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    _set(t, "group_by", _names(form, "t.group_by"), [])
    t["column"] = _one(form, "t.column")
    _set(t, "name", _one(form, "t.name") or None, None)
    vals = _all(form, "t.separator")
    _set(t, "separator", vals[0] if vals else ", ", ", ")
    _set(t, "order_by", _order_by(form), [])
    _set(t, "distinct", _flag(form, "t.distinct"), False)


def _fields(form: Any, a: str, b: str, what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for x, y in _rows(form, a, b):
        if not x or not y:
            raise FormErrors([f"{what}: fill in both parts of every row"])
        out[x] = y
    return out


def _p_json_extract(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    t["column"] = _one(form, "t.column")
    t["fields"] = _fields(form, "t.f.name", "t.f.path", "fields")
    _set(t, "keep_source", _flag(form, "t.keep_source"), True)


def _p_xml_extract(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    _p_json_extract(form, t, errors)
    _set(t, "ignore_namespaces", _flag(form, "t.ignore_namespaces"), True)


def _p_json_build(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    _set(t, "name", _one(form, "t.name") or "json", "json")
    _set(t, "shape", _one(form, "t.shape", "object") or "object", "object")
    t["fields"] = _fields(form, "t.f.name", "t.f.col", "fields")
    _set(t, "skip_nulls", _flag(form, "t.skip_nulls"), False)
    _set(t, "drop_columns", _flag(form, "t.drop_columns"), False)


def _p_audit(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    from d365tool.jobs.transforms import _default_audit

    cols = _fields(form, "t.a.name", "t.a.item", "columns")
    if cols != _default_audit():
        t["columns"] = cols


def _p_fuzzy_common(form: Any, t: dict[str, Any], threshold: float) -> None:
    th = _float(_one(form, "t.threshold"), "threshold")
    _set(t, "threshold", threshold if th is None else th, threshold)
    _set(t, "method", _one(form, "t.method", "combined") or "combined", "combined")
    for k in ("ignore_accents", "ignore_punctuation", "remove_suffixes"):
        _set(t, k, _flag(form, f"t.{k}"), True)
    _set(t, "stopwords", _names(form, "t.stopwords"), [])


def _weights_of(rows: list[tuple[str, str]]) -> dict[str, float]:
    out = {}
    for col, w in rows:
        v = _float(w, f"weight of {col}")
        if v is not None and v != 1:
            out[col] = v
    return out


def _p_fuzzy_lookup(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    t["reference"] = _one(form, "t.reference")
    rows = _rows(form, "t.m.in", "t.m.ref", "t.m.w")
    match = {}
    for a, b, _ in rows:
        if not a or not b:
            errors.append("match columns: pick both columns in every row")
        match[a] = b
    t["match"] = match
    _set(t, "weights", _weights_of([(a, w) for a, _, w in rows]), {})
    _set(t, "block", _pairs(form, "t.b.in", "t.b.ref", "exact columns"), {})
    _p_fuzzy_common(form, t, 0.8)
    top = _int(_one(form, "t.top"), "matches per row")
    _set(t, "top", top or 1, 1)
    copy = {}
    for name, ref in _rows(form, "t.copy.name", "t.copy.ref"):
        if not ref:
            errors.append("columns to copy: pick a reference column in every row")
        copy[name or ref] = ref
    _set(t, "columns", copy, {})
    _set(t, "prefix", _all(form, "t.prefix")[0] if _all(form, "t.prefix") else "ref_", "ref_")
    _set(t, "score_column", _one(form, "t.score_column") or "_score", "_score")
    _set(t, "confidence_column", _one(form, "t.confidence_column") or None, None)
    _set(t, "similarity_prefix", _one(form, "t.similarity_prefix") or None, None)


def _p_fuzzy_group(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    rows = [(c, w) for c, w in _rows(form, "t.m.in", "t.m.w") if c]
    t["columns"] = [c for c, _ in rows]
    _set(t, "weights", _weights_of(rows), {})
    _set(t, "block", _names(form, "t.block"), [])
    _set(t, "order_by", _order_by(form), [])
    _p_fuzzy_common(form, t, 0.85)
    _set(t, "row_column", _one(form, "t.row_column") or None, None)
    _set(t, "clean_suffix", _one(form, "t.clean_suffix") or None, None)
    _set(t, "similarity_prefix", _one(form, "t.similarity_prefix") or None, None)


def _value(v: str) -> str | int:
    """A flag value typed in a form: whole numbers as numbers, other text as is."""
    try:
        return int(v)
    except ValueError:
        return v


def _p_scd(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    t["dimension"] = _one(form, "t.dimension")
    t["keys"] = _names(form, "t.keys")
    cols: dict[str, str] = {}
    for col, kind in _rows(form, "t.sc.col", "t.sc.kind"):
        if not col:
            errors.append("attribute columns: pick a column in every row")
        elif col in cols:
            errors.append(f"attribute columns: '{col}' is listed twice")
        else:
            cols[col] = kind or "changing"
    t["columns"] = cols
    for k in ("current_column", "start_column", "end_column", "surrogate_key"):
        _set(t, k, _one(form, f"t.{k}") or None, None)
    _set(t, "current_value", _value(_one(form, "t.current_value") or "1"), 1)
    _set(t, "expired_value", _value(_one(form, "t.expired_value") or "0"), 0)
    _set(t, "effective_date", _one(form, "t.effective_date") or None, None)
    _set(t, "fixed_change", _one(form, "t.fixed_change", "fail") or "fail", "fail")
    _set(t, "update_all_history", _flag(form, "t.update_all_history"), False)
    _set(t, "inferred_member", _flag(form, "t.inferred_member"), False)
    _set(t, "inferred_column", _one(form, "t.inferred_column") or None, None)
    _set(t, "action_column", _one(form, "t.action_column") or "_scd_action", "_scd_action")
    _set(t, "changes_column", _one(form, "t.changes_column") or None, "_changes")
    _set(t, "ignore_case", _flag(form, "t.ignore_case"), False)
    _set(t, "ignore_whitespace", _flag(form, "t.ignore_whitespace"), False)
    _set(t, "empty_as_null", _flag(form, "t.empty_as_null"), True)


def _p_profile(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    _set(t, "columns", _names(form, "t.columns"), [])
    for k, what, default in (("top", "most common values", 10), ("patterns", "patterns", 5)):
        v = _int(_one(form, f"t.{k}"), what)
        _set(t, k, default if v is None else v, default)
    _set(t, "keys", _flag(form, "t.keys"), True)
    th = _float(_one(form, "t.key_threshold"), "key strength")
    _set(t, "key_threshold", 1.0 if th is None else th, 1.0)
    _set(t, "dependencies", _flag(form, "t.dependencies"), True)
    th = _float(_one(form, "t.dependency_threshold"), "dependency strength")
    _set(t, "dependency_threshold", 0.95 if th is None else th, 0.95)
    _set(t, "max_pair_columns", _int(_one(form, "t.max_pair_columns"), "columns") or 12, 12)
    _set(t, "file", _one(form, "t.file") or None, None)


def _p_net_changes(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    t["keys"] = _names(form, "t.keys")
    _set(t, "columns", _names(form, "t.columns"), [])
    _set(t, "snapshot", _one(form, "t.snapshot") or None, None)
    _set(t, "detect_deletes", _flag(form, "t.detect_deletes"), True)
    _set(t, "change_column", _one(form, "t.change_column") or "_change", "_change")
    for k, default in (
        ("trim", True),
        ("ignore_case", False),
        ("normalize_numbers", True),
        ("empty_as_null", True),
    ):
        _set(t, k, _flag(form, f"t.{k}"), default)


def _p_adjust(form: Any, t: dict[str, Any], errors: list[str]) -> None:
    t["rules"] = _one(form, "t.rules")
    pairs = [(r or i, i or r) for r, i in _rows(form, "t.am.rule", "t.am.in")]
    if all(r == i for r, i in pairs):
        t["match"] = [r for r, _ in pairs]
    else:
        t["match"] = dict(pairs)
    t["value"] = _one(form, "t.value")
    _set(t, "output", _one(form, "t.output") or None, None)
    _set(t, "specific_first", _flag(form, "t.specific_first"), True)
    _set(t, "on_tie", _one(form, "t.on_tie", "error") or "error", "error")
    _set(t, "ignore_case", _flag(form, "t.ignore_case"), True)
    _set(t, "kind_column", _one(form, "t.kind_column") or "kind", "kind")
    _set(t, "amount_column", _one(form, "t.amount_column") or "amount", "amount")
    for k in ("unit_column", "rounding_column", "step_column", "ending_column"):
        _set(t, k, _one(form, f"t.{k}") or None, None)
    for k in ("min_column", "max_column"):
        _set(t, k, _one(form, f"t.{k}") or None, None)
    _set(t, "rounding", _one(form, "t.rounding", "half_up") or "half_up", "half_up")
    step = _float(_one(form, "t.step"), "step")
    _set(t, "step", 0.01 if step is None else step, 0.01)
    unit = _float(_one(form, "t.amount_unit"), "amount unit")
    _set(t, "amount_unit", 1 if unit is None else unit, 1)
    _set(t, "ending", _float(_one(form, "t.ending"), "price ending"), None)
    _set(t, "keep_unmatched", _flag(form, "t.keep_unmatched"), True)
    for k, default in (
        ("rule_column", "adjust_rule"),
        ("change_column", "adjust_change"),
        ("note_column", "adjust_note"),
    ):
        _set(t, k, _one(form, f"t.{k}") or default, default)


DATA_PARSERS = {
    "compare": _p_compare,
    "fingerprint": _p_fingerprint,
    "mask": _p_mask,
    "validate": _p_validate,
    "dedupe": _p_dedupe,
    "row_number": _p_row_number,
    "split_rows": _p_split_rows,
    "join_rows": _p_join_rows,
    "json_extract": _p_json_extract,
    "json_build": _p_json_build,
    "xml_extract": _p_xml_extract,
    "audit_columns": _p_audit,
    "fuzzy_lookup": _p_fuzzy_lookup,
    "fuzzy_group": _p_fuzzy_group,
    "scd": _p_scd,
    "profile": _p_profile,
    "net_changes": _p_net_changes,
    "adjust": _p_adjust,
}


def _sort_rows(items: Any) -> list[tuple[str, str]]:
    out = []
    for item in items or []:
        parts = str(item).strip().rsplit(None, 1)
        if len(parts) == 2 and parts[1].lower() in ("asc", "desc"):
            out.append((parts[0], parts[1].lower()))
        else:
            out.append((str(item).strip(), "asc"))
    return out


def view(t: dict[str, Any]) -> dict[str, Any]:
    """Template-friendly values for a transform mapping (rows as lists)."""
    v: dict[str, Any] = dict(t)
    v["choices"] = {
        "mask": MASK_STRATEGIES,
        "rules": RULES,
        "window": WINDOW_FUNCTIONS,
        "audit": AUDIT_ITEMS,
        "scd": SCD_CHANGE_TYPES,
        "rounding": ADJUST_ROUNDING_LABELS,
    }
    typ = t.get("type")
    cols = t.get("columns")
    keys = t.get("keys")
    v["derived"] = list(cols.items()) if typ == "derived_column" and isinstance(cols, dict) else []
    v["keys_list"] = list(keys.items()) if isinstance(keys, dict) else []
    v["copy"] = (
        list(cols.items()) if typ in ("lookup", "fuzzy_lookup") and isinstance(cols, dict) else []
    )
    v["sort"] = _sort_rows(t.get("by"))
    v["order_rows"] = _sort_rows(t.get("order_by"))
    v["mask_rows"] = [
        (r.get("column", ""), r.get("strategy", "redact"), opts_text(r, ("column", "strategy")))
        for r in t.get("columns") or []
        if typ == "mask" and isinstance(r, dict)
    ]
    v["rule_rows"] = [
        (r.get("column", ""), r.get("rule", "required"), opts_text(r, ("column", "rule")))
        for r in t.get("rules") or []
        if isinstance(r, dict)
    ]
    wins = t.get("columns") if typ == "row_number" else None
    if typ == "row_number" and wins is None:
        wins = [{"name": "row_number", "function": "row_number"}]
    v["win_rows"] = [
        (
            r.get("name", ""),
            r.get("function", "row_number"),
            r.get("column") or "",
            opts_text(r, ("name", "function", "column")),
        )
        for r in wins or []
        if isinstance(r, dict)
    ]
    fields = t.get("fields")
    v["field_rows"] = list(fields.items()) if isinstance(fields, dict) else []
    if typ == "audit_columns":
        from d365tool.jobs.transforms import _default_audit

        audit = cols if isinstance(cols, dict) else _default_audit()
        v["audit_rows"] = list(audit.items())
    weights = t.get("weights") if isinstance(t.get("weights"), dict) else {}
    match = t.get("match")
    if typ == "fuzzy_lookup" and isinstance(match, dict):
        v["match_rows"] = [(a, b, weights.get(a, "")) for a, b in match.items()]
    elif typ == "fuzzy_group" and isinstance(cols, list):
        v["match_rows"] = [(c, "", weights.get(c, "")) for c in cols]
    else:
        v["match_rows"] = []
    v["scd_rows"] = list(cols.items()) if typ == "scd" and isinstance(cols, dict) else []
    if typ == "adjust":
        if isinstance(match, dict):
            v["adjust_match_rows"] = [(str(a), str(b)) for a, b in match.items()]
        elif isinstance(match, list):
            v["adjust_match_rows"] = [(str(c), str(c)) for c in match]
    block = t.get("block")
    v["block_rows"] = list(block.items()) if isinstance(block, dict) else []
    v["mapping_text"] = (
        yaml.safe_dump(t.get("mapping"), sort_keys=False).rstrip() if t.get("mapping") else ""
    )
    v["rename_text"] = "\n".join(f"{a} = {b}" for a, b in (t.get("rename") or {}).items())
    return v
