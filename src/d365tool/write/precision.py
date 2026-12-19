"""Number precision: the decimal places a Dataverse number column keeps.

Dataverse accepts a value with more decimals than its column keeps and rounds it without a
word (2.226 in a money column with 2 decimals is stored as 2.23), so the values a write
sends are checked against the columns before anything is sent.

`field_decimals` resolves a column's decimal places: Decimal and Double columns keep their
own `precision`; Money columns follow `precision_source`: 0 the column's own precision, 1
the organization's pricing decimal precision, 2 the record currency's precision (the
organization's currency decimal precision stands for it). Anything not known is None and
the column isn't checked: nothing is guessed.

`scan` lists the values of a planned chunk with more decimals than their column keeps, with
the value as it is stored (rounded half up); `apply` keeps that list in the chunk's plan
data (`PRECISION_KEY`) and, with `round`, sets the rounded values in the records. The change
file and the review show the stored value (`stored_values`); the read-back after a real run
(`write.readback`) uses the same list to tell the rounding the job allowed from a value
stored differently than sent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal

from d365tool.metadata.models import AttributeMeta, EntityMeta

PRECISION_KEY = "precision"
Mode = Literal["stop", "warn", "round"]
DECIMAL_TYPES = frozenset({"Money", "Decimal", "Double"})
EXAMPLES = 3


@dataclass(frozen=True)
class OrgPrecision:
    """The organization's pricing and currency decimal precision (None: not known)."""

    pricing: int | None = None
    currency: int | None = None


async def read_org_precision(client: Any) -> OrgPrecision:
    """The organization's settings; not known when they can't be read."""
    try:
        data = await client.get(
            "organizations", {"$select": "pricingdecimalprecision,currencydecimalprecision"}
        )
    except Exception:  # noqa: BLE001 - not known: the columns that need it aren't checked
        return OrgPrecision()
    row = (data.get("value") or [{}])[0] if isinstance(data, dict) else {}
    return OrgPrecision(
        pricing=_int(row.get("pricingdecimalprecision")),
        currency=_int(row.get("currencydecimalprecision")),
    )


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def needs_org(attr: AttributeMeta) -> bool:
    return attr.attribute_type == "Money" and attr.precision_source in (1, 2)


def field_decimals(attr: AttributeMeta, org: OrgPrecision | None = None) -> int | None:
    """The decimal places a number column keeps, or None when not known."""
    if attr.attribute_type not in DECIMAL_TYPES:
        return None
    if attr.attribute_type != "Money":
        return attr.precision
    org = org or OrgPrecision()
    return {0: attr.precision, 1: org.pricing, 2: org.currency}.get(
        attr.precision_source if attr.precision_source is not None else -1
    )


def _dec(v: Any) -> Decimal | None:
    if isinstance(v, bool) or not isinstance(v, int | float | str | Decimal):
        return None
    try:
        d = Decimal(str(v).strip())
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def places(v: Any) -> int:
    """Decimal places a value carries (2.50 carries 1)."""
    d = _dec(v)
    if d is None:
        return 0
    exp = d.normalize().as_tuple().exponent
    return -exp if isinstance(exp, int) and exp < 0 else 0


def stored(v: Any, decimals: int) -> int | float:
    """A value as a column with `decimals` places keeps it (rounded half up)."""
    d = _dec(v)
    if d is None:
        raise ValueError(f"not a number: {v!r}")
    q = d.quantize(Decimal(1).scaleb(-decimals), ROUND_HALF_UP)
    return int(q) if decimals == 0 else float(q)


def same_number(a: Any, b: Any) -> bool:
    """Whether two numbers are equal exactly (2.226 is not 2.23; 100 is 100.0)."""
    da, db = _dec(a), _dec(b)
    return da is not None and db is not None and da == db


def text(v: Any) -> str:
    """A number as the messages show it (no float noise: 2.23, not 2.2300000001)."""
    d = _dec(v)
    if d is None:
        return str(v)
    return format(d.normalize(), "f") if d == d.to_integral_value() else str(v)


def column_decimals(
    entity: EntityMeta, attributes: list[str], org: OrgPrecision | None = None
) -> tuple[dict[str, int], list[str]]:
    """(column -> decimal places, number columns whose places aren't known) of the columns
    a destination writes."""
    known: dict[str, int] = {}
    unknown: list[str] = []
    for name in dict.fromkeys(a.lower() for a in attributes):
        a = entity.attribute(name)
        if a is None or a.attribute_type not in DECIMAL_TYPES:
            continue
        n = field_decimals(a, org)
        if n is None:
            unknown.append(a.logical_name)
        else:
            known[a.logical_name] = n
    return known, unknown


