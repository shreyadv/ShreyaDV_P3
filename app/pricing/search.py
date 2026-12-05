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
  (MAX_SCAN / MAX_BRANCH), a total combinations budget per cart
  (MAX_TOTAL_SCAN, which caps worst-case latency), plus a cap on conflicting
  fill-rule groups at a leaf (MAX_FILL_GROUP_COMBOS). All are deterministic, so even a truncated search
  gives the same answer on every machine. When any bound bites, the trace
  says exact=false. Realistic carts finish well inside both bounds.

Objective: VALUE, not raw saving
--------------------------------
Stackable percent rules apply after this layer, compounding on each unit's
remaining price. So a saving is worth value = f(p) - f(p - share) on each unit,
where f applies that unit's stackable percentages (with integer rounding). A
unit's final price depends only on its own share, so value is exactly additive
and the search maximises it. With no stackable rules f is the identity and
value == saving. 0 <= value <= saving always, so the saving-based bounds stay valid.

Net-subtotal thresholds: an optional CAP on total value
-------------------------------------------------------
An order rule checked against the post-item subtotal needs
final_item_total = base_total - value >= threshold, i.e. value <= cap. With
a cap the problem is a knapsack: components are no longer independent, so
the cart is solved as one problem. Deal rules (buy-X-get-Y, bundles, capped
rules) are branched on, skipping options that would exceed the cap, with the
bound min(bound, cap - value_so_far). The per-unit rules at each leaf become
an exact SUBSET-SUM over the remaining room, solved with a bitset (Python big
integers as bit arrays). The transposition table then only prunes exact
repeats (a bigger prefix no longer dominates: it leaves less room).
"""
from __future__ import annotations


import itertools
from dataclasses import dataclass, field, replace

from .rules import pct_of
from .spread import spread

UNIT, BXGY, BUNDLE = "unit", "bxgy", "bundle"
MAX_FILL_GROUP_COMBOS = 256
# Search bounds (deterministic, so a truncated answer is still reproducible):
MAX_SCAN = 3000  # unit-class combinations examined per (rule, state)
MAX_BRANCH = 64  # best options kept as branches per (rule, state)
GREEDY_SCAN = 1000  # combinations the greedy seed examines per step
MAX_SUBSET_SUM_WORK = 50_000_000  # room x units bits for the capped leaf
MAX_TOTAL_SCAN = 200_000  # combinations the search may examine per problem, all steps together (worst-case latency cap)


def final_price(x: int, stack_bps: tuple[int, ...]) -> int:
    """A unit's price after its stackable percentages, applied in canonical
    order, each rounded half-up in integers."""
    for b in stack_bps:
        x -= pct_of(x, b)
    return x


def unit_order(consumption, prices, stack) -> list[int]:
    """Canonical order of the units in one application before its saving is
    spread over them: by (price, stackable rules). Units that compare equal
    are interchangeable, so the spread, and therefore the value, is the same
    whatever order they were picked in. The engine allocates in this order too."""
    return sorted(consumption, key=lambda c: (prices[c], stack[c]))


def app_value(consumption, saving, prices, stack) -> int:
    order = unit_order(consumption, prices, stack)
    if not any(stack[c] for c in order):
        return saving
    shares = spread(saving, [prices[c] for c in order])
    return sum(final_price(prices[c], stack[c]) - final_price(prices[c] - s, stack[c]) for c, s in zip(order, shares))


@dataclass(frozen=True)
class SRule:
    """A candidate rule projected onto the cart's unit classes."""

    id: str
    group: str | None
    kind: str
    max_apps: int | None
    unit_saving: tuple[int, ...] = ()  # UNIT: saving per unit of each class
    unit_value: tuple[int, ...] = ()  # UNIT: value per unit of each class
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
    value: int


@dataclass
class SearchResult:
    saving: int
    value: int
    applications: list[tuple[str, tuple[int, ...], int]]  # (rule id, classes, saving)
    fill: list[tuple[str, int, int, int]]  # (rule id, class, units, saving per unit)
    nodes: int = 0
    exhausted: bool = False
    greedy_saving: int = 0
    greedy_value: int = 0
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


