"""Best-price search over item-level promotions (the hard core).

Problem
-------
Each cart unit may be used by at most one item-level promotion. Pick the
set of promotion applications that maximises total item saving, subject to:
  * exclusivity groups: at most one rule per group in the whole cart
  * max applications per rule (customer-limited offers: 1)
Greedy ("take the biggest saving first") is wrong on adversarial carts, e.g.
"buy 2 shirts get a cap free" (save 1000) vs "40% off shirts" (save 1600).

Model
-----
* Identical units are merged into CLASSES: same price and same eligibility for
  every candidate rule role. The search works on class COUNTS, not on unit ids,
  which removes the huge symmetry between interchangeable units.
* Rules split in two:
    - FILL rules: per-unit percent/fixed rules with no application cap. Units
      are independent for these, so after all other decisions every leftover
      unit simply takes its best allowed fill rule. This is solved exactly at
      each leaf instead of being branched on.
    - COMPLEX rules: buy-X-get-Y, bundles, and capped per-unit rules. These are
      branched on one application at a time.

Search: depth-first branch-and-bound
-------------------------------------
* Rules are visited in canonical order (priority desc, id asc). At rule i we
  either apply one more application (each distinct way of choosing unit
  classes is a branch, best saving first) and stay on i, or move on to i+1.
* Upper bound: every unit still in the cart can contribute at most its best
  "per-unit share" over the rules that are still reachable (an application's
  saving divided evenly over the units it consumes). If
  saving_so_far + bound <= best_found, the subtree cannot win and is pruned.
* Transposition table: the same (rule, remaining counts, group locks, uses)
  state is reached through different orders of the same applications. If we
  already arrived there with at least as much saving, the rest is identical,
  so the subtree is pruned.
* Determinism: the search order is fixed and the incumbent is only replaced
  on a STRICT improvement, so the first optimum in canonical order wins.
  That gives the tie-break "higher priority, then lower rule id". The safety
  limit is a NODE budget, not a wall-clock timeout, so even a truncated search
  returns the same answer on every machine and every run.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field

UNIT, BXGY, BUNDLE = "unit", "bxgy", "bundle"
MAX_FILL_GROUP_COMBOS = 256


@dataclass(frozen=True)
class SRule:
    """A candidate rule projected onto the cart's unit classes."""

    id: str
    group: str | None
    kind: str
    max_apps: int | None
    unit_saving: tuple[int, ...] = ()  # UNIT: saving per unit of each class
    buy_ok: tuple[bool, ...] = ()  # BXGY
    get_ok: tuple[bool, ...] = ()
    x: int = 0
    y: int = 0
    comp_ok: tuple[tuple[bool, ...], ...] = ()  # BUNDLE
    comp_qty: tuple[int, ...] = ()
    bundle_price: int = 0

    @property
    def is_fill(self) -> bool:
        return self.kind == UNIT and self.max_apps is None


@dataclass(frozen=True)
class Option:
    consumption: tuple[int, ...]  # class index per consumed unit, sorted
    saving: int


@dataclass
class SearchResult:
    saving: int
    applications: list[tuple[str, tuple[int, ...], int]]  # (rule id, classes, saving)
    fill: list[tuple[str, int, int, int]]  # (rule id, class, units, saving per unit)
    nodes: int = 0
    exhausted: bool = False
    greedy_saving: int = 0
    stats: dict = field(default_factory=dict)


# ---------------------------------------------------------------- options


def _multisets(elig: list[int], k: int, avail: list[int]):
    """Non-decreasing tuples of k class indices from `elig` within `avail`."""
    cur: list[int] = []
    used: dict[int, int] = {}

    def rec(start: int, k: int):
        if k == 0:
            yield tuple(cur)
            return
        for j in range(start, len(elig)):
            c = elig[j]
            if avail[c] - used.get(c, 0) > 0:
                cur.append(c)
                used[c] = used.get(c, 0) + 1
                yield from rec(j, k - 1)
                used[c] -= 1
                cur.pop()

    yield from rec(0, k)


def _bxgy_saving(rule: SRule, classes: tuple[int, ...], prices: tuple[int, ...]) -> int | None:
    """Cheapest-free saving for this exact group of units, or None if the
    group cannot be split into `x` buy units and `y` get units."""
    get_only = [c for c in classes if rule.get_ok[c] and not rule.buy_ok[c]]
    buy_only = [c for c in classes if rule.buy_ok[c] and not rule.get_ok[c]]
    both = sorted((c for c in classes if rule.get_ok[c] and rule.buy_ok[c]), key=lambda c: prices[c])
    if len(get_only) > rule.y or len(buy_only) > rule.x:
        return None
    need_free_from_both = rule.y - len(get_only)
    free = [prices[c] for c in get_only] + [prices[c] for c in both[:need_free_from_both]]
    return sum(free)


