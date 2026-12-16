"""Local planner: golden plans in tests/sql/golden_local/*.yaml plus planner unit tests.

Each case holds `sql`, the expected `scans` (table, aggregate flag, columns, FetchXML), the
`local` step as T-SQL and the output `columns`. Optional: `server_aggregates`, `warnings`.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fetchxml_compare import canonical, pretty

from d365tool.sql import (
    BindError,
    UnsupportedSqlError,
    describe,
    explain,
    translate,
)
from d365tool.sql.localdb import connect, create_table, to_sqlite

GOLDEN = Path(__file__).parent / "golden_local"
CASES = sorted(GOLDEN.glob("*.yaml"))


def test_local_golden_suite_is_large_enough():
    assert len(CASES) >= 30


@pytest.mark.parametrize("path", CASES, ids=[p.stem for p in CASES])
def test_local_golden(path: Path, metadata):
    case = yaml.safe_load(path.read_text(encoding="utf-8"))
    q = translate(
        case["sql"],
        metadata,
        allow_local=True,
        server_aggregates=case.get("server_aggregates", True),
    )
    lr = q.local_remainder
    assert lr is not None
    assert q.backend == ("fetchxml+sqlite" if case["scans"] else "sqlite")
    assert len(lr.scans) == len(case["scans"])
    for scan, want in zip(lr.scans, case["scans"], strict=True):
        assert scan.table == want["table"]
        assert scan.aggregate == want["aggregate"]
        assert scan.columns == want["columns"]
        if canonical(scan.query.fetchxml) != canonical(want["fetchxml"]):
            pytest.fail(
                f"FetchXML mismatch for {scan.table}\n--- expected\n{pretty(want['fetchxml'])}"
                f"\n--- actual\n{pretty(scan.query.fetchxml)}"
            )
    assert lr.tsql == case["local"]
    assert [c.name for c in q.columns] == case["columns"]
    for fragment in case.get("warnings") or []:
        assert any(fragment in w for w in q.warnings), q.warnings
    if "warnings" not in case:
        assert not q.warnings, q.warnings


def test_strict_translate_still_refuses_local_work(metadata):
    with pytest.raises(UnsupportedSqlError, match="HAVING"):
        translate("SELECT statecode FROM contact GROUP BY statecode HAVING COUNT(*) > 1", metadata)


def test_server_only_query_has_no_remainder(metadata):
    q = translate("SELECT fullname FROM contact WHERE statecode = 0", metadata, allow_local=True)
    assert q.local_remainder is None and q.backend == "fetchxml"


def test_constant_select_reads_no_table(metadata):
    q = translate("SELECT 1 + 2 AS three", metadata, allow_local=True)
    assert q.backend == "sqlite" and q.local_remainder and not q.local_remainder.scans


def test_output_names_keep_user_case_and_name_expressions(metadata):
    q = translate(
        "SELECT UPPER(fullname) AS FullUpper, LEN(lastname), COUNT(*) OVER () FROM contact",
        metadata,
        allow_local=True,
    )
    assert [c.name for c in q.columns] == ["FullUpper", "col2", "col3"]


def test_aggregate_fallback_names_match_server_names(metadata):
    server = translate(
        "SELECT statecode, COUNT(*), SUM(numberofchildren) FROM contact GROUP BY statecode",
        metadata,
    )
    local = translate(
        "SELECT statecode, COUNT(*), SUM(numberofchildren) FROM contact GROUP BY statecode",
        metadata,
        server_aggregates=False,
    )
    assert [c.name for c in server.columns] == [c.name for c in local.columns]


def test_entity_set_names_and_aliases(metadata):
    q = translate(
        "SELECT contacts.fullname FROM contacts WHERE UPPER(contacts.lastname) = 'X'",
        metadata,
        allow_local=True,
    )
    assert q.local_remainder and q.local_remainder.scans[0].query.entity == "contact"
    assert any("entity set name" in w for w in q.warnings)


@pytest.mark.parametrize(
    ("sql", "error", "message"),
    [
        ("SELECT UPPER(fulname) FROM contact", BindError, "Did you mean: fullname"),
        ("SELECT UPPER(name) FROM nosuch", BindError, "Unknown table 'nosuch'"),
        (
            "SELECT fullname FROM contact WHERE statecode = 'Bogus' OR UPPER(lastname) = 'X'",
            BindError,
            "Unknown label 'Bogus'",
        ),
        ("SELECT NOSUCHFUNC(fullname) FROM contact", UnsupportedSqlError, "SQLite"),
        ("DELETE FROM contact WHERE lastname = 'x'", UnsupportedSqlError, "Only SELECT"),
    ],
)
def test_local_errors(sql, error, message, metadata):
    with pytest.raises(error, match=message):
        translate(sql, metadata, allow_local=True)


def test_explain_shows_backend_scans_and_local_step(metadata):
    text = explain(
        "SELECT statecode, COUNT(*) AS n FROM contact GROUP BY statecode HAVING COUNT(*) > 1",
        metadata,
    )
    assert "Back end: FetchXML scans + local SQLite" in text
    assert "Local because: HAVING" in text
    assert "-- aggregate scan __t1" in text and 'aggregate="true"' in text
    assert "Local:" in text and 'WHERE "__s1"."a0" > 1' in text
    assert "Back end: FetchXML (the server" in explain("SELECT fullname FROM contact", metadata)
    text = explain(
        "SELECT statecode, COUNT(*) FROM contact GROUP BY statecode",
        metadata,
        server_aggregates=False,
    )
    assert "aggregates are evaluated locally" in text and "GROUP BY" in text


def test_describe_constant_query(metadata):
    text = describe(translate("SELECT GETDATE() AS now", metadata, allow_local=True))
    assert "local SQLite (no table is read)" in text and "(none)" in text


def _run(sql_text: str, tables: dict[str, tuple[list[str], list[tuple]]]) -> list[tuple]:
    con = connect()
    for name, (cols, rows) in tables.items():
        create_table(con, name, cols)
        con.executemany(f'INSERT INTO "{name}" VALUES ({",".join("?" * len(cols))})', rows)
    return con.execute(sql_text).fetchall()


def test_local_sql_runs_with_tsql_semantics(metadata):
    q = translate(
        "SELECT fullname, LEN(lastname) AS n, LEFT(lastname, 2) AS l2, "
        "CHARINDEX('O', lastname) AS pos, 'x' + lastname AS px, "
        "DATEADD(month, 1, createdon) AS next_month, YEAR(createdon) AS y "
        "FROM contact ORDER BY fullname",
        metadata,
        allow_local=True,
    )
    lr = q.local_remainder
    assert lr is not None
    rows = [
        ("Ada", "contoso  ", "2024-01-31T10:00:00Z"),
        ("Bob", "Fabrikam", "2024-02-01T00:00:00Z"),
    ]
    scan = lr.scans[0]
    order = [scan.columns.index(c) for c in ("fullname", "lastname", "createdon")]
    data = [tuple(r[order.index(i)] for i in range(len(order))) for r in rows]
    out = _run(lr.sql, {scan.table: (scan.columns, data)})
    assert out == [
        ("Ada", 7, "co", 2, "xcontoso  ", "2024-02-29T10:00:00Z", 2024),
        ("Bob", 8, "Fa", 0, "xFabrikam", "2024-03-01T00:00:00Z", 2024),
    ]


def test_to_sqlite_maps_functions():
    import sqlglot

    tree = sqlglot.parse_one(
        "SELECT DATEDIFF(day, a, b), DATEPART(weekday, a), FLOOR(x), CEILING(x), "
        "CONCAT(a, NULL), CAST(a AS DATE), GETDATE()",
        read="tsql",
    )
    text = to_sqlite(tree)
    for name in ("T_DATEDIFF", "T_DATEPART", "T_FLOOR", "T_CEILING", "T_CONCAT", "T_DATE", "T_NOW"):
        assert name in text, text
