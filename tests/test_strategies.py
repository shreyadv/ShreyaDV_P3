"""The engine must never be beaten by the strategies commercial engines use
(rank order, greedy) on any golden cart, and must strictly beat them where the
golden pack says greedy is wrong."""
from app.pricing.compiler import compile_ruleset
from app.pricing.engine import CartLine, PricingContext, price_cart
from app.pricing.rules import parse_ruleset
from harness.compare_strategies import greedy_solve, priority_solve, strategy
from harness.golden_cases import CASES


def test_never_beaten_by_rank_order_or_greedy():
    strictly_better = 0
    for c in CASES:
        snap = compile_ruleset(1, parse_ruleset({"rules": c["rules"]}))
        ctx = PricingContext("g", (c["customer"] or {}).get("visit_number"), tuple(c["already_redeemed"])) \
            if c["customer"] is not None else PricingContext()
        lines = [CartLine(**l) for l in c["lines"]]
        best = price_cart(snap, lines, ctx)["total"]
        for fn in (priority_solve, greedy_solve):
            with strategy(fn):
                other = price_cart(snap, lines, ctx)["total"]
            assert best <= other, c["id"]
        with strategy(greedy_solve):
            strictly_better += c["greedy_total"] is not None and best < price_cart(snap, lines, ctx)["total"]
    assert strictly_better == 10
