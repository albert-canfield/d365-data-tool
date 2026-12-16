from __future__ import annotations

import sqlite3

import pytest

from d365tool.importers.ssis.expressions import Untranslatable, translate
from d365tool.jobs.sqlfuncs import register

KINDS = {"qty": "num", "price": "num", "name": "str", "code": "str", "flag": "bool", "id": "guid"}


def resolve(ref: str, by_lineage: bool) -> tuple[str, str]:
    name = ref.rsplit("[", 1)[-1].rstrip("]") if by_lineage else ref
    if name not in KINDS:
        raise Untranslatable(f"unknown column {name}")
    return f'"{name}"', KINDS[name]


def sql(expr: str) -> str:
    return translate(expr, resolve)[0]


def evaluate(expr: str, **row: object) -> object:
    con = sqlite3.connect(":memory:")
    register(con)
    cols = {**dict.fromkeys(KINDS), **row}
    con.execute("CREATE TABLE t (" + ", ".join(f'"{c}"' for c in cols) + ")")
    con.execute("INSERT INTO t VALUES (" + ", ".join("?" for _ in cols) + ")", list(cols.values()))
    con.execute("CREATE TABLE p (vBatch)")
    return con.execute(f"SELECT {sql(expr)} FROM t", {"vBatch": "B1"}).fetchone()[0]


def test_literals_and_columns():
    assert sql('"it\'s"') == "'it''s'"
    assert sql("933680002") == "933680002"
    assert sql("TRUE") == "1"
    assert sql("[qty]") == '"qty"'
    assert sql("#{Package\\F\\C.Outputs[O].Columns[qty]}") == '"qty"'


def test_string_plus_becomes_concatenation():
    assert sql('"retail-" + [code]') == "'retail-' || \"code\""
    assert sql("[qty] + 1") == '"qty" + 1'
    assert evaluate('"a-" + [code]', code="x") == "a-x"


def test_plus_between_unknown_types_is_refused():
    with pytest.raises(Untranslatable):
        translate("@[User::a] + @[User::b]", resolve)


def test_ternary_chain_flattens_into_one_case():
    out = sql('[qty] == 1 ? "one" : ([qty] == 2 ? "two" : "many")')
    assert out.count("CASE") == 1
    assert evaluate('[qty] == 1 ? "one" : ([qty] == 2 ? "two" : "many")', qty=2) == "two"
    assert evaluate('[qty] == 1 ? "one" : ([qty] == 2 ? "two" : "many")', qty=9) == "many"


def test_or_of_equalities_becomes_in_list():
    out = sql('(DT_WSTR,200)[name] == "A" || (DT_WSTR,200)[name] == "B" || [name] == "C"')
    assert out == "\"name\" IN ('A', 'B', 'C')"
    assert evaluate('[name] == "A" || [name] == "B"', name="B") == 1


def test_isnull_and_logic():
    assert sql("ISNULL([code])") == '"code" IS NULL'
    assert sql("[ISNULL]([code])") == '"code" IS NULL'
    expr = 'ISNULL([code]) || TRIM([code]) == ""'
    assert evaluate(expr, code="  ") == 1
    assert evaluate(expr, code=None) == 1
    assert evaluate(expr, code="x") == 0
    assert evaluate("!([qty] > 1) && [qty] != 0", qty=1) == 1


def test_casts_and_rounding():
    assert evaluate("(DT_NUMERIC,18,2)((DT_R8)[qty] * (DT_R8)[price])", qty=2, price=1.255) == 2.51
    assert sql("(DT_R8)0") == "0.0"
    assert sql("(DT_I4)7") == "7"
    assert evaluate("(DT_I4)[price]", price=2.9) == 2
    assert evaluate("(DT_WSTR,10)[qty]", qty=5) == "5"
    assert sql("(DT_DBDATE)GETDATE()") == "date(datetime('now', 'localtime'))"
    assert sql("GetUtcDate()") == "datetime('now')"


def test_price_rule_from_real_package_shape():
    expr = (
        '(DT_NUMERIC,18,2)(((DT_WSTR,200)[name] == "Eggs") '
        "? (DT_R8)(CEILING((DT_R8)[price] * 105.0) / 100.0) : (DT_R8)((DT_R8)[price] + 0.06))"
    )
    assert evaluate(expr, name="Eggs", price=1.21) == 1.28
    assert evaluate(expr, name="Milk", price=1.21) == 1.27


def test_string_functions():
    expr = '"shop-x-" + SUBSTRING([code], FINDSTRING([code], "-", 2) + 1, LEN([code]))'
    assert evaluate(expr, code="og-123-456") == "shop-x-456"
    assert evaluate('REPLACE([code], "-", "")', code="a-b") == "ab"
    assert evaluate("UPPER([code])", code="ab") == "AB"
    assert evaluate("LEFT([code], 2) + RIGHT([code], 1)", code="abcd") == "abd"
    assert evaluate('REPLACENULL([code], "none")', code=None) == "none"
    assert evaluate('TOKEN([code], "|", 2)', code="a|b|c") == "b"
    assert evaluate("ROUND([price], 1)", price=2.25) == 2.3


def test_dates():
    assert evaluate('DATEADD("dd", 2, [code])', code="2026-01-30") == "2026-02-01 00:00:00"
    assert evaluate('DATEDIFF("day", [code], "2026-02-01")', code="2026-01-30") == 2
    assert evaluate('DATEPART("month", [code])', code="2026-03-04") == 3
    assert evaluate("YEAR([code])", code="2026-03-04") == 2026


def test_variables_become_named_parameters():
    assert sql("@[User::vBatch]") == ":vBatch"
    assert evaluate("@[User::vBatch]") == "B1"
    with pytest.raises(Untranslatable):
        translate("@[System::StartTime]", resolve)


def test_null_function_and_guid_text():
    assert sql("NULL(DT_WSTR, 10)") == "NULL"
    assert sql("UPPER((DT_WSTR,36)[id])") == 'upper(CAST("id" AS TEXT))'


@pytest.mark.parametrize(
    "expr",
    ["CODEPOINT([code])", "[qty] ^ 2", "(DT_BYTES,4)[code]", "[missing] + 1", '"open', "[qty] +"],
)
def test_untranslatable(expr):
    with pytest.raises(Untranslatable):
        translate(expr, resolve)
