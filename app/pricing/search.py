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
* Independent components: rules that share no unit class and no exclusivity
  group cannot interact, so each connected component is solved on its own
  and the savings add. Typical 30-line carts split into 10-20 tiny problems.
* Incumbent: a greedy pass (biggest single saving first) runs first and seeds
  the best-known answer, so bound pruning bites from the first node. The
  search therefore never returns anything worse than greedy.
* Determinism: rule order, option order and the incumbent seed are all fixed,
  and the incumbent is replaced only on a STRICT improvement. Ties therefore
  resolve the same way every run, in every process: if greedy's plan is
  optimal it wins (greedy breaks its own ties by priority desc, rule id asc);
  otherwise the first optimal plan in canonical depth-first order wins.
* Bounds, not timeouts: a NODE budget per cart and a cap on branches per step
  (MAX_SCAN / MAX_BRANCH), plus a cap on conflicting fill-rule groups at a
  leaf (MAX_FILL_GROUP_COMBOS). All are deterministic, so even a truncated search
  gives the same answer on every machine. When any bound bites, the trace
  says exact=false. Realistic carts finish well inside both bounds.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field

UNIT, BXGY, BUNDLE = "unit", "bxgy", "bundle"
MAX_FILL_GROUP_COMBOS = 256
# Search bounds (deterministic, so a truncated answer is still reproducible):
MAX_SCAN = 1000  # unit-class combinations examined per (rule, state)
MAX_BRANCH = 24  # best options kept as branches per (rule, state)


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


def options_for(rule: SRule, counts: tuple[int, ...], prices: tuple[int, ...],
                max_scan: int = MAX_SCAN, max_branch: int = MAX_BRANCH) -> tuple[list[Option], bool]:
    """Distinct ways to apply ONE application of `rule`, best saving first.

    Returns (options, truncated). Enumeration visits expensive classes first
    and stops after `max_scan` combinations; only the `max_branch` best are
    kept. `truncated` is True when either bound cut something off, and is
    surfaced in the trace. For realistic carts neither bound binds."""
    n = len(counts)
    avail = list(counts)
    found: dict[tuple[int, ...], int] = {}
    scanned = 0
    truncated = False
    by_price = sorted(range(n), key=lambda c: (-prices[c], c))
    if rule.kind == UNIT:
        for c in range(n):
            if counts[c] and rule.unit_saving[c] > 0:
                found[(c,)] = rule.unit_saving[c]
    elif rule.kind == BXGY:
        elig = [c for c in by_price if counts[c] and (rule.buy_ok[c] or rule.get_ok[c])]
        for ms in _multisets(elig, rule.x + rule.y, avail):
            scanned += 1
            if scanned > max_scan:
                truncated = True
                break
            s = _bxgy_saving(rule, ms, prices)
            if s:
                found[tuple(sorted(ms))] = s
    elif rule.kind == BUNDLE:

        def rec(k: int, chosen: list[int]) -> bool:
            nonlocal scanned, truncated
            if k == len(rule.comp_qty):
                scanned += 1
                if scanned > max_scan:
                    truncated = True
                    return False
                key = tuple(sorted(chosen))
                saving = sum(prices[c] for c in key) - rule.bundle_price
                if saving > 0:
                    found[key] = saving
                return True
            elig = [c for c in by_price if rule.comp_ok[k][c] and avail[c] > 0]
            for ms in _multisets(elig, rule.comp_qty[k], avail):
                for c in ms:
                    avail[c] -= 1
                ok = rec(k + 1, chosen + list(ms))
                for c in ms:
                    avail[c] += 1
                if not ok:
                    return False
            return True

        rec(0, [])
    opts = [Option(k, v) for k, v in sorted(found.items(), key=lambda kv: (-kv[1], kv[0]))]
    if len(opts) > max_branch:
        opts, truncated = opts[:max_branch], True
    return opts, truncated


def _feasible(opt: Option, counts) -> bool:
    need: dict[int, int] = {}
    for c in opt.consumption:
        need[c] = need.get(c, 0) + 1
    return all(counts[c] >= k for c, k in need.items())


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
        self.ordered = list(rules)  # canonical order (caller sorts)
        self.rule_classes = [_classes_of(r) for r in self.ordered]
        self.complex = [r for r in rules if not r.is_fill]
        self.fill = [r for r in rules if r.is_fill]
        self.budget = budget
        self.nodes = 0
        self.pruned_bound = 0
        self.pruned_tt = 0
        self.truncated_steps = 0
        self.fill_fallbacks = 0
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
            # Not guaranteed optimal, so it is counted and reported (exact=false).
            self.fill_fallbacks += 1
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
            hit, cut = options_for(self.complex[i], counts, self.prices)
            self.truncated_steps += cut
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
        """Baseline: repeatedly take the single biggest saving available
        (ties -> canonical rule order). Seeds the incumbent so bound pruning
        works from the first node, and is the fallback if the budget runs out.
        Incremental: a rule's best option is recomputed only when one of the
        classes it can use was consumed."""
        counts = list(self.counts0)
        plan: list = []
        locks: dict[str, str] = {}
        used: dict[str, int] = {}
        total = 0
        rules = self.ordered
        top: dict[int, Option | None] = {}
        dirty = set(range(len(rules)))
        while True:
            for k in sorted(dirty):
                opts, cut = options_for(rules[k], tuple(counts), self.prices)
                self.truncated_steps += cut
                top[k] = opts[0] if opts else None
            dirty = set()
            best = None
            for k, r in enumerate(rules):
                opt = top.get(k)
                if opt is None:
                    continue
                if r.group is not None and locks.get(r.group, r.id) != r.id:
                    continue
                if r.max_apps is not None and used.get(r.id, 0) >= r.max_apps:
                    continue
                if best is None or opt.saving > best[1].saving:
                    best = (k, opt)
            if best is None:
                return total, plan
            k, opt = best
            r = rules[k]
            for c in opt.consumption:
                counts[c] -= 1
            used[r.id] = used.get(r.id, 0) + 1
            if r.group is not None:
                locks[r.group] = r.id
            total += opt.saving
            plan.append((r.id, opt.consumption, opt.saving))
            # Options only disappear as counts fall, so a rule's cached best
            # option stays its best while it is still feasible.
            dirty = {j for j, o in top.items() if o is not None and not _feasible(o, counts)}


