"""Independent brute-force pricer used ONLY by tests.

Written separately from app/pricing/search.py on purpose: it works on
concrete units (no classes, no bounds, no transposition table, no greedy
seed, no components) and enumerates EVERY achievable set of applications.
Exponential, so only usable on tiny carts, which is exactly what the
property tests generate.

Semantics it encodes (the specification the engine must match):
  * each unit: at most one non-stackable item promotion
  * a deal's saving is spread over its units by price (largest remainder),
    units ordered by (price, stackable percentages) first
  * then each unit's stackable percentages, in (priority desc, id) order,
    compound on its remaining price, rounded half-up
  * order rules after that, in (priority desc, id) order; gross thresholds
    on the gross subtotal, net thresholds on the item total after all of the above
"""
from __future__ import annotations

import itertools
from functools import lru_cache

from app.pricing.rules import Bundle, BuyXGetY, FixedOff, OrderThreshold, PercentOff, parse_ruleset, pct_of
from app.pricing.spread import spread


def _f(x: int, stack: tuple[int, ...]) -> int:
    for b in stack:
        x -= pct_of(x, b)
    return x


def brute_force_total(rules: dict, lines: list[dict], customer_id=None, visit_number=None, blocked=()) -> int:
    doc = parse_ruleset(rules)
    canon = lambda r: (-r.priority, r.id)  # noqa: E731
    units = []
    for line in lines:
        units += [(line["unit_price"], line["sku"], line.get("category", ""))] * line["qty"]
    gross = sum(u[0] for u in units)

    def eligible(r) -> bool:
        if r.conditions.nth_visit is not None and visit_number != r.conditions.nth_visit:
            return False
        if r.limit is not None and (not customer_id or r.id in blocked):
            return False
        if isinstance(r, OrderThreshold) and gross < r.min_subtotal:
            return False
        return True

    ok = [r for r in doc.rules if eligible(r)]
    stackable = sorted((r for r in ok if isinstance(r, PercentOff) and r.stackable), key=canon)
    item_rules = [r for r in ok if not isinstance(r, OrderThreshold) and r not in stackable]
    order_rules = sorted((r for r in ok if isinstance(r, OrderThreshold)), key=canon)
    stack = [tuple(r.bps for r in stackable if r.target.matches(u[1], u[2])) for u in units]
    base = sum(_f(u[0], stack[i]) for i, u in enumerate(units))

    def value_of(consumed, saving) -> int:
        order = sorted(consumed, key=lambda i: (units[i][0], stack[i]))
        shares = spread(saving, [units[i][0] for i in order])
        return sum(_f(units[i][0], stack[i]) - _f(units[i][0] - s, stack[i]) for i, s in zip(order, shares))

    def applications(r, remaining: tuple[int, ...]):
        """Yield (units used, value) for every single application of r."""
        if isinstance(r, (PercentOff, FixedOff)):
            for i in remaining:
                p, sku, cat = units[i]
                if r.target.matches(sku, cat):
                    s = r.unit_saving(p)
                    if s > 0:
                        yield (i,), value_of((i,), s)
        elif isinstance(r, BuyXGetY):
            for combo in itertools.combinations(remaining, r.buy_qty + r.get_qty):
                best_free = None
                for free in itertools.combinations(combo, r.get_qty):
                    paid = [i for i in combo if i not in free]
                    if all(r.get.matches(units[i][1], units[i][2]) for i in free) and all(
                        r.buy.matches(units[i][1], units[i][2]) for i in paid
                    ):
                        f = sum(units[i][0] for i in free)
                        best_free = f if best_free is None else min(best_free, f)  # cheapest free
                if best_free:
                    yield combo, value_of(combo, best_free)
        elif isinstance(r, Bundle):
            slots = [c.target for c in r.components for _ in range(c.qty)]
            for combo in itertools.combinations(remaining, len(slots)):
                if any(
                    all(t.matches(units[i][1], units[i][2]) for i, t in zip(perm, slots))
                    for perm in itertools.permutations(combo)
                ):
                    s = sum(units[i][0] for i in combo) - r.bundle_price
                    if s > 0:
                        yield combo, value_of(combo, s)

    def achievable_values(blocked_groups: frozenset) -> frozenset:
        rules = [r for r in item_rules if r.exclusivity_group not in blocked_groups]

        @lru_cache(maxsize=None)
        def go(remaining: tuple[int, ...], locks: frozenset, used: tuple) -> frozenset:
            out = {0}  # stopping here is always allowed
            lock = dict(locks)
            for k, r in enumerate(rules):
                if r.exclusivity_group and lock.get(r.exclusivity_group, r.id) != r.id:
                    continue
                cap = r.effective_max_applications
                if cap is not None and used[k] >= cap:
                    continue
                for consumed, v in applications(r, remaining):
                    rest = tuple(i for i in remaining if i not in consumed)
                    nl = locks | {(r.exclusivity_group, r.id)} if r.exclusivity_group else locks
                    nu = used[:k] + (used[k] + 1,) + used[k + 1:]
                    out |= {v + w for w in go(rest, nl, nu)}
            return frozenset(out)

        return go(tuple(range(len(units))), frozenset(), (0,) * len(rules))

    best_total = None
    for n in range(len(order_rules) + 1):
        for subset in itertools.combinations(order_rules, n):
            groups = [r.exclusivity_group for r in subset if r.exclusivity_group]
            if len(groups) != len(set(groups)):
                continue
            floors = [r.min_subtotal for r in subset if r.threshold_on == "net"]
            cap = base - max(floors) if floors else None
            values = [v for v in achievable_values(frozenset(groups)) if cap is None or v <= cap]
            if not values:
                continue
            running = base - max(values)
            for r in subset:  # already in canonical order
                running -= r.discount_on(running)
            best_total = running if best_total is None else min(best_total, running)
    return best_total
