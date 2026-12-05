# P3 Promotion & pricing engine: design

## 1. The hard core

1. **Best-price stacking is a combinatorial search.** Each unit can feed at most one non-stackable promotion. Greedy picks the biggest saving first and then gets stuck (buy-2-get-cap blocks 40%-off-shirts: it charges 4000 where the best price is 3400).
2. **Pricing must not block on the DB**, and one quote must never mix two rule-set versions.
3. **Once-per-30-days must hold across replicas**, even when two branches redeem in the same second.
4. **Money must split exactly.** An order discount spread over lines must sum to the paisa, so returns refund correctly.

## 2. Assumptions

- All money is integer minor units. Percentages are converted to basis points and rounded half-up in integers. No floats touch a price.
- Each unit gets at most one **non-stackable** item promotion. **Stackable** percent rules then compound on its remaining price. Order rules come last, in priority order.
- A spend threshold is checked on the **gross** subtotal by default. With `threshold_on: "net"` it is checked after item promotions.
- An exclusivity group allows at most one rule per cart, across both layers. Stackable rules can't be grouped or capped.
- `visit_number` (for "Nth visit in a month") is supplied by the ordering channel.
- The 30-day claim is taken when the order is placed, not when the quote is made.

## 3. Components

```
   admin (X-Admin-Key): /rulesets, /drafts, /simulate      shoppers: /quotes, /orders, /returns
                │                                                    │
        ┌───────▼───────────── nginx :8080 (or replicas :8001/:8002) ▼──────────────────┐
        │  replica app1 (2 workers)                    replica app2 (2 workers)         │
        │  ┌──────────────────────┐  LISTEN/NOTIFY     ┌──────────────────────┐         │
        │  │ VersionCache         │◄──────┐   ┌───────►│ VersionCache         │         │
        │  │ {v → compiled index} │ + poll│   │250 ms  │ {v → compiled index} │         │
        │  │ pricing engine (pure)│       │   │        │ pricing engine (pure)│         │
        │  │ orders, returns      │       │   │        │ orders, returns      │         │
        │  └─────────┬────────────┘       │   │        └─────────┬────────────┘         │
        └────────────┼────────────────────┼───┼──────────────────┼──────────────────────┘
                     │        ┌───────────┴───┴───────────┐      │      /metrics/prometheus → Prometheus
                     └───────►│ Postgres                  │◄─────┘      OTLP spans → Jaeger (optional)
                              │ rule_sets, rule_drafts    │
                              │ quotes (monthly partitions)│
                              │ orders, offer_claims,     │
                              │ order_returns, claim_log  │
                              └───────────────────────────┘
```

`app/pricing/` is a pure function `(snapshot, cart, context) → result` with no I/O, clock or randomness. Everything stateful lives in `main.py` (HTTP), `versions.py` (rule-set cache), `orders.py` (claims, returns) and `partitions.py`.

## 4. The search (`app/pricing/search.py`)

