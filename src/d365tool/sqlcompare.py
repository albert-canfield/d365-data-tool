"""Live check of the SQL translator: run read-only queries through FetchXML (the translator,
plus the local SQLite step) and through the Dataverse TDS (SQL) endpoint, and compare.

Only SELECT statements are accepted; nothing is ever written. A query the TDS endpoint
can't run, or one reading a table the environment doesn't have, is skipped. Rows are
compared after normalising types (GUID case, date/time and number forms), in order when the
query has an ORDER BY and as a multiset otherwise.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlglot import exp

from d365tool.auth import build_token_provider
from d365tool.config import Profile
from d365tool.metadata.models import UnknownEntityError
from d365tool.query_runner import (
    QueryResult,
    TdsUnavailableError,
    parse_sql,
    run_query,
    run_tds,
)
from d365tool.sql import SqlTranslationError, UnsupportedSqlError

DEFAULT_MAX_ROWS = 10_000
SHOWN_DIFFERENCES = 5

# Read-only queries on tables most environments have (others are skipped where missing).
# TOP is always paired with an ORDER BY on a unique column, so both sides read the same rows.
GOLDEN_QUERIES: list[tuple[str, str]] = [
    (
        "account_columns",
        "SELECT TOP 200 accountid, name, accountnumber, revenue, createdon FROM account "
        "ORDER BY accountid",
    ),
    (
        "account_choices",
        "SELECT TOP 200 accountid, statecode, statuscode, industrycode, creditonhold "
        "FROM account ORDER BY accountid",
    ),
    (
        "account_name_columns",
        "SELECT TOP 200 accountid, statecodename, industrycodename, owneridname, "
        "primarycontactidname FROM account ORDER BY accountid",
    ),
    ("account_count_active", "SELECT COUNT(*) AS n FROM account WHERE statecode = 0"),
    ("account_group_by_state", "SELECT statecode, COUNT(*) AS n FROM account GROUP BY statecode"),
    (
        "account_order_by_choice",
        "SELECT TOP 100 accountid, industrycode FROM account ORDER BY industrycode, accountid",
    ),
    (
        "account_order_by_choice_label",
        "SELECT TOP 100 accountid, industrycodename FROM account "
        "ORDER BY industrycodename, accountid",
    ),
    (
        "account_distinct_city",
        "SELECT DISTINCT address1_city FROM account WHERE address1_city IS NOT NULL",
    ),
    (
        "contact_like",
        "SELECT TOP 200 contactid, fullname FROM contact WHERE fullname LIKE 'A%' "
        "ORDER BY contactid",
    ),
    (
        "contact_is_null",
        "SELECT TOP 200 contactid FROM contact WHERE emailaddress1 IS NULL ORDER BY contactid",
    ),
    ("contact_ne_nullable", "SELECT COUNT(*) AS n FROM contact WHERE gendercode <> 1"),
    (
        "contact_not_in",
        "SELECT COUNT(*) AS n FROM contact WHERE preferredcontactmethodcode NOT IN (1, 2)",
    ),
    (
        "contact_between_dates",
        "SELECT COUNT(*) AS n FROM contact WHERE createdon BETWEEN '2020-01-01' AND '2030-12-31'",
    ),
    (
        "contact_join_account",
        "SELECT TOP 200 c.contactid, c.fullname, a.name FROM contact c "
        "JOIN account a ON c.parentcustomerid = a.accountid ORDER BY c.contactid",
    ),
    (
        "contact_left_join_account",
        "SELECT TOP 200 c.contactid, a.name, a.statecodename FROM contact c "
        "LEFT JOIN account a ON c.parentcustomerid = a.accountid ORDER BY c.contactid",
    ),
    (
        "contact_upper_local",
        "SELECT TOP 200 contactid, UPPER(lastname) AS last_upper FROM contact "
        "WHERE lastname IS NOT NULL ORDER BY contactid",
    ),
    (
        "account_in_subquery",
        "SELECT TOP 50 accountid, name FROM account WHERE accountid IN "
        "(SELECT TOP 500 parentcustomerid FROM contact ORDER BY contactid) ORDER BY accountid",
    ),
    (
        "systemuser_columns",
        "SELECT TOP 200 systemuserid, fullname, isdisabled, businessunitidname FROM systemuser "
        "ORDER BY systemuserid",
    ),
    (
        "systemuser_aggregates",
        "SELECT MIN(createdon) AS first_created, MAX(createdon) AS last_created, "
        "COUNT(*) AS n FROM systemuser",
    ),
    (
        "inactive_union",
        "SELECT name AS label FROM account WHERE statecode = 1 "
        "UNION SELECT fullname FROM systemuser WHERE isdisabled = 1",
    ),
    (
        "incident_name_columns",
        "SELECT TOP 100 incidentid, title, prioritycodename, customeridname FROM incident "
        "ORDER BY incidentid",
    ),
    (
        "lead_group_by_source",
        "SELECT leadsourcecode, COUNT(*) AS n FROM lead GROUP BY leadsourcecode",
    ),
]

Runner = Callable[[str], Awaitable[QueryResult]]


@dataclass
class Comparison:
    name: str
    sql: str
    status: str  # same | different | skipped | failed
    fetch_rows: int | None = None
    tds_rows: int | None = None
    ordered: bool = False
    detail: str = ""
    differences: list[str] = field(default_factory=list)


def is_ordered(sql: str) -> bool:
    """Whether the statement's result order is defined (an ORDER BY on the outer query)."""
    tree = parse_sql(sql)
    return isinstance(tree, exp.Query) and tree.args.get("order") is not None


