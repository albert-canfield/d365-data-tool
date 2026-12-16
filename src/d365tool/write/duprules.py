"""Match input rows to existing records with a duplicate detection rule's conditions.

A rule (`duplicaterule`) compares base-entity attributes with matching-entity attributes
through its conditions (`duplicaterulecondition`, operatorcode 0 exact, 1 same first N
characters, 2 same last N, 3 same date, 4 same date and time, 5 / 6 same choice label /
value; `ignoreblankvalues` makes an empty value match nothing). Each row's values become an
OData filter; rows are queried in groups (OR of their filters) and the returned records are
checked against every row locally, so case-sensitive rules stay exact.

https://learn.microsoft.com/power-apps/developer/data-platform/reference/entities/duplicaterule
https://learn.microsoft.com/power-apps/developer/data-platform/reference/entities/duplicaterulecondition
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import Any

from pydantic import BaseModel, Field

from d365tool.metadata.models import AttributeMeta, EntityMeta
from d365tool.write.coerce import odata_literal
from d365tool.write.payloads import Record
from d365tool.write.prepare import (
    Binding,
    RowIssue,
    WriteSpecError,
    apply_matches,
)
from d365tool.write.spec import MatchSpec

RULE_CHUNK = 10
OPERATORS = {
    0: "exact match",
    1: "same first characters",
    2: "same last characters",
    3: "same date",
    4: "same date and time",
    5: "exact match (choice label)",
    6: "exact match (choice value)",
}
QueryFn = Callable[[str, dict[str, Any]], Awaitable[list[dict[str, Any]]]]


class RuleCondition(BaseModel):
    base: str
    matching: str
    operator: int = 0
    param: int | None = None
    ignore_blank: bool = False


class DuplicateRule(BaseModel):
    id: str
    name: str
    base_entity: str
    matching_entity: str
    case_sensitive: bool = False
    exclude_inactive: bool = False
    published: bool = True
    conditions: list[RuleCondition] = Field(default_factory=list)

    @property
    def base_attributes(self) -> list[str]:
        return list(dict.fromkeys(c.base for c in self.conditions))


async def load_rule(text: str, query: QueryFn) -> DuplicateRule:
    """Read a rule by id or name with its conditions."""
    sel = (
        "duplicateruleid,name,baseentityname,matchingentityname,iscasesensitive,"
        "excludeinactiverecords,statecode,statuscode"
    )
    try:
        flt = f"duplicateruleid eq {uuid.UUID(text.strip('{} '))}"
    except ValueError:
        flt = "name eq '" + text.replace("'", "''") + "'"
    rules = await query("duplicaterules", {"$select": sel, "$filter": flt})
    if not rules:
        raise WriteSpecError(f"No duplicate detection rule '{text}'")
    if len(rules) > 1:
        raise WriteSpecError(
            f"{len(rules)} duplicate detection rules are named '{text}'; use its id"
        )
    r = rules[0]
    rid = str(r["duplicateruleid"]).lower()
    conds = await query(
        "duplicateruleconditions",
        {
            "$select": "baseattributename,matchingattributename,operatorcode,operatorparam,"
            "ignoreblankvalues",
            "$filter": f"_regardingobjectid_value eq {rid}",
        },
    )
    rule = DuplicateRule(
        id=rid,
        name=r.get("name") or rid,
        base_entity=str(r.get("baseentityname") or "").lower(),
        matching_entity=str(r.get("matchingentityname") or "").lower(),
        case_sensitive=bool(r.get("iscasesensitive")),
        exclude_inactive=bool(r.get("excludeinactiverecords")),
        published=r.get("statuscode") == 2,
        conditions=[
            RuleCondition(
                base=str(c["baseattributename"]).lower(),
                matching=str(c["matchingattributename"]).lower(),
                operator=int(c.get("operatorcode") or 0),
                param=c.get("operatorparam"),
                ignore_blank=bool(c.get("ignoreblankvalues")),
            )
            for c in conds
        ],
    )
    if not rule.conditions:
        raise WriteSpecError(f"Duplicate detection rule '{rule.name}' has no conditions")
    return rule


def check_rule(rule: DuplicateRule, entity: EntityMeta) -> list[str]:
    """Refuse a rule that can't find records of `entity`; return warnings."""
    name = entity.logical_name.lower()
    if rule.matching_entity != name or rule.base_entity != name:
        raise WriteSpecError(
            f"Duplicate rule '{rule.name}' compares {rule.base_entity} with "
            f"{rule.matching_entity}; matching rows to {name} records needs a rule on {name} "
            f"for both"
        )
    for c in rule.conditions:
        if c.operator not in OPERATORS:
            raise WriteSpecError(f"Duplicate rule '{rule.name}': unknown operator {c.operator}")
        for a in (c.base, c.matching):
            if entity.attribute(a) is None:
                raise WriteSpecError(f"Duplicate rule '{rule.name}': no attribute {a} on {name}")
        if c.operator in (1, 2) and not c.param:
            raise WriteSpecError(
                f"Duplicate rule '{rule.name}': {c.base} uses {OPERATORS[c.operator]} without N"
            )
    warnings = []
    if not rule.published:
        warnings.append(
            f"duplicate rule '{rule.name}' is not published; its conditions are used anyway"
        )
    return warnings


