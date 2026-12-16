"""Text lookups: find lookup GUIDs by matching attributes of the target entity.

Values are fetched in batches (one `In` query per chunk for a single attribute, OR-ed
conditions for several) and kept in a cache that can be shared by every destination of
a run. Dataverse compares text case- and accent-insensitively (the default collation), so
the query casts a wide net and the case / diacritic options are applied locally.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from d365tool.metadata.models import AttributeMeta, MetadataProvider
from d365tool.write.coerce import CoercionError, coerce, is_empty, odata_literal
from d365tool.write.spec import TextLookup

IN_CHUNK = 100
OR_CHUNK = 20
QueryFn = Callable[[str, dict[str, Any]], Awaitable[list[dict[str, Any]]]]
# ("id", guid) | ("null", None) | ("skip", message) | ("error", (code, message))
Result = tuple[str, Any]


def strip_diacritics(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def _loose(v: Any) -> Any:
    if isinstance(v, str):
        return strip_diacritics(v).casefold()
    return v


def _same(a: Any, b: Any, lk: TextLookup) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        if not lk.case_sensitive:
            a, b = a.casefold(), b.casefold()
        if lk.ignore_diacritics:
            a, b = strip_diacritics(a), strip_diacritics(b)
        return a == b
    if a is None or b is None:
        return a is None and b is None
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a).lower() == str(b).lower()


@dataclass
class _Table:
    # loose key -> [(values as returned, id)]
    rows: dict[tuple[Any, ...], list[tuple[tuple[Any, ...], str]]] = field(default_factory=dict)
    fetched: set[tuple[Any, ...]] = field(default_factory=set)


@dataclass
class LookupCache:
    """Per-run cache of looked-up values, keyed by (entity, attributes)."""

    tables: dict[tuple[str, tuple[str, ...]], _Table] = field(default_factory=dict)
    requests: int = 0

    def table(self, entity: str, by: list[str]) -> _Table:
        return self.tables.setdefault((entity, tuple(by)), _Table())


def _column(a: AttributeMeta) -> str:
    return f"_{a.logical_name}_value" if a.is_lookup else a.logical_name


def _filter(attrs: list[AttributeMeta], cols: list[str], keys: list[tuple[Any, ...]]) -> str:
    if len(attrs) == 1 and all(k[0] is not None for k in keys):
        vals = ",".join("'" + str(k[0]).replace("'", "''") + "'" for k in keys)
        return f"Microsoft.Dynamics.CRM.In(PropertyName='{cols[0]}',PropertyValues=[{vals}])"
    clauses = []
    for key in keys:
        parts = [
            f"{c} eq null" if v is None else f"{c} eq {odata_literal(a, v)}"
            for a, c, v in zip(attrs, cols, key, strict=True)
        ]
        clauses.append("(" + " and ".join(parts) + ")")
    return " or ".join(clauses)


async def resolve_lookup(
    lk: TextLookup,
    rows: list[dict[str, Any]],
    metadata: MetadataProvider,
    query: QueryFn | None,
    cache: LookupCache,
) -> dict[int, Result]:
    """Result per 1-based row; rows whose value columns are all empty are left out."""
    target = metadata.get_entity(lk.entity)
    attrs = [target.attributes[a] for a in lk.by]
    cols = [_column(a) for a in attrs]
    pk = target.primary_id_attribute.lower()
    wanted: dict[int, tuple[Any, ...]] = {}
    out: dict[int, Result] = {}
    for i, r in enumerate(rows, start=1):
        raws = [r.get(c) for c in lk.columns]
        if all(is_empty(v) for v in raws):
            continue
        try:
            wanted[i] = tuple(
                None if is_empty(v) else coerce(a, v) for a, v in zip(attrs, raws, strict=True)
            )
        except CoercionError as e:
            out[i] = ("error", ("LOOKUP_INVALID", e.message))
    table = cache.table(lk.entity, lk.by)
    todo: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    for key in wanted.values():
        loose = tuple(_loose(v) for v in key)
        if loose not in table.fetched:
            todo.setdefault(loose, key)
    if todo and query is None:
        raise ValueError("Text lookups need a connection to query Dataverse")
    keys = list(todo.values())
    chunk = IN_CHUNK if len(attrs) == 1 else OR_CHUNK
    for start in range(0, len(keys), chunk):
        part = keys[start : start + chunk]
        params = {
            "$select": ",".join(dict.fromkeys([pk, *cols])),
            "$filter": _filter(attrs, cols, part),
        }
        assert query is not None
        cache.requests += 1
        for rec in await query(target.entity_set_name, params):
            vals = tuple(rec.get(c) for c in cols)
            table.rows.setdefault(tuple(_loose(v) for v in vals), []).append(
                (vals, str(rec.get(pk)).lower())
            )
    table.fetched.update(todo)
    label = f"{lk.entity} by {', '.join(lk.by)}"
    for i, key in wanted.items():
        cands = table.rows.get(tuple(_loose(v) for v in key), [])
        ids = list(
            dict.fromkeys(
                rid
                for vals, rid in cands
                if all(_same(a, b, lk) for a, b in zip(key, vals, strict=True))
            )
        )
        shown = ", ".join("" if v is None else str(v) for v in key)
        if not ids:
            if lk.on_missing == "null":
                out[i] = ("null", None)
            elif lk.on_missing == "skip_row":
                out[i] = ("skip", f"no {label} = {shown}")
            else:
                out[i] = ("error", ("LOOKUP_NOT_FOUND", f"no {label} = {shown}"))
        elif len(ids) > 1 and lk.on_multiple != "first":
            msg = f"{len(ids)} records of {label} = {shown}"
            out[i] = (
                ("skip", msg)
                if lk.on_multiple == "skip_row"
                else (
                    "error",
                    ("LOOKUP_AMBIGUOUS", msg),
                )
            )
        else:
            out[i] = ("id", ids[0])
    return out