def options_for(rule: SRule, counts: tuple[int, ...], prices: tuple[int, ...], stack=None,
                max_scan: int = MAX_SCAN, max_branch: int = MAX_BRANCH, counter: list | None = None
                ) -> tuple[list[Option], bool]:
    """Distinct ways to apply ONE application of `rule`, best value first.

    Returns (options, truncated). Enumeration visits expensive classes first
    and stops after `max_scan` combinations; only the `max_branch` best are
    kept. `truncated` is True when either bound cut something off, and is
    surfaced in the trace. For realistic carts neither bound binds."""
    n = len(counts)
    stack = stack if stack is not None else ((),) * n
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
    if counter is not None:
        counter[0] += scanned + len(found)
    opts = []
    for cons, sav in found.items():
        val = rule.unit_value[cons[0]] if rule.kind == UNIT else app_value(cons, sav, prices, stack)
        if val > 0:
            opts.append(Option(cons, sav, val))
    opts.sort(key=lambda o: (-o.value, -o.saving, o.consumption))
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
    """Upper bound on the saving (hence also the value) one unit of each
    class can earn via `rule`."""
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
    def __init__(self, prices, counts, rules: list[SRule], budget: int, stack=None, cap: int | None = None):
        self.prices = tuple(prices)
        self.counts0 = tuple(counts)
        self.n = len(prices)
        self.stack = tuple(stack) if stack is not None else ((),) * self.n
        self.cap = cap
        self.ordered = list(rules)  # canonical order (caller sorts)
        # Per-unit (fill) rules are never branched on: at each leaf they are
        # solved exactly, by "best rule per unit" without a cap, or by an exact
        # bitset subset-sum under a cap (see _subset_sum).
        self.complex = [r for r in rules if not r.is_fill]
        self.fill = [r for r in rules if r.is_fill]
        self.budget = budget
        self.nodes = 0
        self.pruned_bound = 0
        self.pruned_tt = 0
        self.truncated_steps = 0
        self.fill_fallbacks = 0
        self.scan = [0]  # shared across all options_for calls of this cart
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
    def leaf(self, counts, locks, room=None):
        """Returns (value, fill) with fill = [(rule id, class, units, saving per unit)].
        room=None: every unit takes its most valuable allowed rule.
        room=k   : total value must stay <= k (net-threshold cap): exact subset-sum."""
        key = (counts, locks, room)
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
                pick.append(max(opts, key=lambda r: sum(counts[c] * r.unit_value[c] for c in range(self.n))))
            iterator = [tuple(pick)]
        else:
            iterator = itertools.product(*choices) if choices else [()]

        best_val, best_fill = -1, []
        for combo in iterator:
            allowed = self.fill_free + list(combo)
            if room is None:
                fill, val = [], 0
                for c in range(self.n):
                    if not counts[c]:
                        continue
                    top, top_v = None, 0
                    for r in allowed:  # canonical order: strict > keeps the first
                        if r.unit_value[c] > top_v:
                            top, top_v = r, r.unit_value[c]
                    if top is not None:
                        fill.append((top.id, c, counts[c], top.unit_saving[c]))
                        val += counts[c] * top_v
            else:
                val, fill = self._subset_sum(counts, allowed, room)
            if val > best_val:
                best_val, best_fill = val, fill
        res = (best_val, best_fill)
        self.leaf_cache[key] = res
        return res

    def _subset_sum(self, counts, allowed, room):
        """Maximise the total value of per-unit discounts without exceeding
        `room`. Each unit takes one of its allowed rules' values, or nothing
        (a lower-value rule can fill the room better than the best one).

        Exact bitset dynamic programme: bit t of `reach` means "a total of
        exactly t is achievable". Adding a unit with option values v1..vk is
        reach |= (reach << v1) | ... | (reach << vk), masked to room+1 bits.
        Python's arbitrary-precision ints make each step a few machine-level
        shifts over room/64 words. The answer is the highest set bit; the
        choices are recovered by walking the saved bitsets backwards."""
        if room <= 0:
            return 0, []
        units = []
        for c in range(self.n):
            if not counts[c]:
                continue
            seen, opts = set(), []
            for r in allowed:  # canonical order; distinct values only
                v = r.unit_value[c]
                if 0 < v <= room and v not in seen:
                    seen.add(v)
                    opts.append((v, r.unit_saving[c], r.id))
            if opts:
                opts.sort(key=lambda o: -o[0])
                units.extend([(c, opts)] * counts[c])
        if not units:
            return 0, []
        if room * len(units) > MAX_SUBSET_SUM_WORK:
            # Astronomically large money values: fall back to largest-first,
            # reported as inexact. Never reached with real prices.
            self.fill_fallbacks += 1
            total, picks = 0, {}
            for c, opts in units:
                for v, sav, rid in opts:
                    if total + v <= room:
                        total += v
                        picks[(c, rid, sav)] = picks.get((c, rid, sav), 0) + 1
                        break
            return total, [(rid, c, n, sav) for (c, rid, sav), n in sorted(picks.items())]
        mask = (1 << (room + 1)) - 1
        reach = [1]
        for _, opts in units:
            r = reach[-1]
            nxt = r
            for v, _, _ in opts:
                nxt |= r << v
            reach.append(nxt & mask)
        total = t = reach[-1].bit_length() - 1
        picks: dict = {}
        for k in range(len(units) - 1, -1, -1):
            prev = reach[k]
            c, opts = units[k]
            for v, sav, rid in opts:  # deterministic: prefer the bigger discount on this unit
                if v <= t and (prev >> (t - v)) & 1:
                    picks[(c, rid, sav)] = picks.get((c, rid, sav), 0) + 1
                    t -= v
                    break
            # otherwise this unit takes nothing: (prev >> t) & 1 is then guaranteed
        return total, [(rid, c, n, sav) for (c, rid, sav), n in sorted(picks.items())]

    def options(self, i, counts):
        key = (i, counts)
        hit = self.opt_cache.get(key)
        if hit is None:
            hit, cut = options_for(self.complex[i], counts, self.prices, self.stack, counter=self.scan)
            self.truncated_steps += cut
            if self.scan[0] > MAX_TOTAL_SCAN:
                self.exhausted = True  # deterministic: same cart, same count, same cut-off
            self.opt_cache[key] = hit
        return hit

    def dfs(self, i, counts, locks, used, acc):
        self.nodes += 1
        if self.nodes > self.budget:
            self.exhausted = True
            return
        if i == len(self.complex):
            room = None if self.cap is None else self.cap - acc
            val, fill = self.leaf(counts, locks, room) if self.fill else (0, [])
            if acc + val > self.best:
                self.best = acc + val
                self.best_plan = list(self.path)
                self.best_fill = fill
            return
        ub = sum(k * s for k, s in zip(counts, self.suffix[i]))
        if self.cap is not None:
            ub = min(ub, self.cap - acc)
        if acc + ub <= self.best:
            self.pruned_bound += 1
            return
        if self.cap is None:
            key = (i, counts, locks, used)
            seen = self.tt.get(key)
            if seen is not None and seen >= acc:
                self.pruned_tt += 1
                return
            self.tt[key] = acc
        else:  # with a cap a larger prefix does not dominate: only skip exact repeats
            key = (i, counts, locks, used, acc)
            if key in self.tt:
                self.pruned_tt += 1
                return
            self.tt[key] = acc

        rule = self.complex[i]
        group_ok = rule.group is None or all(g != rule.group or rid == rule.id for g, rid in locks)
        if group_ok and (rule.max_apps is None or used < rule.max_apps):
            new_locks = locks
            if rule.group is not None and (rule.group, rule.id) not in locks:
                new_locks = tuple(sorted(locks + ((rule.group, rule.id),)))
            opts = self.options(i, counts)
            if self.exhausted:
                return
            for opt in opts:
                if self.cap is not None and acc + opt.value > self.cap:
                    continue
                nc = list(counts)
                for c in opt.consumption:
                    nc[c] -= 1
                self.path.append((rule.id, opt.consumption, opt.saving, opt.value))
                self.dfs(i, tuple(nc), new_locks, used + 1, acc + opt.value)
                self.path.pop()
                if self.exhausted:
                    return
        self.dfs(i + 1, counts, locks, 0, acc)

    def greedy(self) -> tuple[int, list]:
        """Baseline: repeatedly take the single most valuable application
        (ties -> canonical rule order) that still fits under the cap. Seeds
        the incumbent so bound pruning works from the first node, and is the
        fallback if the budget runs out. Without a cap it is incremental: a
        rule's best option is recomputed only once it is no longer feasible."""
        counts = list(self.counts0)
        plan: list = []
        locks: dict[str, str] = {}
        used: dict[str, int] = {}
        total = 0
        rules = self.ordered
        top: dict[int, Option | None] = {}
        dirty = set(range(len(rules)))
        while True:
            room = None if self.cap is None else self.cap - total
            for k in sorted(dirty):
                # The greedy baseline always runs to completion (it is what
                # "never worse than greedy" rests on), so it is not counted
                # against MAX_TOTAL_SCAN; only the search after it is.
                # Greedy only seeds the search, so it scans less; trimming its
                # list does not make the final answer inexact (the search
                # afterwards uses complete lists), so it is not counted.
                opts, _ = options_for(rules[k], tuple(counts), self.prices, self.stack,
                                      max_scan=GREEDY_SCAN, max_branch=1)
                if room is not None:
                    opts = [o for o in opts if o.value <= room]
                top[k] = opts[0] if opts else None
            best = None
            for k, r in enumerate(rules):
                opt = top.get(k)
                if opt is None:
                    continue
                if r.group is not None and locks.get(r.group, r.id) != r.id:
                    continue
                if r.max_apps is not None and used.get(r.id, 0) >= r.max_apps:
                    continue
                if best is None or opt.value > best[1].value:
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
            total += opt.value
            plan.append((r.id, opt.consumption, opt.saving, opt.value))
            if self.cap is None:
                # Options only disappear as counts fall, so a rule's cached best
                # option stays its best while it is still feasible.
                dirty = {j for j, o in top.items() if o is not None and not _feasible(o, counts)}
            else:
                dirty = set(range(len(rules)))  # the room shrank: recompute


