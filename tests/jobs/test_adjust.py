"""The adjust transform: rules-driven numeric adjustment with decimal-safe rounding."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from d365tool.jobs.adjust import match_key
from d365tool.jobs.models import Step
from d365tool.jobs.sqlfuncs import connect
from d365tool.jobs.steps import StepError, execute_step

LINE_COLS = ["sku", "product_group", "cohort", "old_price"]
LINES = [
    ("101", "Cream", "a", 2.00),  # group rule: +5%
    ("104", "Cream", "a", 2.00),  # SKU override: +6 pence
    ("201", "Soap", "a", 1.175),  # group rule: +0%, rounding half_up
    ("301", "Brush", "a", 9.50),  # no rule
    ("302", "Brush", "b", 3.00),  # cohort b default: set 3.49
    ("401", "Towel", "a", 10.00),  # +20%, capped at 11.50
    ("402", "Towel", "a", None),  # no value
]
RULE_COLS = ["cohort", "product_group", "sku", "increase_type", "increase_value", "rounding"]
RULES = [
    ("", "Cream", "", "percent", "5", "up"),
    ("a", "Cream", "104", "pence", "6", ""),
    ("", "Soap", "", "percent", "0", "half_up"),
    ("b", "", "", "set", "3.49", "none"),
    ("", "Towel", "", "percent", "20", ""),
]


def _con(tables: dict[str, tuple[list[str], list[tuple]]]):
    con = connect()
    for name, (cols, rows) in tables.items():
        con.execute(f'CREATE TABLE "{name}" ({", ".join(cols)})')
        con.executemany(f'INSERT INTO "{name}" VALUES ({", ".join("?" * len(cols))})', rows)
    return con


def _run(con, transform: dict, name: str = "priced") -> list[dict]:
    step = Step.model_validate({"name": name, "transform": transform})
    execute_step(con, step, {}, base_dir=Path("."))
    cur = con.execute(f'SELECT * FROM "{name}"')
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur]


def _adjust(**extra) -> dict:
    t = {
        "type": "adjust",
        "input": "lines",
        "rules": "rules",
        "match": ["cohort", "product_group", "sku"],
        "value": "old_price",
        "output": "new_price",
        "kind_column": "increase_type",
        "amount_column": "increase_value",
        "rounding_column": "rounding",
    }
    return t | extra


def _price_list(lines=LINES, rules=RULES, rule_cols=RULE_COLS):
    return _con({"lines": (LINE_COLS, list(lines)), "rules": (rule_cols, list(rules))})


def test_price_list_by_group_with_sku_overrides():
    rules = [*RULES[:4], ("", "Towel", "", "percent", "20", "")]
    con = _price_list(rules=rules)
    con.execute("ALTER TABLE rules ADD COLUMN max")
    con.execute("UPDATE rules SET max = 11.5 WHERE product_group = 'Towel'")
    rows = {r["sku"]: r for r in _run(con, _adjust(max_column="max"))}
    assert list(rows["101"])[:4] == LINE_COLS
    # 2.00 + 5% rounded up is 2.10, not 2.11.
    assert rows["101"]["new_price"] == 2.1
    assert rows["101"]["adjust_rule"] == "product_group=Cream"
    assert rows["101"]["adjust_change"] == pytest.approx(0.1) and rows["101"]["adjust_note"] is None
    # The SKU rule names three columns, so it wins over the group rule; 6 pence is 0.06.
    assert rows["104"]["new_price"] == 2.06
    assert rows["104"]["adjust_rule"] == "cohort=a, product_group=Cream, sku=104"
    assert rows["201"]["new_price"] == 1.18  # 1.175 half up
    assert rows["301"]["new_price"] == 9.5
    assert rows["301"]["adjust_rule"] is None and rows["301"]["adjust_note"] == "no rule"
    assert rows["301"]["adjust_change"] == 0
    assert rows["302"]["new_price"] == 3.49 and rows["302"]["adjust_rule"] == "cohort=b"
    assert rows["401"]["new_price"] == 11.5 and rows["401"]["adjust_note"] == "capped at max"
    assert rows["402"]["new_price"] is None and rows["402"]["adjust_note"] == "no value"
    # Input order is kept.
    assert [r["sku"] for r in _run(con, _adjust(max_column="max"))] == [x[0] for x in LINES]


def test_wildcards_star_and_all_rows_rule():
    rules = [("*", "*", "*", "add", "1", ""), ("a", "", "", "add", "2", "")]
    rows = {r["sku"]: r for r in _run(_price_list(rules=rules), _adjust())}
    assert rows["302"]["new_price"] == 4.0 and rows["302"]["adjust_rule"] == "all rows"
    assert rows["301"]["new_price"] == 11.5 and rows["301"]["adjust_rule"] == "cohort=a"


def test_add_percent_set_and_none():
    rules = [
        ("", "Cream", "", "add", "0.25", ""),
        ("", "Soap", "", "percent", "-10", ""),
        ("", "Brush", "", "set", "4", ""),
        ("", "Towel", "", "none", "", ""),
    ]
    rows = {r["sku"]: r for r in _run(_price_list(rules=rules), _adjust())}
    assert rows["101"]["new_price"] == 2.25
    assert rows["201"]["new_price"] == 1.06  # 1.0575 half up
    assert rows["301"]["new_price"] == 4.0 and rows["302"]["new_price"] == 4.0
    assert rows["401"]["new_price"] == 10.0 and rows["401"]["adjust_note"] == "no change"
    assert rows["401"]["adjust_change"] == 0
    assert rows["402"]["new_price"] is None and rows["402"]["adjust_note"] == "no change"


def test_units_from_option_and_column():
    rules = [("", "Cream", "", "add", "6", ""), ("", "Soap", "", "add", "6", "")]
    cols = [*RULE_COLS[:5], "unit"]
    con = _price_list(
        rules=[(*r[:5], u) for r, u in zip(rules, ["", "1"], strict=True)], rule_cols=cols
    )
    rows = {
        r["sku"]: r
        for r in _run(con, _adjust(rounding_column=None, unit_column="unit", amount_unit=0.01))
    }
    assert rows["101"]["new_price"] == 2.06  # option: 6 hundredths
    assert rows["201"]["new_price"] == 7.18  # the rule's own unit 1: 1.175 + 6, half up


def test_per_rule_rounding_and_step():
    cols = [*RULE_COLS, "step"]
    rules = [
        ("", "Cream", "", "percent", "3", "down", "0.05"),  # 2.06 -> 2.05
        ("", "Soap", "", "percent", "0", "half_even", "0.01"),  # 1.175 -> 1.18 (even)
        ("", "Brush", "", "percent", "7", "", "0.10"),  # 10.165 -> 10.2 ; 3.21 -> 3.2
        ("", "Towel", "", "percent", "1", "up", "1"),  # 10.1 -> 11
    ]
    con = _price_list(rules=rules, rule_cols=cols)
    rows = {r["sku"]: r for r in _run(con, _adjust(step_column="step"))}
    assert rows["101"]["new_price"] == 2.05
    assert rows["201"]["new_price"] == 1.18
    assert rows["301"]["new_price"] == 10.2 and rows["302"]["new_price"] == 3.2
    assert rows["401"]["new_price"] == 11 and isinstance(rows["401"]["new_price"], int)


def test_default_rounding_and_step_options():
    rules = [("", "Brush", "", "percent", "7", "")]
    rows = {r["sku"]: r for r in _run(_price_list(rules=rules), _adjust(rounding="down", step=0.5))}
    assert rows["301"]["new_price"] == 10.0  # 10.165 down to 0.50s
    assert rows["302"]["new_price"] == 3.0


def test_price_endings_per_rule_and_default():
    cols = [*RULE_COLS, "ending"]
    rules = [
        ("", "Cream", "", "percent", "5", "up", "0.09"),  # 2.10 -> 2.19
        ("", "Brush", "", "percent", "0", "down", "0.99"),  # 9.50 -> 8.99
        ("", "Soap", "", "percent", "0", "", ""),  # default ending 0.05, nearest
    ]
    con = _price_list(rules=rules, rule_cols=cols)
    rows = {r["sku"]: r for r in _run(con, _adjust(ending_column="ending", ending=0.05))}
    assert rows["101"]["new_price"] == 2.19
    assert rows["301"]["new_price"] == 8.99
    assert rows["201"]["new_price"] == 1.15  # 1.175 is nearer 1.15 than 1.25


def test_caps_min_and_max():
    cols = [*RULE_COLS, "min", "max"]
    rules = [
        ("", "Cream", "", "percent", "-50", "", "1.5", ""),
        ("", "Towel", "", "percent", "50", "", "", "12"),
        ("", "Brush", "", "percent", "1", "", "1", "100"),
    ]
    con = _price_list(rules=rules, rule_cols=cols)
    rows = {r["sku"]: r for r in _run(con, _adjust(min_column="min", max_column="max"))}
    assert rows["101"]["new_price"] == 1.5 and rows["101"]["adjust_note"] == "raised to min"
    assert rows["401"]["new_price"] == 12 and rows["401"]["adjust_note"] == "capped at max"
    assert rows["301"]["new_price"] == 9.6 and rows["301"]["adjust_note"] is None


def test_unmatched_rows_can_be_emptied():
    rules = [("", "Cream", "", "percent", "5", "")]
    rows = {r["sku"]: r for r in _run(_price_list(rules=rules), _adjust(keep_unmatched=False))}
    assert rows["301"]["new_price"] is None and rows["301"]["adjust_note"] == "no rule"
    assert rows["101"]["new_price"] == 2.1


def test_specific_first_off_takes_the_first_matching_rule():
    rules = [("", "Cream", "", "percent", "5", ""), ("a", "Cream", "104", "add", "1", "")]
    rows = {r["sku"]: r for r in _run(_price_list(rules=rules), _adjust(specific_first=False))}
    assert rows["104"]["new_price"] == 2.1 and rows["104"]["adjust_rule"] == "product_group=Cream"
    rows = {r["sku"]: r for r in _run(_price_list(rules=rules), _adjust())}
    assert rows["104"]["new_price"] == 3.0


def test_match_mapping_numbers_and_case():
    lines = [(104, "cream", "A", 2.0), ("0104", "Cream", "a", 2.0)]
    rules = [("a", "CREAM", "104.0", "add", "1", "")]
    con = _price_list(lines=lines, rules=[(*r,) for r in rules])
    con.execute("ALTER TABLE rules RENAME COLUMN sku TO item")
    t = _adjust(match={"cohort": "cohort", "product_group": "product_group", "item": "sku"})
    rows = _run(con, t)
    assert rows[0]["new_price"] == 3.0  # 104 is '104.0'; case ignored
    assert rows[1]["adjust_note"] == "no rule"  # '0104' is a code, not the number 104
    rows = _run(con, t | {"ignore_case": False})
    assert rows[0]["adjust_note"] == "no rule"
    assert match_key(104.0, True) == match_key("104", True) == "104"
    assert match_key(" 0104 ", True) == "0104" and match_key("", True) is None


def test_equally_specific_rules_are_an_error_or_the_first_wins():
    rules = [("a", "", "", "add", "1", ""), ("", "Cream", "", "add", "2", "")]
    con = _price_list(rules=rules)
    with pytest.raises(StepError, match=r"rule 1 \(cohort=a\) and rule 2 \(product_group=Cream\)"):
        _run(con, _adjust())
    rows = {r["sku"]: r for r in _run(con, _adjust(on_tie="first"))}
    assert rows["101"]["new_price"] == 3.0


def test_duplicate_rules_are_an_error():
    rules = [("", "Cream", "", "add", "1", ""), (None, "cream", "*", "add", "2", "")]
    with pytest.raises(StepError, match=r"rules 1 and 2 are the same rule \(product_group="):
        _run(_price_list(rules=rules), _adjust())


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        (("", "Cream", "", "bump", "1", ""), "kind 'bump' is not one of add, percent, set, none"),
        (("", "Cream", "", "", "1", ""), "kind is empty"),
        (("", "Cream", "", "add", "lots", ""), "amount 'lots' is not a number"),
        (("", "Cream", "", "add", "1", "sideways"), "rounding must be one of half_up, half_even"),
    ],
)
def test_bad_rules_are_named(rule, message):
    with pytest.raises(StepError, match=r"rule 1 \(product_group=Cream\): " + message):
        _run(_price_list(rules=[rule]), _adjust())


def test_bad_step_and_caps_in_rules():
    cols = [*RULE_COLS, "step", "min", "max"]
    rules = [
        ("", "Cream", "", "add", "1", "", "0", "", ""),
        ("", "Soap", "", "add", "1", "", "", "5", "2"),
    ]
    with pytest.raises(StepError) as e:
        _run(
            _price_list(rules=rules, rule_cols=cols),
            _adjust(step_column="step", min_column="min", max_column="max"),
        )
    assert "rule 1 (product_group=Cream): step '0' is not a positive number" in str(e.value)
    assert "rule 2 (product_group=Soap): min 5 is above max 2" in str(e.value)


def test_missing_rule_columns_and_clashing_outputs():
    con = _price_list()
    with pytest.raises(StepError, match="amount column 'pct' is not in 'rules'"):
        _run(con, _adjust(amount_column="pct"))
    with pytest.raises(StepError, match="rule column 'region' is not in 'rules'"):
        _run(con, _adjust(match=["region"]))
    with pytest.raises(StepError, match="output column 'cohort' is already in 'lines'"):
        _run(con, _adjust(output="cohort"))


def test_model_validation():
    with pytest.raises(ValidationError, match="at least one match column"):
        Step.model_validate({"name": "x", "transform": _adjust(match=[])})
    with pytest.raises(ValidationError, match="rounding"):
        Step.model_validate({"name": "x", "transform": _adjust(rounding="sideways")})
    with pytest.raises(ValidationError, match="greater than 0"):
        Step.model_validate({"name": "x", "transform": _adjust(step=0)})
    step = Step.model_validate({"name": "x", "transform": _adjust(output=None)})
    assert step.transform.output_name == "old_price_new"  # type: ignore[union-attr]
    assert set(step.reads()) == {"lines", "rules"}


def test_generated_sql_uses_the_rounding_functions():
    from d365tool.jobs.steps import compile_step

    step = Step.model_validate({"name": "priced", "transform": _adjust()})
    con = _price_list()
    sql = compile_step(
        step, lambda t: [d[0] for d in con.execute(f'SELECT * FROM "{t}" LIMIT 0').description]
    ).sql()
    assert "add_pct(" in sql and "add_amount(" in sql and "round_to_ending(" in sql
    assert "-- runs in Python: read the rules in 'rules'" in sql


def test_100k_rows_run_quickly():
    groups = ["Cream", "Soap", "Brush", "Towel"]
    lines = [
        (str(1000 + i), groups[i % 4], "ab"[i % 2], round(1 + (i % 997) / 100, 2))
        for i in range(100_000)
    ]
    rules = [
        ("", "Cream", "", "percent", "5", "up"),
        ("", "Soap", "", "add", "0.1", ""),
        ("b", "Brush", "", "set", "3.49", ""),
        *[("b", "Towel", str(1000 + i), "pence", "6", "") for i in range(3, 2000, 4)],
    ]
    con = _price_list(lines=lines, rules=rules)
    start = time.perf_counter()
    rows = _run(con, _adjust())
    took = time.perf_counter() - start
    assert len(rows) == 100_000
    assert rows[0]["new_price"] == 1.05 and rows[3]["adjust_rule"].endswith("sku=1003")
    assert took < 20, f"100k rows took {took:.1f}s"


def test_worked_example_from_the_guide():
    lines = [
        ("101", "Cream", "a", "2.00"),
        ("104", "Cream", "a", "2.00"),
        ("201", "Soap", "a", "3.90"),
        ("302", "Brush", "b", "3.00"),
        ("401", "Towel", "a", "10.00"),
        ("301", "Brush", "a", "9.50"),
    ]
    cols = [*RULE_COLS, "step", "max"]
    rules = [
        ("", "Cream", "", "percent", "5", "up", "", ""),
        ("a", "Cream", "104", "pence", "6", "", "", ""),
        ("", "Soap", "", "percent", "2.5", "half_even", "0.05", ""),
        ("b", "", "", "set", "3.49", "none", "", ""),
        ("", "Towel", "", "percent", "20", "", "", "11.50"),
    ]
    con = _price_list(lines=lines, rules=rules, rule_cols=cols)
    got = [
        (r["sku"], r["new_price"], r["adjust_rule"], r["adjust_note"])
        for r in _run(con, _adjust(step_column="step", max_column="max"))
    ]
    assert got == [
        ("101", 2.1, "product_group=Cream", None),
        ("104", 2.06, "cohort=a, product_group=Cream, sku=104", None),
        ("201", 4.0, "product_group=Soap", None),
        ("302", 3.49, "cohort=b", None),
        ("401", 11.5, "product_group=Towel", "capped at max"),
        ("301", "9.50", None, "no rule"),
    ]