@dataclass
class Finding:
    """The values of one column with more decimals than it keeps."""

    attribute: str
    decimals: int
    rows: int = 0
    examples: list[tuple[Any, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "field": self.attribute,
            "decimals": self.decimals,
            "rows": self.rows,
            "examples": [[text(g), text(s)] for g, s in self.examples],
        }


def scan(records: list[dict[str, Any]], decimals: dict[str, int]) -> list[list[Any]]:
    """[row, column, value sent, value stored] for each value of these planned records with
    more decimals than its column keeps."""
    out: list[list[Any]] = []
    if not decimals:
        return out
    for rec in records:
        body = rec.get("body") or {}
        for k, v in body.items():
            n = decimals.get(k.lower())
            if n is None or v is None or isinstance(v, bool) or places(v) <= n:
                continue
            out.append([int(rec["row"]), k, v, stored(v, n)])
    return out


def apply(data: dict[str, Any], found: list[list[Any]], mode: Mode) -> None:
    """Keep what `scan` found in a chunk's plan data; `round` also sets the stored values in
    the records (an entry kept from an earlier pass stays)."""
    kept = {
        (int(r), str(c)): [int(r), c, g, s, m] for r, c, g, s, m in data.get(PRECISION_KEY) or []
    }
    for r, c, g, s in found:
        if (int(r), str(c)) not in kept:
            kept[(int(r), str(c))] = [int(r), c, g, s, mode]
    data[PRECISION_KEY] = sorted(kept.values(), key=lambda e: (e[0], str(e[1])))
    if mode != "round":
        return
    rounded = {(int(r), str(c)): s for r, c, _, s in found}
    for rec in data["records"]:
        body = rec.get("body") or {}
        for k in list(body):
            v = rounded.get((int(rec["row"]), k))
            if v is not None:
                body[k] = v


def stored_values(data: dict[str, Any]) -> dict[int, dict[str, tuple[Any, Any, str]]]:
    """Input row -> column -> (value given, value stored, mode) from a chunk's plan data."""
    out: dict[int, dict[str, tuple[Any, Any, str]]] = {}
    for r, c, g, s, m in data.get(PRECISION_KEY) or []:
        out.setdefault(int(r), {})[str(c)] = (g, s, str(m))
    return out


def note(column: str, given: Any, kept: Any, mode: str) -> str:
    """A change-file note for one value."""
    if mode == "round":
        return f"{column} rounded from {text(given)} to {text(kept)}"
    return f"{column} {text(given)} is stored as {text(kept)}"


def tally(findings: dict[str, Finding], found: list[list[Any]], decimals: dict[str, int]) -> None:
    for _, c, g, s in found:
        key = str(c).lower()
        f = findings.setdefault(key, Finding(attribute=str(c), decimals=decimals[key]))
        f.rows += 1
        if len(f.examples) < EXAMPLES:
            f.examples.append((g, s))


def _head(f: Finding) -> str:
    places_ = "decimal" if f.decimals == 1 else "decimals"
    rows = "1 row has" if f.rows == 1 else f"{f.rows:,} rows have"
    return f"{f.attribute} keeps {f.decimals} {places_} in this environment; {rows} more"


def stop_message(findings: list[Finding]) -> str:
    parts = []
    for f in findings:
        g, s = f.examples[0]
        parts.append(f"{_head(f)} ({text(g)} would be stored as {text(s)})")
    return (
        "; ".join(parts) + ". Round the values in the job, or change the field's precision in "
        "Dynamics (options: precision: round rounds them before writing, precision: warn "
        "writes them as they are)."
    )


def warn_message(f: Finding) -> str:
    g, s = f.examples[0]
    return (
        f"{_head(f)}, written as they are: Dynamics stores them rounded ({text(g)} is "
        f"stored as {text(s)}; options: precision: warn)"
    )


def round_message(f: Finding) -> str:
    g, s = f.examples[0]
    places_ = "decimal" if f.decimals == 1 else "decimals"
    return (
        f"{_head(f)}: rounded half up to {f.decimals} {places_} before writing ({text(g)} "
        f"is written as {text(s)}; options: precision: round)"
    )