def _classes_of(rule: SRule) -> frozenset[int]:
    if rule.kind == UNIT:
        return frozenset(c for c, v in enumerate(rule.unit_saving) if v > 0)
    if rule.kind == BXGY:
        return frozenset(c for c in range(len(rule.buy_ok)) if rule.buy_ok[c] or rule.get_ok[c])
    return frozenset(c for ok in rule.comp_ok for c, v in enumerate(ok) if v)


def _restrict(rule: SRule, idx: list[int]) -> SRule:
    pick = lambda t: tuple(t[i] for i in idx)  # noqa: E731
    from dataclasses import replace

    if rule.kind == UNIT:
        return replace(rule, unit_saving=pick(rule.unit_saving))
    if rule.kind == BXGY:
        return replace(rule, buy_ok=pick(rule.buy_ok), get_ok=pick(rule.get_ok))
    return replace(rule, comp_ok=tuple(pick(ok) for ok in rule.comp_ok))


def components(rules: list[SRule]) -> list[list[int]]:
    """Split rules into independent groups: two rules interact only if they
    can use a common unit class or share an exclusivity group. Each component
    is solved on its own and the savings add up exactly."""
    parent = list(range(len(rules)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    owner: dict = {}
    for i, r in enumerate(rules):
        keys = [("c", c) for c in _classes_of(r)] + ([("g", r.group)] if r.group else [])
        for k in keys:
            if k in owner:
                parent[find(i)] = find(owner[k])
            else:
                owner[k] = i
    comps: dict[int, list[int]] = {}
    for i in range(len(rules)):
        comps.setdefault(find(i), []).append(i)
    return sorted(comps.values(), key=lambda g: g[0])


def solve(prices, counts, rules: list[SRule], budget: int = 3_000, cache: dict | None = None) -> SearchResult:
    """`rules` must already be in canonical order. The node budget is shared
    across components in a fixed order, so the result is deterministic.
    `cache` (optional) memoises component results across calls that differ
    only in which rules are excluded (the order-layer enumeration)."""
    out = SearchResult(saving=0, applications=[], fill=[], stats={"components": 0,
                       "pruned_by_bound": 0, "pruned_by_transposition": 0,
                       "truncated_option_steps": 0, "fill_group_fallbacks": 0})
    remaining = budget
    for comp in components(rules):
        crules = [rules[i] for i in comp]
        key = tuple(r.id for r in crules)
        hit = cache.get(key) if cache is not None else None
        if hit is None:
            cls = sorted(set().union(*(_classes_of(r) for r in crules)))
            if not cls:
                continue
            sub_rules = [_restrict(r, cls) for r in crules]
            s = _Solver([prices[c] for c in cls], [counts[c] for c in cls], sub_rules, max(remaining, 1))
            greedy, greedy_plan = s.greedy()
            s.best, s.best_plan, s.best_fill = greedy, greedy_plan, ()
            s.dfs(0, s.counts0, (), 0, 0)
            apps = [(rid, tuple(cls[c] for c in cons), sav) for rid, cons, sav in s.best_plan]
            fill = []
            if s.best_fill:
                left, assign = s.best_fill
                fill = [(a[0], cls[c], left[c], a[1]) for c, a in enumerate(assign) if a is not None and left[c] > 0]
            hit = (s.best, greedy, apps, fill, s.nodes, s.exhausted,
                   s.pruned_bound, s.pruned_tt, s.truncated_steps, s.fill_fallbacks)
            if cache is not None:
                cache[key] = hit
        best, greedy, apps, fill, nodes, exhausted, pb, ptt, cut, ffb = hit
        remaining -= nodes
        out.saving += best
        out.greedy_saving += greedy
        out.nodes += nodes
        out.exhausted |= exhausted
        out.stats["components"] += 1
        out.stats["pruned_by_bound"] += pb
        out.stats["pruned_by_transposition"] += ptt
        out.stats["truncated_option_steps"] += cut
        out.stats["fill_group_fallbacks"] += ffb
        out.applications.extend(apps)
        out.fill.extend(fill)
    return out
