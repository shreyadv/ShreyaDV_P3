"""Exact-sum allocation of an integer amount across weighted parts.

Largest-remainder (Hamilton) method:
  1. every part gets floor(amount * w_i / W)
  2. the few leftover minor units go to the parts with the largest
     fractional remainders; ties go to the LAST part.

Guarantees (property-tested):
  * sum(result) == amount, exactly
  * 0 <= result[i] <= weights[i] whenever amount <= sum(weights)
  * deterministic for the same input
"""
from __future__ import annotations


def spread(amount: int, weights: list[int]) -> list[int]:
    if amount < 0:
        raise ValueError("amount must be >= 0")
    if not weights:
        if amount:
            raise ValueError("cannot spread a non-zero amount over nothing")
        return []
    if any(w < 0 for w in weights):
        raise ValueError("weights must be >= 0")
    total = sum(weights)
    if total == 0:
        # Nothing to weight by: split evenly (still exact).
        weights = [1] * len(weights)
        total = len(weights)

    base = [amount * w // total for w in weights]
    remainders = [amount * w % total for w in weights]
    leftover = amount - sum(base)
    # Largest remainder first; on a tie the later index wins.
    order = sorted(range(len(weights)), key=lambda i: (-remainders[i], -i))
    for i in order[:leftover]:
        base[i] += 1
    return base