- **Layers.** The order layer enumerates only the choices that matter: exclusivity groups holding order rules, and one choice per distinct net-threshold level. For each choice, the item layer maximises **value**: how much the item promotions lower the item total *after* stackable rules. A unit's final price depends only on its own share, so value adds up exactly. With no stackable rules, value equals saving.
- **Net thresholds become a cap.** "Spend 2000 after discounts" means the value must stay at or below base − 2000: a knapsack. The engine first solves without the cap. If that plan already fits, it is also optimal under the cap. Otherwise the deal rules are branched on, with min(bound, cap − value so far), and at each leaf the per-unit discounts become an exact **subset-sum** over the remaining room. Each unit takes one of its rules' values or nothing, and a smaller discount can fill the room better than the biggest. It's solved with a bitset: Python big integers as bit arrays, one shift-and-OR per unit, with the choices recovered by walking back. This took the hard capped carts from "stopped at the limit" to exact, in milliseconds. Taking all net rules at or below a threshold level is exact, because extra order discounts only lower the total. So it costs one choice per level, not 2ⁿ subsets.
- **Classes, not units.** Units with the same price and the same rule eligibility (stackable rules included) are interchangeable, so the search works on counts per class.
- **Fill rules are solved, not searched** (when there's no cap). An uncapped per-unit discount is independent per unit, so at each leaf every leftover unit takes its most valuable allowed rule.
- **Depth-first branch-and-bound** over buy-X-get-Y rules, bundles and capped rules: apply one more application, or move to the next rule.
  - Upper bound: each remaining unit's best per-unit share (value ≤ saving keeps it valid).
  - Transposition table: the same state reached with less value is pruned. Under a cap, only exact repeats are pruned, because a bigger prefix leaves less room.
  - Independent components: rules that share no unit class and no group are solved separately.
  - Greedy seeds the incumbent, so the result is never worse than greedy.
- **Cost and latency.** The bounds are a node budget (3,000), a total-combinations budget (200,000), per-step caps (3,000 combinations scanned, 64 branches kept), at most 1,024 order-layer combinations, and a fill-group fallback. All are deterministic counts, not timeouts, and any bound that bites makes `exact=false`. The greedy seed always completes, so results are never worse than greedy. On 600 load-test carts (500 rules including stackable and net rules, 30 lines): engine p95 ≈ 12.6 ms, exact on 600/600. A deliberately dense cart takes about 2 s and is flagged.
- **Determinism and tie-break.** Fixed rule order (priority desc, then id asc), fixed option order, and the incumbent is replaced only on a strict improvement. Nothing iterates a `set` (tested across hash seeds and shuffled JSON).
- **Versus industry practice.** commercetools, Salesforce B2C, Oracle and HCL decide stacking by a hand-set rank or priority order. On the same 300 carts, rank order overcharges 299 of them (7.4% of spend; synthetic ranks), and greedy overcharges 129. The search is never beaten (`harness/compare_strategies.py`, asserted in tests).
- **Proof of correctness.** Hypothesis compares 1,000 random rule sets and carts, every feature included, against an independent brute-force solver that enumerates every achievable value. Three mutants are caught: greedy only, saving instead of value, and the cap ignored. The 40-cart golden pack is hand-computed (10 carts where greedy is wrong).

## 5. Consistency model

| Concern | Mechanism | Guarantee |
|---|---|---|
| Publish | Validate, lint and compile, then one `INSERT` under an advisory lock (version = max+1), plus `pg_notify` | A version is visible all or nothing; versions are immutable |
| Drafts | draft → simulate (required) → approve by a different `X-Author`; approve publishes in the same transaction | No unsimulated or self-approved rule set goes live (approve is idempotent) |
| Activation | `activate_at = now + 1.5 s`; NOTIFY loads it at once, a 250 ms poll is the fallback | Every replica switches at the same wall-clock instant |
| Quote | Takes **one** snapshot reference at the start | A quote can never mix versions (harness checks every quote under load) |
| Replay | Quote stores its exact input and version; the engine is pure | Same outcome; compares the auditable fields, engine version stamped |
| 30-day limit | `INSERT … ON CONFLICT (customer, offer) DO UPDATE … WHERE claim is free RETURNING` | Postgres row lock: the second transaction waits, re-checks the WHERE against the committed row, and loses. One winner, no global lock |
| Lost claim | Re-price under the quote's version with that offer blocked; the trace gives the reason | The customer still gets an honest price |
| Abandoned order | Claim starts `held` until now + 15 min; an expired hold counts as free | No sweeper job; confirming after someone else took the lapsed claim returns 409 |
| Late confirm | "Lazy expiry": a lapsed hold that nobody took is still this order's | The limit holds; the customer isn't refused for nothing |
| Cancel / return | Cancel: pending orders only. Return: confirmed orders, with the order row locked | No confirm → cancel → reuse. Concurrent returns can't over-refund (tested). A full return releases the claim |
| Order idempotency | `orders.quote_id UNIQUE` plus an advisory lock per quote; returns are unique per `Idempotency-Key` | Retries return the same result |

**Exact spread** (`spread.py`): floor each part's proportional share, then hand out the leftover paise by largest remainder, with ties to the last. 1000 across three lines gives 333/333/334. **Deal savings are spread too**, across every unit in a buy-X-get-Y or bundle, by price. Otherwise a customer could return the paid shirts for a full refund and keep the free cap. **Refunds** spread a line's net exactly over its units, so any sequence of partial returns refunds exactly what was paid.

## 6. Failure modes

| Failure | Handling |
|---|---|
| Postgres down | Quotes fail (5xx). Prices that can't be stored can't be audited. Rule snapshots stay in memory. |
| Notification lost or listener drops | The 250 ms poll still loads the version; the listener reconnects with backoff. |
| Replica crash mid-order or mid-return | One transaction each: before commit nothing happened; after, a retry returns the same result. |
| Two orders, same customer, same offer | Row lock; exactly one wins (200-way concurrent test across two replicas). |
| Claim deadlock | Claims are taken in sorted rule-id order, so there is no lock cycle. |
| Trace collector down | Spans are exported in the background and dropped; requests are unaffected (tested). |
| Pathological rule overlap | Deterministic bounds keep latency finite; never worse than greedy; `exact=false`. |
| Old data | Quotes are partitioned by month; partitions past retention (13 months) are dropped whole. Orders keep their own price copy. |
| Bad rule JSON | Rejected at publish (pydantic and compile); lint warns on duplicates, shadowed rules and unlimited free items. |

## 7. Left out on purpose

A native (Rust or Cython) search core: realistic carts already price in about 11 ms, and native builds for every target platform couldn't be verified in time. Fixed-amount stackable rules (they would break exact per-unit valuation). Returns that re-price the remaining basket when a deal is broken. Real identities for approvals (`X-Author` is self-declared). Date windows on rules (`activate_at` covers scheduling).
