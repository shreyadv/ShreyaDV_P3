"""Static checks on a rule set, run on every draft and publish.

These are WARNINGS for the marketer, not errors: a rule set with warnings can
still be published, but a reviewer sees them before approving.
"""
from __future__ import annotations

from .rules import FixedOff, OrderThreshold, PercentOff, RuleSetDoc


def _key_without_id(rule) -> str:
    d = rule.model_dump(mode="json")
    d.pop("id", None)
    d.pop("name", None)
    return repr(sorted(d.items()))


def lint(doc: RuleSetDoc) -> list[dict]:
    out: list[dict] = []
    rules = list(doc.rules)

    # 1. Exact duplicates (same everything except id/name): one is redundant.
    seen: dict[str, str] = {}
    for r in rules:
        k = _key_without_id(r)
        if k in seen:
            out.append({"rule": r.id, "code": "duplicate", "message": f"identical to {seen[k]}"})
        else:
            seen[k] = r.id

    # 2. Shadowed per-unit rules: same kind, same target, same exclusivity
    #    group, same conditions/limits, strictly smaller saving on EVERY unit.
    #    The weaker one can never be chosen.
    per_unit = [r for r in rules if isinstance(r, (PercentOff, FixedOff)) and r.exclusivity_group]
    for a in per_unit:
        for b in per_unit:
            if a is b or type(a) is not type(b) or a.exclusivity_group != b.exclusivity_group:
                continue
            if (a.target, a.conditions, a.limit, a.max_applications) != (b.target, b.conditions, b.limit, b.max_applications):
                continue
            weaker = (a.bps < b.bps) if isinstance(a, PercentOff) else (a.amount < b.amount)
            if weaker:
                out.append({"rule": a.id, "code": "never_applies",
                            "message": f"shadowed by {b.id} (same group and target, always a smaller saving)"})
                break

    for r in rules:
        # 3. Free goods with no limit.
        if isinstance(r, PercentOff) and r.bps == 10_000 and r.limit is None and r.max_applications is None:
            out.append({"rule": r.id, "code": "unlimited_free",
                        "message": "100% off with no limit or max_applications: every qualifying unit is free"})
        # 4. Order discount bigger than the threshold that unlocks it.
        if isinstance(r, OrderThreshold) and r.amount is not None and 0 < r.min_subtotal < r.amount:
            out.append({"rule": r.id, "code": "discount_exceeds_threshold",
                        "message": f"amount {r.amount} is more than min_subtotal {r.min_subtotal}"})

    return sorted(out, key=lambda w: (w["rule"], w["code"]))