def _col(a: AttributeMeta) -> str:
    return f"_{a.logical_name}_value" if a.is_lookup else a.logical_name


def _text(v: Any) -> str:
    return str(v)


def _day(v: Any) -> date:
    return date.fromisoformat(str(v)[:10])


def _clause(c: RuleCondition, attr: AttributeMeta, value: Any) -> str | None:
    """OData filter for one condition and one row's value; None: the row can't match."""
    col = _col(attr)
    if value is None:
        return None if c.ignore_blank else f"{col} eq null"
    if c.operator == 1:
        lit = odata_literal(attr, _text(value)[: c.param or 0])
        return f"startswith({col},{lit})"
    if c.operator == 2:
        lit = odata_literal(attr, _text(value)[-(c.param or 0) :])
        return f"endswith({col},{lit})"
    if c.operator == 3:
        d = _day(value)
        return (
            f"{col} ge {d.isoformat()}T00:00:00Z and "
            f"{col} lt {(d + timedelta(days=1)).isoformat()}T00:00:00Z"
        )
    return f"{col} eq {odata_literal(attr, value)}"


def _same(rule: DuplicateRule, c: RuleCondition, mine: Any, theirs: Any) -> bool:
    if mine is None or theirs is None:
        return mine is None and theirs is None and not c.ignore_blank
    if c.operator in (3,):
        return _day(mine) == _day(theirs)
    if isinstance(mine, str) or isinstance(theirs, str):
        a, b = _text(mine), _text(theirs)
        if not rule.case_sensitive:
            a, b = a.casefold(), b.casefold()
        if c.operator == 1:
            n = c.param or 0
            return a[:n] == b[:n] and len(a) >= n
        if c.operator == 2:
            n = c.param or 0
            return a[-n:] == b[-n:] and len(a) >= n
        if c.operator == 4:
            return a.rstrip("Z")[:19] == b.rstrip("Z")[:19]
        return a == b
    return mine == theirs


async def resolve_rule_matches(
    rule: DuplicateRule,
    entity: EntityMeta,
    match: MatchSpec,
    bindings: list[Binding],
    records: list[Record],
    pending: dict[int, tuple[Any, ...]],
    query: QueryFn,
) -> tuple[list[Record], list[RowIssue], list[RowIssue], int]:
    """Find each pending row's existing records; returns kept, invalid, skipped rows and the
    number of lookup requests."""
    by_attr = {b.name: b for b in bindings}
    base = rule.base_attributes
    pk = entity.primary_id_attribute.lower()
    attrs = {c.matching: entity.attributes[c.matching] for c in rule.conditions}
    cols = [_col(a) for a in attrs.values()]
    filters: dict[int, str | None] = {}
    for row, values in pending.items():
        by_name = dict(zip(base, values, strict=True))
        parts = [_clause(c, attrs[c.matching], by_name.get(c.base)) for c in rule.conditions]
        filters[row] = (
            None if any(p is None for p in parts) else " and ".join(f"({p})" for p in parts)
        )
    unique = list(dict.fromkeys(f for f in filters.values() if f))
    found: list[dict[str, Any]] = []
    requests = 0
    for start in range(0, len(unique), RULE_CHUNK):
        chunk = unique[start : start + RULE_CHUNK]
        flt = " or ".join(f"({f})" for f in chunk)
        if rule.exclude_inactive and entity.attribute("statecode") is not None:
            flt = f"statecode eq 0 and ({flt})"
        params = {"$select": ",".join(dict.fromkeys([pk, *cols])), "$filter": flt}
        found += await query(entity.entity_set_name, params)
        requests += 1
    kept: list[Record] = []
    invalid: list[RowIssue] = []
    skipped: list[RowIssue] = []
    match_bindings = [by_attr[a] for a in base if a in by_attr]
    for rec in records:
        values = pending.get(rec.row)
        if values is None:
            kept.append(rec)
            continue
        ids: list[str] = []
        if filters.get(rec.row):
            by_name = dict(zip(base, values, strict=True))
            for r in found:
                if all(
                    _same(rule, c, by_name.get(c.base), r.get(_col(attrs[c.matching])))
                    for c in rule.conditions
                ):
                    ids.append(str(r.get(pk)).lower())
        apply_matches(rec, list(dict.fromkeys(ids)), match, match_bindings, kept, invalid, skipped)
    return kept, invalid, skipped, requests
