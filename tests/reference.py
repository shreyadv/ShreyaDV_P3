"""Independent brute-force pricer used ONLY by tests.

Written separately from app/pricing/search.py on purpose: it works on
concrete units (no classes, no bounds, no transposition table, no greedy
seed) and tries every possible set of applications. Exponential, so only
usable on tiny carts, which is exactly what the property tests generate.
"""
from __future__ import annotations

import itertools
from functools import lru_cache

from app.pricing.rules import Bundle, BuyXGetY, FixedOff, OrderThreshold, PercentOff, parse_ruleset


def brute_force_total(rules: dict, lines: list[dict], customer_id=None, visit_number=None, blocked=()) -> int:
    doc = parse_ruleset(rules)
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

    item_rules = [r for r in doc.rules if not isinstance(r, OrderThreshold) and eligible(r)]
    order_rules = sorted((r for r in doc.rules if isinstance(r, OrderThreshold) and eligible(r)),
                         key=lambda r: (-r.priority, r.id))

    def applications(r, remaining: tuple[int, ...]):
        """Yield (units used, saving) for every single application of r."""
        if isinstance(r, (PercentOff, FixedOff)):
            for i in remaining:
                p, sku, cat = units[i]
                if r.target.matches(sku, cat):
                    s = r.unit_saving(p)
                    if s > 0:
                        yield (i,), s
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
                    yield combo, best_free
        elif isinstance(r, Bundle):
            slots = [c.target for c in r.components for _ in range(c.qty)]
            for combo in itertools.combinations(remaining, len(slots)):
                if any(
                    all(t.matches(units[i][1], units[i][2]) for i, t in zip(perm, slots))
                    for perm in itertools.permutations(combo)
                ):
                    s = sum(units[i][0] for i in combo) - r.bundle_price
                    if s > 0:
                        yield combo, s

    def best_items(blocked_groups: frozenset) -> int:
        rules = [r for r in item_rules if r.exclusivity_group not in blocked_groups]

        @lru_cache(maxsize=None)
        def go(remaining: tuple[int, ...], locks: frozenset, used: tuple) -> int:
            best = 0
            lock = dict(locks)
            for k, r in enumerate(rules):
                if r.exclusivity_group and lock.get(r.exclusivity_group, r.id) != r.id:
                    continue
                cap = r.effective_max_applications
                if cap is not None and used[k] >= cap:
                    continue
                for consumed, s in applications(r, remaining):
                    rest = tuple(i for i in remaining if i not in consumed)
                    nl = locks | {(r.exclusivity_group, r.id)} if r.exclusivity_group else locks
                    nu = used[:k] + (used[k] + 1,) + used[k + 1:]
                    best = max(best, s + go(rest, nl, nu))
            return best

        return go(tuple(range(len(units))), frozenset(), (0,) * len(rules))

    best_total = None
    for n in range(len(order_rules) + 1):
        for subset in itertools.combinations(order_rules, n):
            groups = [r.exclusivity_group for r in subset if r.exclusivity_group]
            if len(groups) != len(set(groups)):
                continue
            running = gross - best_items(frozenset(groups))
            for r in sorted(subset, key=lambda r: (-r.priority, r.id)):
                running -= r.discount_on(running)
            best_total = running if best_total is None else min(best_total, running)
    return best_total