def options_for(rule: SRule, counts: tuple[int, ...], prices: tuple[int, ...]) -> list[Option]:
    """All distinct ways to apply ONE application of `rule`, best saving first."""
    n = len(counts)
    avail = list(counts)
    found: dict[tuple[int, ...], int] = {}
    if rule.kind == UNIT:
        for c in range(n):
            if counts[c] and rule.unit_saving[c] > 0:
                found[(c,)] = rule.unit_saving[c]
    elif rule.kind == BXGY:
        elig = [c for c in range(n) if counts[c] and (rule.buy_ok[c] or rule.get_ok[c])]
        for ms in _multisets(elig, rule.x + rule.y, avail):
            s = _bxgy_saving(rule, ms, prices)
            if s:
                found[ms] = s
    elif rule.kind == BUNDLE:

        def rec(k: int, chosen: list[int]):
            if k == len(rule.comp_qty):
                key = tuple(sorted(chosen))
                saving = sum(prices[c] for c in key) - rule.bundle_price
                if saving > 0:
                    found[key] = saving
                return
            elig = [c for c in range(n) if rule.comp_ok[k][c] and avail[c] > 0]
            for ms in _multisets(elig, rule.comp_qty[k], avail):
                for c in ms:
                    avail[c] -= 1
                rec(k + 1, chosen + list(ms))
                for c in ms:
                    avail[c] += 1

        rec(0, [])
    return [Option(k, v) for k, v in sorted(found.items(), key=lambda kv: (-kv[1], kv[0]))]


# ---------------------------------------------------------------- bounds


def _share(rule: SRule, prices: tuple[int, ...]) -> list[float]:
    """Upper bound on the saving one unit of each class can earn via `rule`."""
    n = len(prices)
    if rule.kind == UNIT:
        return [float(s) for s in rule.unit_saving]
    if rule.kind == BXGY:
        max_get = max((prices[c] for c in range(n) if rule.get_ok[c]), default=0)
        s = rule.y * max_get / (rule.x + rule.y)
        return [s if (rule.buy_ok[c] or rule.get_ok[c]) else 0.0 for c in range(n)]
    total_units = sum(rule.comp_qty)
    best = 0
    for k, q in enumerate(rule.comp_qty):
        best += q * max((prices[c] for c in range(n) if rule.comp_ok[k][c]), default=0)
    s = max(0.0, (best - rule.bundle_price) / total_units)
    return [s if any(ok[c] for ok in rule.comp_ok) else 0.0 for c in range(n)]


# ---------------------------------------------------------------- solver


