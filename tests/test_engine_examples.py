"""The worked examples from the problem statement, plus rule-type coverage."""
import json
import os
import subprocess
import sys

import pytest
from pydantic import ValidationError

from app.pricing.compiler import compile_ruleset
from app.pricing.engine import CartLine, PricingContext, price_cart
from app.pricing.rules import parse_ruleset
from tests.invariants import assert_result_invariants


def run(rules, lines, ctx=PricingContext(), version=1):
    snap = compile_ruleset(version, parse_ruleset({"rules": rules}))
    res = price_cart(snap, [CartLine(**l) for l in lines], ctx)
    assert_result_invariants(res, lines)
    return res


def L(line_id, sku, price, qty=1, category=""):
    return {"line_id": line_id, "sku": sku, "category": category, "unit_price": price, "qty": qty}


SHIRTS_CAP = [L("l1", "shirt", 2000, 2, "shirts"), L("l2", "cap", 1000, 1, "hats")]
X = {"id": "X", "kind": "buy_x_get_y", "buy": {"categories": ["shirts"]}, "get": {"skus": ["cap"]}, "buy_qty": 2, "get_qty": 1}
Y = {"id": "Y", "kind": "percent_off", "target": {"categories": ["shirts"]}, "percent": 40}


def test_greedy_is_wrong_example():
    res = run([X, Y], SHIRTS_CAP, version=12)
    assert res["total"] == 3400
    assert res["trace"]["applied"] == [
        {"rule": "Y", "kind": "percent_off", "applications": 2, "units": ["shirt#1", "shirt#2"], "saving": 1600}
    ]
    assert res["trace"]["rejected"] == [{"rule": "X", "reason": "worse_total"}]
    assert res["trace"]["version"] == 12
    assert res["trace"]["search"]["greedy_item_saving"] == 1000  # greedy would charge 4000


def test_exclusivity_group_picks_lower_total_and_traces_other():
    P = {"id": "P", "kind": "percent_off", "target": {"categories": ["food"]}, "percent": 10, "exclusivity_group": "g"}
    Q = {"id": "Q", "kind": "percent_off", "target": {"categories": ["food"]}, "percent": 15, "exclusivity_group": "g"}
    res = run([P, Q], [L("a", "burger", 1000, 2, "food")])
    assert res["total"] == 1700
    assert [a["rule"] for a in res["trace"]["applied"]] == ["Q"]
    assert res["trace"]["rejected"] == [{"rule": "P", "reason": "exclusive_with:Q"}]


def test_exclusivity_across_item_and_order_rules():
    item = {"id": "I", "kind": "percent_off", "target": {"skus": ["a"]}, "percent": 10, "exclusivity_group": "g"}
    order = {"id": "O", "kind": "order_threshold", "min_subtotal": 0, "amount": 500, "exclusivity_group": "g"}
    res = run([item, order], [L("1", "a", 2000, 2)])
    assert res["total"] == 3500  # order rule (500) beats 10% item (400)
    assert res["trace"]["rejected"] == [{"rule": "I", "reason": "exclusive_with:O"}]


def test_tie_break_is_deterministic_higher_priority_wins():
    A = {"id": "A", "kind": "fixed_off", "target": {"skus": ["x"]}, "amount": 100, "exclusivity_group": "g", "priority": 1}
    B = {"id": "B", "kind": "fixed_off", "target": {"skus": ["x"]}, "amount": 100, "exclusivity_group": "g", "priority": 5}
    C = {"id": "C", "kind": "fixed_off", "target": {"skus": ["x"]}, "amount": 100, "exclusivity_group": "g", "priority": 5}
    lines = [L("1", "x", 500)]
    first = run([A, B, C], lines)
    assert [a["rule"] for a in first["trace"]["applied"]] == ["B"]  # priority 5, then lower id
    strip = lambda r: {k: v for k, v in r.items() if k != "ruleset_checksum"}  # noqa: E731
    for _ in range(1000):
        assert strip(run([C, A, B], lines)) == strip(first)  # rule order in the JSON does not matter


def test_exact_spread_and_partial_return():
    order = {"id": "TEN", "kind": "order_threshold", "min_subtotal": 0, "amount": 1000}
    res = run([order], [L("a", "p", 1000), L("b", "q", 1000), L("c", "r", 1000)])
    assert [l["order_discount"] for l in res["lines"]] == [333, 333, 334]
    assert res["lines"][2]["net"] == 666  # refund if line c is returned


