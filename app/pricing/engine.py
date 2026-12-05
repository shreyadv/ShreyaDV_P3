"""Price a cart under ONE compiled rule-set snapshot. Pure function: no I/O,
no clock, no randomness -> the same input always gives the same output,
which is what makes /replay and the 1,000-run determinism test possible.

Layers
  1. eligibility  : conditions (nth visit), customer limits, gross thresholds
  2. order layer  : enumerate the order-rule choices that matter (exclusivity
                    groups with order rules, optional net-threshold rules)
  3. item layer   : branch-and-bound search (search.py) for the best set of
                    non-stackable item applications, given that choice. A
                    chosen net-threshold rule becomes a cap on the search
  4. stack layer  : stackable percent rules on each unit's remaining price
  5. allocation   : map classes back to concrete units, spread every saving
                    to lines with the exact largest-remainder method
  6. trace        : applied rules, units, savings, rejected rules + reasons

Why the layers can be optimised separately: for a fixed order-layer choice
the final total only falls as the item layer's value rises (order discounts
are monotone), so "maximise item value" is the right objective; gross
thresholds do not depend on the item layer at all, and net thresholds are
handled exactly as a cap on it.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field

from .compiler import CompiledRuleSet, rule_sort_key
from .rules import Bundle, BuyXGetY, FixedOff, OrderThreshold, PercentOff, pct_of
from .search import BUNDLE, BXGY, UNIT, SRule, final_price, options_for, solve, unit_order
from .spread import spread

ENGINE_VERSION = "1.2"  # bump when pricing semantics change; stored with every quote
DEFAULT_NODE_BUDGET = 3_000
MAX_ORDER_COMBOS = 1024


@dataclass(frozen=True)
class CartLine:
    line_id: str
    sku: str
    category: str
    unit_price: int
    qty: int


@dataclass(frozen=True)
class PricingContext:
    customer_id: str | None = None
    visit_number: int | None = None
    # Customer-limited offers this customer may NOT use (already claimed in
    # the window, or lost the race at order time). Stored with the quote so a
    # replay sees exactly the same facts.
    blocked_offers: tuple[str, ...] = ()


@dataclass
class _Unit:
    uid: str
    line: int
    price: int
    sku: str
    category: str
    discount: int = 0
    rule: str | None = None
    stacked: dict = field(default_factory=dict)


def _roles(rule) -> list:
    if isinstance(rule, (PercentOff, FixedOff)):
        return [rule.target]
    if isinstance(rule, BuyXGetY):
        return [rule.buy, rule.get]
    if isinstance(rule, Bundle):
        return [c.target for c in rule.components]
    return []


def _is_stackable(rule) -> bool:
    return isinstance(rule, PercentOff) and rule.stackable


def _eligibility(rule, ctx: PricingContext, gross: int) -> str | None:
    if rule.conditions.nth_visit is not None and ctx.visit_number != rule.conditions.nth_visit:
        return f"condition_not_met:nth_visit(visit={ctx.visit_number},needs={rule.conditions.nth_visit})"
    if rule.limit is not None:
        if not ctx.customer_id:
            return "customer_limit:requires_customer_id"
        if rule.id in ctx.blocked_offers:
            return f"customer_limit:already_redeemed_within_{rule.limit.once_per_days}_days"
    # A net subtotal can never exceed the gross one, so this check is final for both kinds.
    if isinstance(rule, OrderThreshold) and gross < rule.min_subtotal:
        return f"threshold_not_met(gross={gross},needs={rule.min_subtotal})"
    return None


def _build_classes(units: list[_Unit], lines: list[CartLine], rules: list) -> tuple[list[tuple], list[list[int]]]:
    """Merge interchangeable units: same price and same role eligibility
    (stackable rules included, so every unit of a class has the same stack).
    Eligibility is computed once per LINE (all units of a line are identical)."""
    roles_per_rule = [_roles(r) for r in rules]
    line_sig = []
    for line in lines:
        roles = tuple(t.matches(line.sku, line.category) for roles in roles_per_rule for t in roles)
        line_sig.append((line.unit_price, roles) if any(roles) else None)
    sig_to_class: dict[tuple, int] = {}
    members: list[list[int]] = []
    sigs: list[tuple] = []
    for idx, u in enumerate(units):
        sig = line_sig[u.line]
        if sig is None:
            continue  # no item rule can touch this unit
        c = sig_to_class.get(sig)
        if c is None:
            c = len(members)
            sig_to_class[sig] = c
            members.append([])
            sigs.append(sig)
        members[c].append(idx)
    return sigs, members


def _project(rule, units: list[_Unit], members: list[list[int]], class_stack) -> SRule:
    reps = [units[m[0]] for m in members]
    prices = [u.price for u in reps]
    common = dict(id=rule.id, group=rule.exclusivity_group, max_apps=rule.effective_max_applications)
    if isinstance(rule, (PercentOff, FixedOff)):
        sav = tuple(rule.unit_saving(p) if rule.target.matches(u.sku, u.category) else 0 for u, p in zip(reps, prices))
        val = tuple(final_price(p, st) - final_price(p - s, st) for p, s, st in zip(prices, sav, class_stack))
        return SRule(kind=UNIT, unit_saving=sav, unit_value=val, **common)
    if isinstance(rule, BuyXGetY):
        return SRule(
            kind=BXGY,
            buy_ok=tuple(rule.buy.matches(u.sku, u.category) for u in reps),
            get_ok=tuple(rule.get.matches(u.sku, u.category) for u in reps),
            x=rule.buy_qty,
            y=rule.get_qty,
            **common,
        )
    return SRule(
        kind=BUNDLE,
        comp_ok=tuple(tuple(c.target.matches(u.sku, u.category) for u in reps) for c in rule.components),
        comp_qty=tuple(c.qty for c in rule.components),
        bundle_price=rule.bundle_price,
        **common,
    )


def price_cart(
    snapshot: CompiledRuleSet,
    lines: list[CartLine],
    ctx: PricingContext,
    node_budget: int = DEFAULT_NODE_BUDGET,
) -> dict:
    # ---- units
    units: list[_Unit] = []
    per_sku: dict[str, int] = {}
    for li, line in enumerate(lines):
        for _ in range(line.qty):
            per_sku[line.sku] = per_sku.get(line.sku, 0) + 1
            units.append(_Unit(f"{line.sku}#{per_sku[line.sku]}", li, line.unit_price, line.sku, line.category))
    gross = sum(line.unit_price * line.qty for line in lines)

    # ---- 1. eligibility
    item_cands = snapshot.candidate_item_rules(lines)
    order_cands = list(snapshot.order_rules)
    rejected: dict[str, str] = {}
    item_ok, order_ok = [], []
    for r in item_cands + order_cands:
        why = _eligibility(r, ctx, gross)
        if why:
            rejected[r.id] = why
        elif r.is_order_level:
            order_ok.append(r)
        else:
            item_ok.append(r)

    ns_ok = [r for r in item_ok if not _is_stackable(r)]
    stack_ok = [r for r in item_ok if _is_stackable(r)]  # canonical order
    line_stack = [tuple(r.bps for r in stack_ok if r.target.matches(l.sku, l.category)) for l in lines]
    sigs, members = _build_classes(units, lines, ns_ok + stack_ok)
    prices = [s[0] for s in sigs]
    counts = [len(m) for m in members]
    class_stack = [line_stack[units[m[0]].line] for m in members]
    srules_all = [_project(r, units, members, class_stack) for r in ns_ok]
    # Item total if no non-stackable promotion applied (stackable ones still do).
    base_total = sum(l.qty * final_price(l.unit_price, line_stack[i]) for i, l in enumerate(lines))

    # ---- 2+3. order-layer enumeration, item-layer search per choice
    grouped: dict[str, list] = {}
    free_order, optional_net = [], []
    for r in order_ok:
        if r.exclusivity_group:
            grouped.setdefault(r.exclusivity_group, []).append(r)
        elif r.threshold_on == "net":
            optional_net.append(r)  # may be worth giving up item discounts for, or not
        else:
            free_order.append(r)  # always applies: can only lower the total
    group_names = sorted(grouped)
    item_groups = {r.exclusivity_group for r in ns_ok if r.exclusivity_group}
    # "No order rule from this group" must be explored when an item rule
    # competes for the group, or when a net rule in it may be unreachable.
    choice_lists = [
        grouped[g] + ([None] if g in item_groups or any(r.threshold_on == "net" for r in grouped[g]) else [])
        for g in group_names
    ]
    if optional_net:
        # Ungrouped net rules only constrain the cart through the HIGHEST
        # threshold taken, and every extra order discount can only lower the
        # total. So for each threshold level take every net rule at or below
        # it: one choice per distinct level instead of 2^n subsets (exact).
        levels = sorted({r.min_subtotal for r in optional_net})
        choice_lists.append([()] + [tuple(r for r in optional_net if r.min_subtotal <= lv) for lv in levels])
    all_combos = 1
    for c in choice_lists:
        all_combos *= len(c)
    combos = list(itertools.islice(itertools.product(*choice_lists), MAX_ORDER_COMBOS)) or [()]

    solved: dict = {}
    component_cache: dict = {}
    best = None
    for combo in combos:
        picked = [r for el in combo for r in (el if isinstance(el, tuple) else ((el,) if el is not None else ()))]
        chosen = sorted(free_order + picked, key=rule_sort_key)
        floors = [r.min_subtotal for r in chosen if r.threshold_on == "net"]
        cap = base_total - max(floors) if floors else None
        if cap is not None and cap < 0:
            continue  # this choice can never meet its net threshold
        blocked_groups = {r.exclusivity_group for r in chosen if r.exclusivity_group}
        srules = [s for s in srules_all if s.group not in blocked_groups]
        ids = frozenset(s.id for s in srules)
        res = solved.get((ids, None))
        if res is None:
            res = solve(prices, counts, srules, budget=node_budget, cache=component_cache, stack=class_stack)
            solved[(ids, None)] = res
        if cap is not None and res.value > cap:
            # The unconstrained best would drop the order below the net
            # threshold: solve the knapsack. (If it fits, it is also the
            # best plan under the cap, so no second search is needed.)
            res = solved.get((ids, cap))
            if res is None:
                res = solve(prices, counts, srules, budget=node_budget, cache=component_cache,
                            stack=class_stack, cap=cap)
                solved[(ids, cap)] = res
        running = base_total - res.value
        order_applied = []
        for r in chosen:
            d = r.discount_on(running)
            if d > 0:
                order_applied.append((r, d))
                running -= d
        if best is None or running < best[0]:  # strict: first combo wins ties
            best = (running, res, order_applied)

    total, res, order_applied = best
    item_final = base_total - res.value

    # ---- 4. allocation to concrete units and lines
    queues = [list(m) for m in members]
    applied_units: dict[str, list[str]] = {}
    applied_saving: dict[str, int] = {}
    applied_count: dict[str, int] = {}

    def take(c: int) -> _Unit:
        return units[queues[c].pop(0)]

    for rule_id, consumption, saving in res.applications:
        # same unit order the search used to value this application
        us = [take(c) for c in unit_order(consumption, prices, class_stack)]
        for u, share in zip(us, spread(saving, [u.price for u in us])):
            u.discount += share
            u.rule = rule_id
        applied_units.setdefault(rule_id, []).extend(u.uid for u in us)
        applied_saving[rule_id] = applied_saving.get(rule_id, 0) + saving
        applied_count[rule_id] = applied_count.get(rule_id, 0) + 1
    for rule_id, c, n, per_unit in res.fill:
        for _ in range(n):
            u = take(c)
            u.discount += per_unit
            u.rule = rule_id
            applied_units.setdefault(rule_id, []).append(u.uid)
            applied_saving[rule_id] = applied_saving.get(rule_id, 0) + per_unit
            applied_count[rule_id] = applied_count.get(rule_id, 0) + 1

    # ---- stack layer: each unit's stackable percentages on its remaining price
    stack_units: dict[str, list[str]] = {}
    stack_saving: dict[str, int] = {}
    for u in units:
        stack_rules = [r for r in stack_ok if r.target.matches(u.sku, u.category)]
        remaining = u.price - u.discount
        for r in stack_rules:
            d = pct_of(remaining, r.bps)
            if d:
                u.stacked[r.id] = d
                remaining -= d
                stack_units.setdefault(r.id, []).append(u.uid)
                stack_saving[r.id] = stack_saving.get(r.id, 0) + d
    if sum(u.price - u.discount - sum(u.stacked.values()) for u in units) != item_final:
        raise RuntimeError("internal: item allocation does not match the searched value")

    n_lines = len(lines)
    item_disc = [0] * n_lines
    line_rules: list[dict[str, int]] = [dict() for _ in range(n_lines)]
    for u in units:
        if u.discount:
            item_disc[u.line] += u.discount
            line_rules[u.line][u.rule] = line_rules[u.line].get(u.rule, 0) + u.discount
        for rid, d in u.stacked.items():
            item_disc[u.line] += d
            line_rules[u.line][rid] = line_rules[u.line].get(rid, 0) + d
    net = [lines[i].unit_price * lines[i].qty - item_disc[i] for i in range(n_lines)]
    order_disc = [0] * n_lines
    order_trace = []
    for r, d in order_applied:
        shares = spread(d, net)
        for i, s in enumerate(shares):
            net[i] -= s
            order_disc[i] += s
            if s:
                line_rules[i][r.id] = line_rules[i].get(r.id, 0) + s
        order_trace.append(
            {"rule": r.id, "kind": r.kind, "saving": d, "lines": {lines[i].line_id: s for i, s in enumerate(shares) if s}}
        )

    # ---- 5. trace
    applied_ids = set(applied_saving) | set(stack_saving) | {r.id for r, _ in order_applied}
    group_winner: dict[str, str] = {}
    for rid in sorted(applied_ids):
        g = snapshot.rules[rid].exclusivity_group
        if g:
            group_winner.setdefault(g, rid)
    full_counts = tuple(counts)
    for r in item_ok + order_ok:
        if r.id in applied_ids:
            continue
        g = r.exclusivity_group
        if g and g in group_winner:
            rejected[r.id] = f"exclusive_with:{group_winner[g]}"
        elif r.is_order_level and r.threshold_on == "net" and item_final < r.min_subtotal:
            rejected[r.id] = f"threshold_not_met(net={item_final},needs={r.min_subtotal})"
        elif _is_stackable(r) or (not r.is_order_level and not any(
            options_for(s, full_counts, tuple(prices), class_stack)[0] for s in srules_all if s.id == r.id
        )):
            rejected[r.id] = "not_applicable_to_cart"
        else:
            rejected[r.id] = "worse_total"

    item_rules_sorted = sorted((snapshot.rules[i] for i in applied_saving), key=rule_sort_key)
    applied = [
        {
            "rule": r.id,
            "kind": r.kind,
            "applications": applied_count[r.id],
            "units": applied_units[r.id],
            "saving": applied_saving[r.id],
        }
        for r in item_rules_sorted
    ] + [
        {
            "rule": r.id,
            "kind": r.kind,
            "stackable": True,
            "applications": len(stack_units[r.id]),
            "units": stack_units[r.id],
            "saving": stack_saving[r.id],
        }
        for r in stack_ok if r.id in stack_saving
    ] + order_trace
    rejected_list = [
        {"rule": rid, "reason": rejected[rid]}
        for rid in sorted(rejected, key=lambda i: rule_sort_key(snapshot.rules[i]))
    ]

    out_lines = []
    for i, line in enumerate(lines):
        out_lines.append(
            {
                "line_id": line.line_id,
                "sku": line.sku,
                "qty": line.qty,
                "unit_price": line.unit_price,
                "gross": line.unit_price * line.qty,
                "item_discount": item_disc[i],
                "order_discount": order_disc[i],
                "net": net[i],
                "discounts": dict(sorted(line_rules[i].items())),
            }
        )

    item_total = sum(item_disc)
    order_total = sum(order_disc)
    return {
        "version": snapshot.version,
        "engine": ENGINE_VERSION,
        "ruleset_checksum": snapshot.checksum,
        "gross": gross,
        "item_discount": item_total,
        "order_discount": order_total,
        "total_discount": item_total + order_total,
        "total": total,
        "lines": out_lines,
        "trace": {
            "version": snapshot.version,
            "applied": applied,
            "rejected": rejected_list,
            "search": {
                "candidate_rules": len(item_cands) + len(order_cands),
                "rules_in_set": len(snapshot.rules),
                "unit_classes": len(members),
                "nodes": res.nodes,
                # exact=False if the node budget or the per-step option cap cut
                # the search short: the answer is then the best found, which
                # is never worse than greedy (greedy seeds the search).
                # Every bound or fallback in the search must show up here.
                "exact": not res.exhausted
                and res.stats["truncated_option_steps"] == 0
                and res.stats["fill_group_fallbacks"] == 0
                and all_combos <= MAX_ORDER_COMBOS,
                "order_layer_combinations": all_combos,
                "budget_exhausted": res.exhausted,
                "item_saving": res.saving,
                "item_value": res.value,
                "stacked_saving": sum(stack_saving.values()),
                "greedy_item_saving": res.greedy_saving,
                "greedy_item_value": res.greedy_value,
                **res.stats,
            },
        },
    }


def outcome(result: dict) -> dict:
    """The auditable part of a priced result: everything except the search
    diagnostics (node counts etc.), which may legitimately differ between
    engine builds without changing a single price."""
    trace = {k: v for k, v in result["trace"].items() if k != "search"}
    return {**result, "trace": trace}