class _Solver:
    def __init__(self, prices, counts, rules: list[SRule], budget: int):
        self.prices = tuple(prices)
        self.counts0 = tuple(counts)
        self.n = len(prices)
        self.complex = [r for r in rules if not r.is_fill]
        self.fill = [r for r in rules if r.is_fill]
        self.budget = budget
        self.nodes = 0
        self.pruned_bound = 0
        self.pruned_tt = 0
        self.exhausted = False
        self.best = -1
        self.best_plan: list = []
        self.best_fill: tuple = ()
        self.path: list = []
        self.tt: dict = {}
        self.leaf_cache: dict = {}
        self.opt_cache: dict = {}

        shares_fill = [0.0] * self.n
        for r in self.fill:
            shares_fill = [max(a, b) for a, b in zip(shares_fill, _share(r, self.prices))]
        # suffix[i][c]: best per-unit share over complex[i:] and all fill rules
        self.suffix = [None] * (len(self.complex) + 1)
        self.suffix[len(self.complex)] = shares_fill
        for i in range(len(self.complex) - 1, -1, -1):
            sh = _share(self.complex[i], self.prices)
            self.suffix[i] = [max(a, b) for a, b in zip(self.suffix[i + 1], sh)]

        self.fill_groups: dict[str, list[SRule]] = {}
        self.fill_free: list[SRule] = []
        for r in self.fill:
            if r.group is None:
                self.fill_free.append(r)
            else:
                self.fill_groups.setdefault(r.group, []).append(r)

    # -- leaf: exact assignment of leftover units to fill rules
    def leaf(self, counts, locks):
        key = (counts, locks)
        hit = self.leaf_cache.get(key)
        if hit is not None:
            return hit
        locked = {g for g, _ in locks}
        open_groups = [g for g in sorted(self.fill_groups) if g not in locked]
        choices = [self.fill_groups[g] for g in open_groups]
        combos = 1
        for c in choices:
            combos *= len(c)
        if combos > MAX_FILL_GROUP_COMBOS:
            # Too many conflicting fill groups: pick per group independently.
            # (Documented limit; never hit by realistic rule sets.)
            pick = []
            for opts in choices:
                pick.append(max(opts, key=lambda r: sum(counts[c] * r.unit_saving[c] for c in range(self.n))))
            iterator = [tuple(pick)]
        else:
            iterator = itertools.product(*choices) if choices else [()]

        best_val, best_assign = -1, ()
        for combo in iterator:
            allowed = self.fill_free + list(combo)
            assign = []
            val = 0
            for c in range(self.n):
                if not counts[c]:
                    assign.append(None)
                    continue
                top, top_s = None, 0
                for r in allowed:  # canonical order: strict > keeps the first
                    if r.unit_saving[c] > top_s:
                        top, top_s = r, r.unit_saving[c]
                assign.append((top.id, top_s) if top else None)
                val += counts[c] * top_s
            if val > best_val:
                best_val, best_assign = val, tuple(assign)
        res = (best_val, best_assign)
        self.leaf_cache[key] = res
        return res

    def options(self, i, counts):
        key = (i, counts)
        hit = self.opt_cache.get(key)
        if hit is None:
            hit = options_for(self.complex[i], counts, self.prices)
            self.opt_cache[key] = hit
        return hit

    def dfs(self, i, counts, locks, used, acc):
        self.nodes += 1
        if self.nodes > self.budget:
            self.exhausted = True
            return
        if i == len(self.complex):
            val, assign = self.leaf(counts, locks)
            if acc + val > self.best:
                self.best = acc + val
                self.best_plan = list(self.path)
                self.best_fill = (counts, assign)
            return
        ub = sum(k * s for k, s in zip(counts, self.suffix[i]))
        if acc + ub <= self.best:
            self.pruned_bound += 1
            return
        key = (i, counts, locks, used)
        seen = self.tt.get(key)
        if seen is not None and seen >= acc:
            self.pruned_tt += 1
            return
        self.tt[key] = acc

        rule = self.complex[i]
        group_ok = rule.group is None or all(g != rule.group or rid == rule.id for g, rid in locks)
        if group_ok and (rule.max_apps is None or used < rule.max_apps):
            new_locks = locks
            if rule.group is not None and (rule.group, rule.id) not in locks:
                new_locks = tuple(sorted(locks + ((rule.group, rule.id),)))
            for opt in self.options(i, counts):
                nc = list(counts)
                for c in opt.consumption:
                    nc[c] -= 1
                self.path.append((rule.id, opt.consumption, opt.saving))
                self.dfs(i, tuple(nc), new_locks, used + 1, acc + opt.saving)
                self.path.pop()
                if self.exhausted:
                    return
        self.dfs(i + 1, counts, locks, 0, acc)

    def greedy(self) -> tuple[int, list]:
        """Baseline: repeatedly take the single biggest saving available.
        Used for reporting (harness compares against it) and as the fallback
        plan if the node budget runs out before any better plan is found."""
        counts = list(self.counts0)
        plan: list = []
        locks: dict[str, str] = {}
        used: dict[str, int] = {}
        total = 0
        rules = self.complex + self.fill
        while True:
            best = None
            for r in rules:
                if r.group is not None and locks.get(r.group, r.id) != r.id:
                    continue
                if r.max_apps is not None and used.get(r.id, 0) >= r.max_apps:
                    continue
                opts = options_for(r, tuple(counts), self.prices)
                if opts and (best is None or opts[0].saving > best[1].saving):
                    best = (r, opts[0])
            if best is None:
                return total, plan
            r, opt = best
            for c in opt.consumption:
                counts[c] -= 1
            used[r.id] = used.get(r.id, 0) + 1
            if r.group is not None:
                locks[r.group] = r.id
            total += opt.saving
            plan.append((r.id, opt.consumption, opt.saving))


def solve(prices, counts, rules: list[SRule], budget: int = 20_000) -> SearchResult:
    s = _Solver(prices, counts, rules, budget)
    greedy, greedy_plan = s.greedy()
    s.dfs(0, s.counts0, (), 0, 0)
    fill: list[tuple[str, int, int, int]] = []
    if s.best < greedy:  # only possible when the budget was exhausted
        s.best, s.best_plan, s.best_fill = greedy, greedy_plan, ()
    if s.best_fill:
        left, assign = s.best_fill
        for c, a in enumerate(assign):
            if a is not None and left[c] > 0:
                fill.append((a[0], c, left[c], a[1]))
    return SearchResult(
        saving=max(s.best, 0),
        applications=s.best_plan,
        fill=fill,
        nodes=s.nodes,
        exhausted=s.exhausted,
        greedy_saving=greedy,
        stats={"pruned_by_bound": s.pruned_bound, "pruned_by_transposition": s.pruned_tt},
    )