def test_bundle_and_cheapest_free_overlap():
    meal = {"id": "MEAL", "kind": "bundle", "bundle_price": 1500, "components": [
        {"target": {"categories": ["burger"]}, "qty": 1}, {"target": {"categories": ["drink"]}, "qty": 1}]}
    b2g1 = {"id": "B2G1", "kind": "buy_x_get_y", "buy": {"categories": ["drink"]}, "get": {"categories": ["drink"]},
            "buy_qty": 2, "get_qty": 1}
    lines = [L("1", "burger", 1200, 1, "burger"), L("2", "cola", 500, 2, "drink"), L("3", "shake", 800, 1, "drink")]
    res = run([meal, b2g1], lines)
    # options: meal(burger+shake)=500 + nothing on 2 colas ; b2g1(cola,cola,shake)=500 free cola + no meal;
    # meal(burger+cola)=200 ; best = 500 either way -> total 3000-500
    assert res["total"] == 2500


def test_nth_visit_condition():
    r = {"id": "V3", "kind": "percent_off", "target": {"skus": ["coffee"]}, "percent": 100, "conditions": {"nth_visit": 3}}
    lines = [L("1", "coffee", 300)]
    assert run([r], lines, PricingContext("c1", 3))["total"] == 0
    res = run([r], lines, PricingContext("c1", 2))
    assert res["total"] == 300
    assert res["trace"]["rejected"][0]["reason"].startswith("condition_not_met:nth_visit")


def test_customer_limit_blocked_and_anonymous():
    r = {"id": "WELCOME", "kind": "fixed_off", "target": {"skus": ["x"]}, "amount": 200, "limit": {"once_per_days": 30}}
    lines = [L("1", "x", 1000, 3)]
    ok = run([r], lines, PricingContext("c1"))
    assert ok["total"] == 2800  # once per order: one unit only
    blocked = run([r], lines, PricingContext("c1", blocked_offers=("WELCOME",)))
    assert blocked["total"] == 3000
    assert blocked["trace"]["rejected"] == [{"rule": "WELCOME", "reason": "customer_limit:already_redeemed_within_30_days"}]
    anon = run([r], lines, PricingContext())
    assert anon["trace"]["rejected"][0]["reason"] == "customer_limit:requires_customer_id"


def test_threshold_uses_gross_subtotal():
    pct = {"id": "P", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 10}
    spend = {"id": "S", "kind": "order_threshold", "min_subtotal": 5000, "amount": 1000}
    res = run([pct, spend], [L("1", "x", 2500, 2)])
    assert res["total"] == 5000 - 500 - 1000


def test_percent_rounding_half_up_in_integers():
    r = {"id": "R", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 12.5}
    assert run([r], [L("1", "x", 99)])["total"] == 99 - 12  # 12.375 -> 12
    assert run([r], [L("1", "x", 100)])["total"] == 100 - 13  # 12.5 -> 13


def test_rule_validation_rejects_bad_input():
    with pytest.raises(ValidationError):
        parse_ruleset({"rules": [{"id": "a", "kind": "percent_off", "target": {}, "percent": 10}]})
    with pytest.raises(ValidationError):
        parse_ruleset({"rules": [{"id": "a", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 10.555}]})
    with pytest.raises(ValidationError):
        parse_ruleset({"rules": [{"id": "a", "kind": "order_threshold", "min_subtotal": 1, "percent": 5, "amount": 5}]})
    with pytest.raises(ValidationError):
        dup = {"id": "a", "kind": "fixed_off", "target": {"skus": ["x"]}, "amount": 5}
        parse_ruleset({"rules": [dup, dup]})


def test_same_output_across_processes_with_different_hash_seeds():
    """Replicas are separate processes; set iteration order differs between
    them. The engine must not depend on it."""
    code = (
        "import json,sys;sys.path.insert(0,'.');"
        "from harness.datagen import ruleset,cart;import random;"
        "from app.pricing.rules import parse_ruleset;from app.pricing.compiler import compile_ruleset;"
        "from app.pricing.engine import price_cart,CartLine,PricingContext;"
        "s=compile_ruleset(1,parse_ruleset(ruleset()));r=random.Random(5);"
        "out=[price_cart(s,[CartLine(**l) for l in cart(r)['lines']],PricingContext()) for _ in range(15)];"
        "print(json.dumps(out,sort_keys=True))"
    )
    outs = set()
    for seed in ("1", "2", "999"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        outs.add(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True).stdout)
    assert len(outs) == 1
    assert json.loads(outs.pop())  # non-empty


def test_fill_group_fallback_is_reported_as_inexact():
    """9 exclusivity groups x 2 competing per-unit rules = 512 combinations,
    above MAX_FILL_GROUP_COMBOS: the leaf falls back to choosing per group,
    which is not guaranteed optimal, so the result must say exact=false."""
    rules = []
    for g in range(9):
        for k, p in enumerate((10 + g, 20 + g)):
            rules.append({"id": f"g{g}r{k}", "kind": "percent_off", "target": {"skus": ["x"]},
                          "percent": p, "exclusivity_group": f"G{g}"})
    res = run(rules, [L("1", "x", 1000, 2)])
    s = res["trace"]["search"]
    assert s["fill_group_fallbacks"] >= 1
    assert s["exact"] is False
    assert s["item_saving"] >= s["greedy_item_saving"]  # never worse than greedy


