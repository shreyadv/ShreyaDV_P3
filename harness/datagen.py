"""Deterministic data generator: a catalog, a 500-rule set, and realistic carts.

Seeded, so every run (and every replica) sees the same data.
"""
from __future__ import annotations

import functools
import random

N_CATEGORIES = 40
N_SKUS = 2_000


@functools.lru_cache(maxsize=4)
def catalog(seed: int = 7) -> tuple[dict, ...]:
    rnd = random.Random(seed)
    items = []
    for i in range(N_SKUS):
        items.append(
            {
                "sku": f"sku{i:04d}",
                "category": f"cat{i % N_CATEGORIES:02d}",
                "unit_price": rnd.choice([99, 149, 199, 249, 299, 399, 499, 599, 799, 999, 1299, 1999, 2499]),
            }
        )
    return tuple(items)


def ruleset(n_rules: int = 500, seed: int = 11, tag: str = "") -> dict:
    """A realistic 500-rule set: mostly SKU-specific item promotions, some
    category-wide ones, buy-X-get-Y, bundles, a few order thresholds.
    ~25% of rules sit in 60 exclusivity groups."""
    rnd = random.Random(seed)
    cat = catalog()
    skus = lambda lo, hi: sorted({rnd.choice(cat)["sku"] for _ in range(rnd.randint(lo, hi))})  # noqa: E731
    cats = lambda: f"cat{rnd.randint(0, N_CATEGORIES - 1):02d}"  # noqa: E731
    rules = []
    for i in range(n_rules):
        base = {"id": f"R{i:03d}{tag}", "priority": rnd.randint(0, 9)}
        if rnd.random() < 0.25:
            base["exclusivity_group"] = f"G{rnd.randint(0, 59):02d}"
        roll = rnd.random()
        if roll < 0.45:
            rules.append({**base, "kind": "percent_off", "target": {"skus": skus(1, 8)},
                          "percent": rnd.choice([5, 10, 15, 20, 25, 30, 40])})
        elif roll < 0.60:
            rules.append({**base, "kind": "fixed_off", "target": {"skus": skus(1, 8)},
                          "amount": rnd.choice([20, 50, 100, 150])})
        elif roll < 0.70:
            rules.append({**base, "kind": "percent_off", "target": {"categories": [cats()]},
                          "percent": rnd.choice([5, 10, 15])})
        elif roll < 0.82:
            buy = {"categories": [cats()]} if rnd.random() < 0.3 else {"skus": skus(2, 6)}
            get = buy if rnd.random() < 0.5 else {"skus": skus(1, 4)}
            rules.append({**base, "kind": "buy_x_get_y", "buy": buy, "get": get,
                          "buy_qty": rnd.randint(1, 3), "get_qty": 1})
        elif roll < 0.93:
            comps = [{"target": {"skus": skus(2, 8)}, "qty": 1} for _ in range(rnd.randint(2, 3))]
            rules.append({**base, "kind": "bundle", "components": comps,
                          "bundle_price": rnd.choice([499, 999, 1499, 1999])})
        elif roll < 0.97:
            body = {"percent": rnd.choice([5, 10])} if rnd.random() < 0.5 else {"amount": rnd.choice([200, 500])}
            rules.append({**base, "kind": "order_threshold", "min_subtotal": rnd.choice([5000, 10000, 20000]),
                          "threshold_on": rnd.choice(["gross", "net"]), **body})
        else:  # stackable category discount (no group: stackable rules cannot have one)
            base.pop("exclusivity_group", None)
            rules.append({**base, "kind": "percent_off", "target": {"categories": [cats()]},
                          "percent": rnd.choice([3, 5]), "stackable": True})
    # one customer-limited offer that every identified customer can hit
    rules.append({"id": f"ONCE30{tag}", "kind": "order_threshold", "min_subtotal": 0, "amount": 300,
                  "limit": {"once_per_days": 30}, "priority": 5})
    return {"rules": rules}


def cart(rnd: random.Random, n_lines: int = 30, customer: str | None = None) -> dict:
    cat = catalog()
    picks = rnd.sample(cat, n_lines)
    body = {
        "branch_id": f"B{rnd.randint(1, 50)}",
        "lines": [
            {"line_id": f"L{i}", "sku": p["sku"], "category": p["category"], "unit_price": p["unit_price"],
             "qty": rnd.randint(1, 3)}
            for i, p in enumerate(picks)
        ],
    }
    if customer:
        body["customer"] = {"id": customer, "visit_number": rnd.randint(1, 6)}
    return body
