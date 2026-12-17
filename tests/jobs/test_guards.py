"""Guards (`jobs.guards`): every rule, every on_fail action, totals, `when`, rows without a
current value, the verify mode of an applied dry run and the configuration checks."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from d365tool.jobs.guards import (
    Evaluator,
    Guard,
    GuardRow,
    guard_problems,
    nearest_multiple,
    round_half_up,
)
from d365tool.jobs.models import (
    DataverseDestination,
    FileDestination,
    ODataDestination,
)


def g(**kw):
    return Guard.model_validate(kw)


def row(n, new, was=None, inputs=None, **kw):
    return GuardRow(
        n, dict(new), None if was is None else dict(was), dict(inputs or {}), ref=f"row {n}", **kw
    )


def check(guards, rows, fields=("price",), **kw):
    ev = Evaluator(guards, list(fields), **kw)
    effects = ev.rows(rows)
    late = ev.finish()
    ev.close()
    return ev, effects, late


# rules


@pytest.mark.parametrize(
    ("rule", "new", "was", "ok"),
    [
        ({"min": 0.05}, 0.05, None, True),
        ({"min": 0.05}, 0.04, None, False),
        ({"max": 100}, 100, None, True),
        ({"max": 100}, 100.01, None, False),
        ({"max_change_pct": 10}, 1.10, 1.00, True),
        ({"max_change_pct": 10}, 1.11, 1.00, False),
        ({"max_change_pct": 10}, 0.5, 1.00, True),
        ({"min_change_pct": -5}, 0.95, 1.00, True),
        ({"min_change_pct": -5}, 0.94, 1.00, False),
        ({"max_change_abs": 2}, 12, 10, True),
        ({"max_change_abs": 2}, 12.5, 10, False),
        ({"min_change_abs": -2}, 8, 10, True),
        ({"min_change_abs": -2}, 7.99, 10, False),
        ({"no_decrease": True}, 10, 10, True),
        ({"no_decrease": True}, 9.99, 10, False),
        ({"no_increase": True}, 9, 10, True),
        ({"no_increase": True}, 10.01, 10, False),
        ({"unchanged": True}, 10.0, 10, True),
        ({"unchanged": True}, 10.5, 10, False),
        ({"decimals": 2}, 1.25, None, True),
        ({"decimals": 2}, 1.255, None, False),
        ({"multiple_of": 0.05}, 1.15, None, True),
        ({"multiple_of": 0.05}, 1.12, None, False),
        ({"max_change_pct": 10}, 5, 0, False),
        ({"max_change_pct": 10}, 0, 0, True),
        ({"max_change_pct": 10}, -1.05, -1.0, True),
        ({"max_change_pct": 10}, -0.85, -1.0, False),
    ],
)
def test_each_row_rule(rule, new, was, ok):
    guard = g(field="price", on_fail="warn", **rule)
    ev, effects, _ = check(
        [guard], [row(1, {"price": new}, None if was is None else {"price": was})]
    )
    (st,) = ev.summary()
    assert st["checked"] == 1
    assert (st["failed"] == 0) is ok, (rule, new, was, effects)
    if not ok:
        assert effects[1].warned and effects[1].failed and not effects[1].hold
        assert st["examples"] and st["examples"][0].startswith("row 1: ")


def test_a_percent_change_names_the_move():
    ev, effects, _ = check(
        [g(field="price", max_change_pct=10)], [row(1, {"price": 1.25}, {"price": 1})]
    )
    assert "price: 1 → 1.25 (+25.0%) is over max_change_pct 10" in effects[1].notes


@pytest.mark.parametrize(
    ("rule", "new", "was", "clamped"),
    [
        ({"min": 0.05}, 0.01, None, 0.05),
        ({"max": 100}, 250, None, 100),
        ({"max_change_pct": 10}, 1.5, 1.0, 1.1),
        ({"min_change_pct": -10}, 0.5, 1.0, 0.9),
        ({"max_change_abs": 2}, 15, 10, 12),
        ({"min_change_abs": -2}, 5, 10, 8),
        ({"no_decrease": True}, 9, 10, 10),
        ({"no_increase": True}, 11, 10, 10),
        ({"unchanged": True}, 11, 10, 10),
        ({"decimals": 2}, 2.345, None, 2.35),
        ({"decimals": 0}, 2.5, None, 3),
        ({"multiple_of": 0.05}, 0.325, None, 0.35),
        ({"multiple_of": 0.05}, 0.32, None, 0.3),
    ],
)
def test_clamp_sets_the_violated_bound(rule, new, was, clamped):
    r = row(1, {"price": new}, None if was is None else {"price": was})
    ev, effects, _ = check([g(field="price", on_fail="clamp", **rule)], [r])
    e = effects[1]
    assert not e.hold and e.clamp == {"price": clamped} and e.original == {"price": new}
    assert r.new["price"] == clamped
    assert "clamped" in e.text()
    (st,) = ev.summary()
    assert st["failed"] == 1 and st["clamped"] == 1 and ev.clamped_rows == 1


def test_clamp_keeps_whole_numbers_whole_and_text_text():
    r1 = row(1, {"price": 150}, None)
    r2 = row(2, {"price": "150.00"}, None)
    check([g(field="price", max=100, on_fail="clamp")], [r1, r2])
    assert r1.new["price"] == 100 and isinstance(r1.new["price"], int)
    assert r2.new["price"] == "100"


def test_a_value_clamping_cant_fix_is_held_for_review():
    # 10% over 0.30 is 0.33, which rounds (half up) to 0.35 and breaks the cap again.
    guard = g(field="price", max_change_pct=10, multiple_of=0.05, on_fail="clamp")
    r = row(1, {"price": 0.5}, {"price": 0.3})
    ev, effects, _ = check([guard], [r])
    assert effects[1].hold == "review" and not effects[1].clamp
    assert "can't clamp" in effects[1].text()
    assert r.new["price"] == 0.5
    assert ev.held == 1


def test_later_guards_see_the_clamped_value():
    guards = [
        g(field="price", max=10, on_fail="clamp"),
        g(field="price", decimals=0, on_fail="warn"),
    ]
    r = row(1, {"price": 12.5}, None)
    ev, effects, _ = check(guards, [r])
    assert r.new["price"] == 10 and not effects[1].warned


def test_round_half_up_and_nearest_multiple():
    assert round_half_up(Decimal("2.345"), 2) == Decimal("2.35")
    assert round_half_up(Decimal("-2.345"), 2) == Decimal("-2.35")
    assert nearest_multiple(Decimal("0.325"), Decimal("0.05")) == Decimal("0.35")
    assert nearest_multiple(Decimal("7"), Decimal("5")) == Decimal("5")


# on_fail


def test_review_holds_the_row_and_skip_holds_it_silently():
    guards = [
        g(field="price", min=1, on_fail="review"),
        g(field="price", max=5, on_fail="skip"),
    ]
    ev, effects, _ = check(
        guards, [row(1, {"price": 0.5}), row(2, {"price": 9}), row(3, {"price": 2})]
    )
    assert effects[1].hold == "review" and effects[2].hold == "skip" and 3 not in effects
    assert ev.held == 2
    stats = ev.summary()
    assert [s["held"] for s in stats] == [1, 1]


def test_review_wins_over_skip_on_the_same_row():
    guards = [g(field="price", max=5, on_fail="skip"), g(field="price", max=4, on_fail="review")]
    _, effects, _ = check(guards, [row(1, {"price": 9})])
    assert effects[1].hold == "review"


def test_stop_collects_the_reasons():
    ev, effects, _ = check([g(field="price", min=1, on_fail="stop")], [row(7, {"price": 0})])
    assert effects[7].stop and ev.stops == ["price: 0 is below min 1 (row 7)"]


def test_warn_writes_and_reports():
    ev, effects, _ = check([g(field="price", max=1, on_fail="warn")], [row(1, {"price": 2})])
    assert effects[1].warned and not effects[1].hold and not effects[1].stop
    assert ev.summary()[0]["warned"] == 1


def test_default_actions():
    assert g(field="price", min=0).action == "review"
    assert g(expression="1 = 1").action == "review"
    assert g(total={"changed_rows": {"max": 1}}).action == "stop"


def test_not_a_number_is_a_failure_and_no_value_is_not_checked():
    guard = g(field="price", min=0, on_fail="clamp")
    ev, effects, _ = check([guard], [row(1, {"price": "abc"}), row(2, {"price": None}), row(3, {})])
    assert effects[1].hold == "review" and "'abc' is not a number" in effects[1].text()
    st = ev.summary()[0]
    assert st["failed"] == 1 and st["not_checked"] == 2


# rows without a current value


def test_change_rules_dont_apply_without_a_current_value_and_say_so():
    guard = g(field="price", max_change_pct=10, max=100, on_fail="review")
    rows = [
        row(1, {"price": 50}, None, no_was="new record"),
        row(2, {"price": 50}, {"price": None}),
        row(3, {"price": 500}, None, no_was="new record"),
    ]
    ev, effects, _ = check([guard], rows)
    assert effects[1].notes == ["price: change rules not checked (new record)"]
    assert not effects[1].failed and not effects[1].hold
    assert "the current value is empty" in effects[2].text()
    assert effects[3].hold == "review"  # max still applies
    pct, mx = ev.summary()
    assert pct["not_checked"] == 3 and pct["checked"] == 0
    assert mx["checked"] == 3 and mx["failed"] == 1


# when and expressions


def test_when_limits_a_guard_to_matching_rows():
    guard = g(field="price", max_change_pct=10, when="was < 0.25", on_fail="review")
    rows = [row(1, {"price": 0.3}, {"price": 0.2}), row(2, {"price": 3}, {"price": 2})]
    ev, effects, _ = check([guard], rows)
    assert effects[1].hold == "review" and 2 not in effects
    assert ev.summary()[0]["checked"] == 1


def test_when_can_use_input_columns_vars_and_other_fields():
    guard = g(
        field="price", max=1, when="category = 'nominal' AND new_cost > @limit", on_fail="skip"
    )
    rows = [
        row(1, {"price": 5, "cost": 3}, None, {"category": "nominal"}),
        row(2, {"price": 5, "cost": 3}, None, {"category": "other"}),
        row(3, {"price": 5, "cost": 1}, None, {"category": "nominal"}),
    ]
    ev, effects, _ = check([guard], rows, fields=("price", "cost"), vars={"limit": 2})
    assert list(effects) == [1]


def test_expression_guard_over_fields_of_the_same_row():
    guard = g(expression="new_total <= new_subtotal", on_fail="review")
    rows = [
        row(1, {"total": 5, "subtotal": 6}),
        row(2, {"total": 7, "subtotal": 6}),
        row(3, {"total": None, "subtotal": 6}),
    ]
    ev, effects, _ = check([guard], rows, fields=("total", "subtotal"))
    assert list(effects) == [2] and effects[2].hold == "review"
    assert "new_total <= new_subtotal: not true" in effects[2].text()
    st = ev.summary()[0]
    assert (st["checked"], st["passed"], st["failed"], st["not_checked"]) == (2, 1, 1, 1)


def test_expression_over_changes():
    guard = g(expression="ISNULL(was_price) OR change_pct_price <= 20", on_fail="warn")
    rows = [row(1, {"price": 1.3}, {"price": 1}), row(2, {"price": 9}, None)]
    _, effects, _ = check([guard], rows)
    assert list(effects) == [1]


# totals


def prices(*moves):
    return [
        row(i + 1, {"price": new}, {"price": was}, {"quantity": q})
        for i, (was, new, q) in enumerate(moves)
    ]


def test_sum_change_times_a_quantity():
    guard = g(
        total={"sum_change": {"field": "price", "times": "quantity", "max": 50}}, on_fail="stop"
    )
    ev, _, _ = check([guard], prices((10, 12, 10), (10, 13, 10)))
    st = ev.summary()[0]
    assert st["value"] == 50 and st["failed"] == 0 and not ev.stops
    ev, _, _ = check([guard], prices((10, 12, 10), (10, 13, 11)))
    assert ev.summary()[0]["value"] == 53
    assert ev.stops == ["total 1: sum_change price × quantity max 50: 53 is over max 50"]


def test_avg_and_max_change():
    guards = [
        g(total={"avg_change": {"field": "price", "min": 1}}, on_fail="warn"),
        g(total={"max_change": {"field": "price", "max": 2}}, on_fail="warn"),
    ]
    ev, _, _ = check(guards, prices((10, 10.5, 1), (10, 13, 1)))
    avg, big = ev.summary()
    assert avg["value"] == 1.75 and avg["failed"] == 0
    assert big["value"] == 3 and big["failed"] == 1
    assert ev.warnings == ["total 2: max_change price max 2: 3 is over max 2"]


def test_changed_rows_and_share_count_unchanged_rows():
    guard = g(
        total={"changed_rows": {"min": 1, "max": 1}, "share_changed_pct": {"max": 40}},
        on_fail="stop",
    )
    ev = Evaluator([guard], ["price"])
    ev.rows(prices((10, 11, 1), (10, 10, 1)))
    ev.add_unchanged(2)
    ev.finish()
    changed, share = ev.summary()
    assert changed["value"] == 1 and changed["failed"] == 0
    assert share["value"] == 25 and share["checked"] == 4 and share["failed"] == 0


def test_outliers_are_held_for_review():
    guard = g(total={"outliers": {"field": "price", "change_vs_median": 5}}, on_fail="review")
    rows = prices((10, 11, 1), (10, 11.2, 1), (10, 10.9, 1), (10, 40, 1))
    ev, _, late = check([guard], rows)
    assert list(late) == [4] and late[4].hold == "review"
    assert "outlier, price changes by 30" in late[4].text()
    st = ev.summary()[0]
    assert st["value"] == 1 and st["held"] == 1 and ev.held == 1


def test_outliers_can_stop_the_run():
    guard = g(total={"outliers": {"field": "price", "change_vs_median": 5}}, on_fail="stop")
    ev, _, late = check([guard], prices((10, 11, 1), (10, 11, 1), (10, 40, 1)))
    assert late[3].stop and ev.stops and "1 row(s)" in ev.stops[0]


def test_totals_leave_out_held_rows_and_use_clamped_values():
    guards = [
        g(field="price", max_change_abs=5, on_fail="clamp"),
        g(field="price", min=0, on_fail="review"),
        g(total={"sum_change": {"field": "price", "max": 100}}, on_fail="warn"),
    ]
    ev, _, _ = check(guards, prices((10, 30, 1), (10, -1, 1)))
    assert ev.summary()[-1]["value"] == 5


def test_totals_without_current_values_are_not_checked():
    guard = g(total={"sum_change": {"field": "price", "max": 1}}, on_fail="stop")
    ev, _, _ = check([guard], [row(1, {"price": 5}, None, no_was="new record")])
    st = ev.summary()[0]
    assert st["value"] is None and st["not_checked"] and not ev.stops


# applying a reviewed dry run


def test_verify_turns_a_row_that_would_now_be_held_into_a_stop():
    guards = [g(field="price", max=10, on_fail="review"), g(field="price", min=0, on_fail="warn")]
    ev, effects, _ = check(guards, [row(1, {"price": 11}), row(2, {"price": -1})], verify=True)
    assert effects[1].stop and not effects[1].hold
    assert "the guards now give another result" in ev.stops[0]
    assert effects[2].warned and not effects[2].stop


def test_verify_accepts_a_clamped_value_and_doesnt_clamp_again():
    guard = g(field="price", max_change_pct=10, on_fail="clamp")
    ev, effects, _ = check([guard], [row(1, {"price": 1.1}, {"price": 1})], verify=True)
    assert not effects and not ev.stops
    ev, effects, _ = check([guard], [row(1, {"price": 1.2}, {"price": 1})], verify=True)
    assert effects[1].stop and not effects[1].clamp


# configuration


def dv(guards, **kw):
    base = {
        "entity": "product",
        "from": "t",
        "action": "update",
        "match": {"primary_key": "productid"},
        "columns": {"productid": "id", "price": "price", "total": "total"},
        "guards": guards,
    }
    return DataverseDestination.model_validate({**base, **kw})


def problems(d, inputs=("id", "price", "total", "quantity")):
    return guard_problems(d, list(inputs))


def test_a_guard_has_exactly_one_kind():
    with pytest.raises(ValidationError, match="exactly one of"):
        Guard.model_validate({"field": "price", "expression": "1 = 1"})
    with pytest.raises(ValidationError, match="exactly one of"):
        Guard.model_validate({"min": 1})
    with pytest.raises(ValidationError):
        Guard.model_validate({"field": "price", "on_fail": "explode"})


def test_valid_guards_have_no_problems():
    d = dv(
        [
            {"field": "price", "min": 0.05, "max": 100, "max_change_pct": 10, "no_decrease": True,
             "decimals": 2, "when": "was < 0.25", "on_fail": "review"},
            {"expression": "new_total <= new_price", "on_fail": "review"},
            {"total": {"sum_change": {"field": "price", "times": "quantity", "max": 5000},
                       "changed_rows": {"min": 1, "max": 10000}, "share_changed_pct": {"max": 90},
                       "outliers": {"field": "price", "change_vs_median": 5}}, "on_fail": "stop"},
        ]
    )  # fmt: skip
    assert problems(d) == []


@pytest.mark.parametrize(
    ("guard", "message"),
    [
        ({"field": "cost", "min": 0}, "unknown field 'cost'"),
        ({"field": "price"}, "no rule"),
        ({"field": "price", "min": 5, "max": 1}, "impossible bounds: min 5 > max 1"),
        ({"field": "price", "min_change_pct": 5, "max_change_pct": 1}, "impossible bounds"),
        ({"field": "price", "min_change_abs": 5, "max_change_abs": 1}, "impossible bounds"),
        ({"field": "price", "no_decrease": True, "max_change_pct": -5}, "impossible bounds"),
        ({"field": "price", "no_increase": True, "min_change_abs": 1}, "impossible bounds"),
        ({"field": "price", "min": 0.01, "max": 0.04, "multiple_of": 0.05}, "no multiple of 0.05"),
        ({"expression": "new_total > 0", "on_fail": "clamp"}, "on_fail clamp needs a field guard"),
        ({"expression": "new_nope > 0"}, "unknown column"),
        ({"expression": "new_total > 0", "min": 1}, "min go with `field`"),
        ({"field": "price", "max": 1, "when": "bogus > 1"}, "when: unknown column"),
        ({"total": {"changed_rows": {"max": 5}}, "on_fail": "clamp"}, "clamp needs a field guard"),
        ({"total": {"changed_rows": {"max": 5}}, "on_fail": "review"}, "only for outliers"),
        ({"total": {"sum_change": {"field": "price"}}}, "give min and / or max"),
        ({"total": {"sum_change": {"field": "cost", "max": 1}}}, "unknown field 'cost'"),
        (
            {"total": {"sum_change": {"field": "price", "times": "qty", "max": 1}}},
            "unknown column 'qty'",
        ),
        ({"total": {"changed_rows": {"min": 5, "max": 1}}}, "impossible bounds"),
        ({"total": {}}, "total: give"),
    ],
)
def test_configuration_errors(guard, message):
    got = problems(dv([guard]))
    assert any(level == "error" and message in msg for level, msg in got), got


def test_guards_need_a_writing_action():
    d = dv([{"field": "price", "min": 0}], action="delete")
    assert problems(d) == [("error", "guards apply to create, update and upsert, not delete")]


def test_change_rules_on_a_create_only_destination_are_a_warning():
    d = dv([{"field": "price", "max_change_pct": 10}], action="create", match={})
    assert problems(d) == [
        (
            "warning",
            "guards[0] (price): action create: max_change_pct never apply (no current value)",
        )
    ]


def test_file_destinations_check_new_values_only():
    base = {"type": "csv", "from": "t", "path": "out.csv"}
    ok = FileDestination.model_validate(
        {**base, "guards": [{"field": "price", "min": 0, "decimals": 2}]}
    )
    assert guard_problems(ok, ["price"]) == []
    bad = FileDestination.model_validate(
        {**base, "guards": [{"field": "price", "max_change_pct": 5}]}
    )
    assert "need the current value" in guard_problems(bad, ["price"])[0][1]
    was = FileDestination.model_validate({**base, "guards": [{"expression": "was_price > 0"}]})
    assert "no current values" in guard_problems(was, ["price"])[0][1]
    total = FileDestination.model_validate(
        {**base, "guards": [{"total": {"sum_change": {"field": "price", "max": 1}}}]}
    )
    assert any("needs current values" in m for _, m in guard_problems(total, ["price"]))
    # Without `columns`, any input column is a field.
    assert (
        "unknown field"
        in guard_problems(
            FileDestination.model_validate({**base, "guards": [{"field": "nope", "min": 0}]}),
            ["price"],
        )[0][1]
    )


def test_fo_destinations_use_their_columns_as_fields():
    d = ODataDestination.model_validate(
        {"type": "fo", "entity": "CustomersV3", "from": "t", "action": "update",
         "columns": {"CreditLimit": "limit"},
         "guards": [{"field": "CreditLimit", "max_change_pct": 10}, {"field": "limit", "max": 1}]}
    )  # fmt: skip
    got = guard_problems(d, ["limit"])
    assert len(got) == 1 and "unknown field 'limit'" in got[0][1]


def test_expressions_over_unknown_columns_are_accepted_offline():
    d = dv([{"expression": "new_price <= list_price", "on_fail": "warn"}])
    assert guard_problems(d, None) == []
    assert "unknown column" in problems(d)[0][1]
    base = {"type": "csv", "from": "t", "path": "out.csv"}
    f = FileDestination.model_validate({**base, "guards": [{"expression": "new_price > 0"}]})
    assert guard_problems(f, ["price"]) == [] and guard_problems(f, None) == []


def test_a_row_clamped_then_held_keeps_its_planned_value():
    guards = [
        g(field="price", max=10, on_fail="clamp"),
        g(expression="new_price < 5", on_fail="review"),
    ]
    r = row(1, {"price": 12})
    ev, effects, _ = check(guards, [r])
    assert effects[1].hold == "review" and r.new["price"] == 12
    assert ev.clamped_rows == 0 and ev.held == 1