def test_realistic_cart_reports_exact():
    res = run([X, Y], SHIRTS_CAP)
    s = res["trace"]["search"]
    assert s["exact"] is True and s["fill_group_fallbacks"] == 0


# ---------------------------------------------------------------- stackable + net thresholds


def test_stackable_compounds_on_the_promoted_price():
    """40% off shirts, then a stackable 10% staff discount: 2000 -> 1200 -> 1080."""
    staff = {"id": "STAFF", "kind": "percent_off", "target": {"categories": ["shirts"]}, "percent": 10, "stackable": True}
    res = run([Y, staff], [L("l1", "shirt", 2000, 2, "shirts")])
    assert res["total"] == 2160
    applied = {a["rule"]: a for a in res["trace"]["applied"]}
    assert applied["Y"]["saving"] == 1600 and applied["STAFF"]["saving"] == 240
    assert applied["STAFF"]["stackable"] is True and applied["STAFF"]["units"] == ["shirt#1", "shirt#2"]


def test_stackable_changes_where_a_capped_discount_should_go():
    """A one-off 300 off can go on a or b. a also gets a stackable 50%, so 300
    off a is only worth 150 to the customer (1000->500 vs 700->350). It must
    go on b: 500 + 700 = 1200, not 350 + 1000 = 1350."""
    once = {"id": "ONE", "kind": "fixed_off", "target": {"skus": ["a", "b"]}, "amount": 300, "max_applications": 1}
    half = {"id": "HALF", "kind": "percent_off", "target": {"skus": ["a"]}, "percent": 50, "stackable": True}
    res = run([once, half], [L("1", "a", 1000), L("2", "b", 1000)])
    assert res["total"] == 1200
    assert {a["rule"]: a["units"] for a in res["trace"]["applied"]}["ONE"] == ["b#1"]


def test_net_threshold_keeps_just_enough_item_discount():
    """Spend 2000 AFTER item discounts, get 500 off. 10% off each of two 1100
    items: both -> net 1980 (no order discount) = 1980; none -> 2200-500 = 1700;
    exactly one -> 2090 >= 2000 -> 2090-500 = 1590. Best: one."""
    p10 = {"id": "P10", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 10}
    net = {"id": "NET", "kind": "order_threshold", "min_subtotal": 2000, "amount": 500, "threshold_on": "net"}
    res = run([p10, net], [L("1", "x", 1100, 2)])
    assert res["total"] == 1590
    assert [(a["rule"], a["saving"]) for a in res["trace"]["applied"]] == [("P10", 110), ("NET", 500)]


def test_net_threshold_is_dropped_when_item_discounts_are_worth_more():
    p50 = {"id": "P50", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 50}
    net = {"id": "NET", "kind": "order_threshold", "min_subtotal": 2000, "amount": 50, "threshold_on": "net"}
    res = run([p50, net], [L("1", "x", 1100, 2)])
    assert res["total"] == 1100
    assert res["trace"]["rejected"] == [{"rule": "NET", "reason": "threshold_not_met(net=1100,needs=2000)"}]


def test_gross_threshold_ignores_item_discounts():
    p50 = {"id": "P50", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 50}
    gross = {"id": "G", "kind": "order_threshold", "min_subtotal": 2000, "amount": 50}
    assert run([p50, gross], [L("1", "x", 1100, 2)])["total"] == 1100 - 50


def test_stackable_rule_cannot_be_grouped_or_capped():
    for extra in ({"exclusivity_group": "g"}, {"max_applications": 1}, {"limit": {"once_per_days": 30}}):
        with pytest.raises(ValidationError):
            parse_ruleset({"rules": [{"id": "S", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 5,
                                      "stackable": True, **extra}]})


def test_net_threshold_prefers_smaller_discounts_that_fill_the_room_exactly():
    """Room for item discounts is 2000-1900 = 100. A gives 60 per unit, B gives
    50. Biggest-first fits one A (60). The exact subset-sum finds B+B = 100:
    1900 - 500 = 1400, versus 1940 - 500 = 1440."""
    a = {"id": "A", "kind": "fixed_off", "target": {"skus": ["x"]}, "amount": 60}
    b = {"id": "B", "kind": "fixed_off", "target": {"skus": ["x"]}, "amount": 50}
    net = {"id": "NET", "kind": "order_threshold", "min_subtotal": 1900, "amount": 500, "threshold_on": "net"}
    lines = [L("1", "x", 1000, 2)]
    res = run([a, b, net], lines)
    assert res["total"] == 1400
    assert res["trace"]["search"]["exact"] is True
    from tests.reference import brute_force_total
    assert brute_force_total({"rules": [a, b, net]}, lines) == 1400