def require_select(sql: str) -> None:
    tree = parse_sql(sql)
    if not isinstance(tree, exp.Query) or tree.find(exp.Into):
        raise UnsupportedSqlError("Only SELECT statements can be compared (nothing is written)")


def normalize(value: Any) -> Any:
    """A value from either side in a comparable form."""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int | float | Decimal):
        number = float(value)
        return int(number) if number.is_integer() else round(number, 6)
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC).replace(tzinfo=None)
        return value.replace(microsecond=0).isoformat(sep=" ")
    if isinstance(value, date):
        return f"{value.isoformat()} 00:00:00"
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        if len(text) in (36, 38):
            try:
                return str(uuid.UUID(text))
            except ValueError:
                pass
        if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return value
            return normalize(parsed)
        return value
    return str(value)


def _row(values: list[Any]) -> tuple[Any, ...]:
    return tuple(normalize(v) for v in values)


def _text(row: tuple[Any, ...]) -> str:
    return "(" + ", ".join("NULL" if v is None else repr(v) for v in row) + ")"


def compare_results(fetch: QueryResult, tds: QueryResult, ordered: bool) -> list[str]:
    """Readable differences between the two results (none: they match)."""
    out: list[str] = []
    fh = [h.lower() for h in fetch.header]
    th = [h.lower() for h in tds.header]
    if len(fh) != len(th):
        return [f"columns differ: FetchXML {fetch.header} vs TDS {tds.header}"]
    if fh != th:
        out.append(f"column names differ (compared by position): {fetch.header} vs {tds.header}")
    if fetch.truncated or tds.truncated:
        out.append("a side hit the row cap; raise --max-rows to compare every row")
    left = [_row(r) for r in fetch.rows]
    right = [_row(r) for r in tds.rows]
    if len(left) != len(right):
        out.append(f"row count: FetchXML {len(left):,} vs TDS {len(right):,}")
    if ordered:
        shown = 0
        for i, (a, b) in enumerate(zip(left, right, strict=False)):
            if a != b:
                if shown < SHOWN_DIFFERENCES:
                    out.append(f"row {i + 1}: FetchXML {_text(a)} vs TDS {_text(b)}")
                shown += 1
        if shown > SHOWN_DIFFERENCES:
            out.append(f"... {shown - SHOWN_DIFFERENCES} more rows differ")
        return out
    only_fetch = Counter(left) - Counter(right)
    only_tds = Counter(right) - Counter(left)
    for label, extra in (("only in FetchXML", only_fetch), ("only in TDS", only_tds)):
        rows = sorted(extra.elements(), key=repr)
        out += [f"{label}: {_text(r)}" for r in rows[:SHOWN_DIFFERENCES]]
        if len(rows) > SHOWN_DIFFERENCES:
            out.append(f"... {len(rows) - SHOWN_DIFFERENCES} more {label}")
    return out


async def compare_query(name: str, sql: str, fetch: Runner, tds: Runner) -> Comparison:
    """Run one SELECT both ways and compare; never raises for a single query's problems
    (except a missing TDS driver, which stops the whole run)."""
    try:
        require_select(sql)
        ordered = is_ordered(sql)
    except SqlTranslationError as e:
        return Comparison(name, sql, "failed", detail=str(e))
    result = Comparison(name, sql, "same", ordered=ordered)
    try:
        left = await fetch(sql)
    except UnknownEntityError as e:
        result.status, result.detail = "skipped", str(e.args[0] if e.args else e)
        return result
    except Exception as e:  # noqa: BLE001 - reported per query
        result.status, result.detail = "failed", f"FetchXML: {e}"
        return result
    result.fetch_rows = len(left.rows)
    try:
        right = await tds(sql)
    except TdsUnavailableError:
        raise
    except SqlTranslationError as e:
        result.status, result.detail = "skipped", str(e)
        return result
    except Exception as e:  # noqa: BLE001 - reported per query
        result.status, result.detail = "skipped", f"TDS endpoint: {e}"
        return result
    result.tds_rows = len(right.rows)
    result.differences = compare_results(left, right, ordered)
    if any(not d.startswith("column names differ") for d in result.differences):
        result.status = "different"
    if left.warnings:
        result.detail = "; ".join(left.warnings)
    return result


async def compare_tds(
    profile_name: str,
    profile: Profile,
    queries: list[tuple[str, str]],
    *,
    max_rows: int | None = DEFAULT_MAX_ROWS,
    client_factory: Any = None,
    token_provider: Any = None,
    on_result: Callable[[Comparison], None] | None = None,
) -> list[Comparison]:
    """Compare each (name, SELECT) through FetchXML and through the TDS endpoint."""

    async def fetch(sql: str) -> QueryResult:
        return await run_query(
            profile_name, profile, sql, max_rows=max_rows, client_factory=client_factory
        )

    tokens = token_provider or build_token_provider(profile)

    async def tds(sql: str) -> QueryResult:
        return await run_tds(profile, sql, max_rows=max_rows, token_provider=tokens)

    out = []
    try:
        for name, sql in queries:
            res = await compare_query(name, sql, fetch, tds)
            out.append(res)
            if on_result is not None:
                on_result(res)
    finally:
        close = getattr(tokens, "close", None) if token_provider is None else None
        if close is not None:
            await close()
    return out
