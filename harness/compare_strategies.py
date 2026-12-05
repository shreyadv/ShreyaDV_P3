"""How much do customers overpay under the strategies commercial engines use?

Prices the SAME carts three ways, through the real engine (eligibility,
allocation, stackable layer, order layer and all money invariants are shared);
only the item-layer strategy is swapped:

  priority : apply rules one by one in rank order, each as often as it fits,
             first rule to claim an exclusivity group keeps it. This is the
             rank/sort-order model of commercetools cart discounts, Salesforce
             B2C rank, Oracle stacking-rule priority.
  greedy   : repeatedly take the single biggest saving available.
  optimal  : this engine's branch-and-bound search.

    python -m harness.compare_strategies            # 300 realistic carts + the 40 golden carts
"""
from __future__ import annotations

import random
import sys
from contextlib import contextmanager

import app.pricing.engine as engine
from app.pricing.compiler import compile_ruleset
from app.pricing.engine import CartLine, PricingContext, price_cart
from app.pricing.rules import parse_ruleset
from app.pricing.search import SearchResult, _Solver, options_for
from harness.datagen import cart, ruleset
from harness.golden_cases import CASES

_STATS = {"components": 1, "pruned_by_bound": 0, "pruned_by_transposition": 0,
          "truncated_option_steps": 0, "fill_group_fallbacks": 0}


def _result(plan, value) -> SearchResult:
    return SearchResult(saving=sum(p[2] for p in plan), value=value, applications=[p[:3] for p in plan],
                        fill=[], greedy_saving=0, greedy_value=0, stats=dict(_STATS))


def priority_solve(prices, counts, rules, budget=0, cache=None, stack=None, cap=None):
    stack = tuple(stack) if stack is not None else ((),) * len(prices)
    left, locks, plan, value = list(counts), {}, [], 0
    for r in rules:  # canonical order = priority desc, id asc
        if r.group is not None and locks.get(r.group, r.id) != r.id:
            continue
        apps = 0
        while r.max_apps is None or apps < r.max_apps:
            opts, _ = options_for(r, tuple(left), tuple(prices), stack)
            if cap is not None:
                opts = [o for o in opts if value + o.value <= cap]
            if not opts:
                break
            o = opts[0]
            for c in o.consumption:
                left[c] -= 1
            plan.append((r.id, o.consumption, o.saving, o.value))
            value += o.value
            apps += 1
            if r.group is not None:
                locks[r.group] = r.id
    return _result(plan, value)


def greedy_solve(prices, counts, rules, budget=0, cache=None, stack=None, cap=None):
    s = _Solver(prices, counts, rules, budget=1, stack=stack, cap=cap)
    value, plan = s.greedy()
    return _result(plan, value)


@contextmanager
def strategy(solve_fn):
    original = engine.solve
    engine.solve = solve_fn
    try:
        yield
    finally:
        engine.solve = original


def compare(snap, carts) -> dict:
    out = {}
    totals = {}
    for name, fn in (("priority", priority_solve), ("greedy", greedy_solve), ("optimal", None)):
        if fn is None:
            totals[name] = [price_cart(snap, c, ctx)["total"] for c, ctx in carts]
        else:
            with strategy(fn):
                totals[name] = [price_cart(snap, c, ctx)["total"] for c, ctx in carts]
    best = totals["optimal"]
    for name in ("priority", "greedy"):
        over = [t - b for t, b in zip(totals[name], best)]
        assert min(over) >= 0, f"{name} beat the optimum: search bug"
        worse = [o for o in over if o > 0]
        paid = sum(best)
        out[name] = {
            "carts_overcharged": len(worse),
            "of": len(over),
            "share": round(100 * len(worse) / len(over), 1),
            "overcharge_total": sum(over),
            "overcharge_pct_of_spend": round(100 * sum(over) / paid, 2) if paid else 0,
            "max_overcharge": max(over),
        }
    return out


def _fmt(label, r):
    for name in ("priority", "greedy"):
        x = r[name]
        print(f"  {label:9} {name:8}: {x['carts_overcharged']:3}/{x['of']} carts overcharged ({x['share']}%), "
              f"extra {x['overcharge_total']} minor units = {x['overcharge_pct_of_spend']}% of spend, "
              f"worst cart +{x['max_overcharge']}")


def main() -> int:
    snap = compile_ruleset(1, parse_ruleset(ruleset()))
    rnd = random.Random(2024)
    realistic = [([CartLine(**l) for l in cart(rnd)["lines"]], PricingContext()) for _ in range(300)]
    print("Customers' overpayment vs. this engine (same carts, same rules, same money arithmetic):")
    _fmt("realistic", compare(snap, realistic))
    gold = {}
    for c in CASES:  # each golden cart has its own rule set
        s = compile_ruleset(1, parse_ruleset({"rules": c["rules"]}))
        ctx = PricingContext("golden", (c["customer"] or {}).get("visit_number"), tuple(c["already_redeemed"])) \
            if c["customer"] is not None else PricingContext()
        r = compare(s, [([CartLine(**l) for l in c["lines"]], ctx)])
        for k, v in r.items():
            g = gold.setdefault(k, {"carts_overcharged": 0, "of": 0, "overcharge_total": 0, "max_overcharge": 0, "paid": 0})
            g["carts_overcharged"] += v["carts_overcharged"]
            g["of"] += 1
            g["overcharge_total"] += v["overcharge_total"]
            g["max_overcharge"] = max(g["max_overcharge"], v["max_overcharge"])
    for k, g in gold.items():
        g["share"] = round(100 * g["carts_overcharged"] / g["of"], 1)
        g["overcharge_pct_of_spend"] = "-"
    _fmt("golden", gold)
    return 0


if __name__ == "__main__":
    sys.exit(main())
