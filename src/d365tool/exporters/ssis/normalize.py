"""Compare jobs across an export / import round trip.

`normalize_job` drops what SSIS has no place for (origin, profile, descriptions, notes,
file-action names)
and canonicalises SQL (comments, parentheses, identifier quoting, function spellings such
as ifnull / coalesce), so two jobs that differ only in presentation compare equal.
"""

from __future__ import annotations

import re
from typing import Any

import sqlglot
from sqlglot import exp

from d365tool.jobs.models import Job


def canonical_sql(sql: str) -> str:
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.ParseError:
        return " ".join(sql.split())

    def fix(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Paren):
            return node.this
        if isinstance(node, exp.Identifier):
            node.set("quoted", True)
        if isinstance(node, exp.Table):
            node.set("this", exp.to_identifier(node.name.lower(), quoted=True))
        return node

    tree = tree.transform(fix)
    return tree.sql(dialect="sqlite", comments=False)


def canonical_condition(cond: str) -> str:
    return canonical_sql(f"SELECT 1 WHERE {cond}")


def canonical_expression(text: str) -> str:
    from d365tool.jobs.expressions import Untranslatable, compile_expression

    try:
        sql, _ = compile_expression(text, None, None)
    except Untranslatable:
        return " ".join(text.split())
    return canonical_sql(re.sub(r"\bas_number\(", "(", f"SELECT {sql}"))


def canonical_transform(t: dict[str, Any]) -> dict[str, Any]:
    from d365tool.jobs.transforms import table_ref

    t = dict(t)
    for k in ("input", "reference", "left", "right"):
        if t.get(k):
            t[k] = table_ref(t[k]).lower()
    if t.get("inputs"):
        t["inputs"] = [table_ref(x).lower() for x in t["inputs"]]
    if t.get("mapping"):
        t["mapping"] = {table_ref(k).lower(): v for k, v in t["mapping"].items()}
    if t.get("type") == "derived_column":
        t["columns"] = {k: canonical_expression(v) for k, v in t["columns"].items()}
    if t.get("type") == "conditional_split":
        t["outputs"] = [
            {**o, "condition": canonical_expression(o["condition"])} for o in t["outputs"]
        ]
    return t


def normalize_job(job: Job) -> dict[str, Any]:
    d = job.model_dump(mode="json", by_alias=True, exclude_defaults=True)
    for k in ("origin", "profile"):
        d.pop(k, None)
    for src in d.get("sources", {}).values():
        src.pop("description", None)
        kf = src.get("key_filter")
        if kf:
            kf["from"] = kf["from"].lower()
    d["sources"] = {k.lower(): v for k, v in d.get("sources", {}).items()}
    for s in d.get("steps", []):
        s.pop("description", None)
        s["name"] = s["name"].lower()
        if s.get("sql") is not None:
            s["sql"] = canonical_sql(s["sql"])
        if s.get("transform"):
            s["transform"] = canonical_transform(s["transform"])
    d["steps"] = sorted(d.get("steps", []), key=lambda s: s["name"])
    for dest in d.get("destinations", []):
        for k in ("description", "notes"):
            dest.pop(k, None)
        dest["from"] = dest["from"].lower()
        if dest.get("name"):
            dest["name"] = dest["name"].lower()
        if dest.get("when"):
            dest["when"] = canonical_condition(dest["when"])
    d["destinations"] = sorted(
        d.get("destinations", []),
        key=lambda x: (x.get("name") or "", x.get("entity") or x.get("path") or "", x["from"]),
    )
    for fa in d.get("post", []):
        fa.pop("description", None)
    for t in d.get("todo", []):
        for k in ("reason", "original"):
            if t.get(k):
                t[k] = t[k].strip()
    return d


def diff_jobs(a: Job, b: Job) -> list[str]:
    """Paths where the normalised jobs differ (empty when equivalent)."""
    out: list[str] = []

    def walk(x: Any, y: Any, path: str) -> None:
        if isinstance(x, dict) and isinstance(y, dict):
            for k in sorted(set(x) | set(y)):
                walk(x.get(k), y.get(k), f"{path}.{k}" if path else k)
        elif isinstance(x, list) and isinstance(y, list) and len(x) == len(y):
            for i, (p, q) in enumerate(zip(x, y, strict=True)):
                walk(p, q, f"{path}[{i}]")
        elif x != y:
            out.append(f"{path}: {x!r} != {y!r}")

    walk(normalize_job(a), normalize_job(b), "")
    return out