def _classes_of(rule: SRule) -> frozenset[int]:
    if rule.kind == UNIT:
        return frozenset(c for c, v in enumerate(rule.unit_saving) if v > 0)
    if rule.kind == BXGY:
        return frozenset(c for c in range(len(rule.buy_ok)) if rule.buy_ok[c] or rule.get_ok[c])
    return frozenset(c for ok in rule.comp_ok for c, v in enumerate(ok) if v)


def _restrict(rule: SRule, idx: list[int]) -> SRule:
    pick = lambda t: tuple(t[i] for i in idx)  # noqa: E731
    if rule.kind == UNIT:
        return replace(rule, unit_saving=pick(rule.unit_saving), unit_value=pick(rule.unit_value))
    if rule.kind == BXGY:
        return replace(rule, buy_ok=pick(rule.buy_ok), get_ok=pick(rule.get_ok))
    return replace(rule, comp_ok=tuple(pick(ok) for ok in rule.comp_ok))


def components(rules: list[SRule]) -> list[list[int]]:
    """Split rules into independent groups: two rules interact only if they
    can use a common unit class or share an exclusivity group. Each component
    is solved on its own and the values add up exactly."""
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


def solve(prices, counts, rules: list[SRule], budget: int = 3_000, cache: dict | None = None,
          stack=None, cap: int | None = None) -> SearchResult:
    """`rules` must already be in canonical order. The node budget is shared
    across components in a fixed order, so the result is deterministic.
    `cache` (optional) memoises component results across calls that differ
    only in which rules are excluded (the order-layer enumeration).
    `stack[c]`: stackable percentages (bps) of class c. `cap`: max total value
    (net-subtotal threshold); with a cap everything is one problem."""
    n = len(prices)
    stack = tuple(stack) if stack is not None else ((),) * n
    out = SearchResult(saving=0, value=0, applications=[], fill=[], stats={
        "components": 0, "pruned_by_bound": 0, "pruned_by_transposition": 0,
        "truncated_option_steps": 0, "fill_group_fallbacks": 0})
    remaining = budget
    groups = components(rules) if cap is None else ([list(range(len(rules)))] if rules else [])
    for comp in groups:
        crules = [rules[i] for i in comp]
        key = (tuple(r.id for r in crules), cap)
        hit = cache.get(key) if cache is not None else None
        if hit is None:
            cls = sorted(set().union(*(_classes_of(r) for r in crules)))
            if not cls:
                continue
            sub_rules = [_restrict(r, cls) for r in crules]
            s = _Solver([prices[c] for c in cls], [counts[c] for c in cls], sub_rules, max(remaining, 1),
                        stack=[stack[c] for c in cls], cap=cap)
            gval, gplan = s.greedy()
            s.best, s.best_plan, s.best_fill = gval, gplan, ()
            s.dfs(0, s.counts0, (), 0, 0)
            apps = [(rid, tuple(cls[c] for c in cons), sav) for rid, cons, sav, _ in s.best_plan]
            saving = sum(a[2] for a in apps)
            fill = [(rid, cls[c], n, sav) for rid, c, n, sav in (s.best_fill or [])]
            saving += sum(n * sav for _, _, n, sav in fill)
            hit = (s.best, saving, gval, sum(p[2] for p in gplan), apps, fill, s.nodes, s.exhausted,
                   s.pruned_bound, s.pruned_tt, s.truncated_steps, s.fill_fallbacks)
            if cache is not None:
                cache[key] = hit
        value, saving, gval, gsav, apps, fill, nodes, exhausted, pb, ptt, cut, ffb = hit
        remaining -= nodes
        out.value += value
        out.saving += saving
        out.greedy_value += gval
        out.greedy_saving += gsav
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
