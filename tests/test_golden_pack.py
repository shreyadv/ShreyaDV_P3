"""The 40-cart golden pack, in-process. (harness/golden.py runs the same pack over HTTP.)"""
import pytest

from app.pricing.compiler import compile_ruleset
from app.pricing.engine import CartLine, PricingContext, price_cart
from app.pricing.rules import parse_ruleset
from harness.golden_cases import CASES
from tests.invariants import assert_result_invariants
from tests.reference import brute_force_total


def _ctx(c):
    if c["customer"] is None:
        return PricingContext()
    return PricingContext("golden-customer", c["customer"].get("visit_number"), tuple(c["already_redeemed"]))


@pytest.mark.parametrize("c", CASES, ids=[c["id"] for c in CASES])
def test_golden(c):
    snap = compile_ruleset(1, parse_ruleset({"rules": c["rules"]}))
    res = price_cart(snap, [CartLine(**l) for l in c["lines"]], _ctx(c))
    assert res["total"] == c["expected_total"], c["why"]
    assert_result_invariants(res, c["lines"])
    if c["line_order_discounts"]:
        assert [l["order_discount"] for l in res["lines"]] == c["line_order_discounts"]
    if c["greedy_total"] is not None:
        s = res["trace"]["search"]
        greedy_total = res["gross"] - s["greedy_item_saving"] - res["order_discount"]
        assert greedy_total == c["greedy_total"], "hand-computed greedy baseline"
        assert res["total"] < greedy_total


@pytest.mark.parametrize("c", [c for c in CASES if sum(l["qty"] for l in c["lines"]) <= 7], ids=lambda c: c["id"])
def test_golden_matches_bruteforce(c):
    ctx = _ctx(c)
    assert brute_force_total({"rules": c["rules"]}, c["lines"], ctx.customer_id, ctx.visit_number,
                             ctx.blocked_offers) == c["expected_total"]
