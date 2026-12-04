# P3 Promotion & pricing engine: design

## 1. The hard core

1. **Best-price stacking is a combinatorial search.** Each unit can feed at most one item promotion. Greedy picks the biggest saving first and then gets stuck (buy-2-get-cap blocks 40%-off-shirts: it charges 4000 where the best price is 3400).
2. **Pricing must not block on the DB**, and one quote must never mix two rule-set versions.
3. **Once-per-30-days must hold across replicas**, even when two branches redeem in the same second.
4. **Money must split exactly.** An order discount spread over lines must sum to the paisa, so partial returns refund correctly.

## 2. Assumptions

- All money is integer minor units. Percentages are converted to basis points and rounded half-up in integers. No floats touch a price.
- The spend threshold is checked on the **gross** merchandise subtotal, before discounts. Because of this, the best item-level plan does not depend on which order rule is chosen, which splits the problem into two layers (§4).
- Item promotions are non-stackable: each unit gets at most one. Stacking happens in the order layer: order rules apply after item rules, in priority order.
- An exclusivity group allows at most one rule per cart, across both layers.
- `visit_number` (for "Nth visit in a month") is supplied by the ordering channel.
- The 30-day claim is taken when the order is placed, not when the quote is made.

## 3. Components

```
          POST /rulesets            POST /quotes, GET /quotes/{id}/replay, POST /orders
                │                                   │
        ┌───────▼───────────────── nginx :8080 (or replicas directly :8001/:8002) ──────┐
        │  replica app1 (2 workers)                    replica app2 (2 workers)         │
        │  ┌──────────────────────┐                    ┌──────────────────────┐         │
        │  │ VersionCache         │  poll 250 ms       │ VersionCache         │         │
        │  │ {v → compiled index} │◄──────┐   ┌───────►│ {v → compiled index} │         │
        │  │ pricing engine (pure)│       │   │        │ pricing engine (pure)│         │
        │  │ orders (claims)      │       │   │        │ orders (claims)      │         │
        │  └─────────┬────────────┘       │   │        └─────────┬────────────┘         │
        └────────────┼────────────────────┼───┼──────────────────┼──────────────────────┘
                     │        ┌───────────┴───┴───────────┐      │
                     └───────►│ Postgres                  │◄─────┘
                              │ rule_sets (immutable)     │
                              │ quotes (input + output)   │
                              │ orders, offer_claims, log │
                              └───────────────────────────┘
```

`app/pricing/` is a pure function `(snapshot, cart, context) → result` with no I/O, clock or randomness. Everything stateful lives in `app/main.py` (HTTP), `app/versions.py` (rule-set cache) and `app/orders.py` (claims).

## 4. The search (`app/pricing/search.py`)

- **Two layers.** The order layer enumerates choices only for exclusivity groups that contain order rules (usually 1–4 combinations). For each choice, the item layer maximises item saving.
- **Classes, not units.** Units with the same price and the same rule eligibility are interchangeable, so the search works on counts per class.
- **Fill rules are solved, not searched.** An uncapped per-unit discount is independent per unit, so at each leaf every leftover unit takes its best allowed rule.
- **Depth-first branch-and-bound** over buy-X-get-Y rules, bundles and capped rules: apply one more application, or move to the next rule.
  - Upper bound: each remaining unit can earn at most its best per-unit share.
  - Transposition table: the same state reached with less saving is pruned.
  - Independent components: rules that share no unit class and no group are solved separately (a 30-line cart becomes 10–20 tiny problems).
  - Greedy seeds the incumbent, so the result is never worse than greedy.
- **Cost and latency.** Bounds are a node budget (3,000) and a cap per step (1,000 combinations scanned, 24 branches kept). They are deterministic counts, not timeouts, so a truncated search still gives the same answer on every machine. The trace says `exact=false` whenever any bound or fallback bites: the node budget, the per-step caps, the order-layer combination cap, or the fill-group fallback (more than 256 conflicting group combinations at a leaf). Each has a test. Measured on 300 realistic carts (500 rules, 30 lines): engine p95 ≈ 10 ms, exact on 300/300. A deliberately dense cart (90 overlapping rules, 60 units) takes about 1.5 s and is flagged inexact.
- **Determinism and tie-break.** Fixed rule order (priority desc, then id asc), fixed option order, and the incumbent is replaced only on a strict improvement. Nothing iterates a `set`, because hash seeds differ between replica processes (this is tested).
- **Proof of correctness.** Hypothesis generates 600 random rule sets and carts, compared against an independent brute-force solver. A mutation test (greedy only) is caught. The 40-cart golden pack is hand-computed, 10 of its carts are ones where greedy is wrong, and 39 of the 40 are also checked against brute force.

## 5. Consistency model

| Concern | Mechanism | Guarantee |
|---|---|---|
| Publish | Validate and compile, then one `INSERT` into `rule_sets` under an advisory lock (version = max+1) | A version is visible all or nothing; versions are immutable |
| Activation | `activate_at = now + 1.5 s`; replicas poll every 250 ms, so all have compiled it before it activates | Every replica switches at the same wall-clock instant |
| Quote | Takes **one** snapshot reference at the start | A quote can never mix versions (harness checks every quote under load) |
| Replay | Quote stores its exact input (cart, visit number, blocked offers) and version; the engine is pure | Same total and trace; compares the auditable outcome, with the engine version stamped |
| 30-day limit | `INSERT … ON CONFLICT (customer, offer) DO UPDATE … WHERE claim is free RETURNING` | Postgres row lock: the second transaction waits, re-checks the WHERE against the committed row, and loses. Exactly one winner, no global lock |
| Lost claim | Same transaction re-prices under the quote's version with that offer blocked; trace gives the reason | The customer still gets an order, at an honest price |
| Abandoned order | Claim starts `held` with `hold_until = now + 15 min`; an expired hold counts as free | No sweeper job; confirming after someone else took the lapsed claim returns 409 |
| Late confirm | "Lazy expiry": if the hold lapsed but nobody else took the offer, the row is still this order's, so confirming is allowed | The limit still holds; the customer is not refused for nothing. A strict "price valid for 15 min" rule would be a separate price-validity check |
| Cancel | Only pending orders; releases only `held` claims. Confirmed orders return 409 | Confirm → cancel → reuse the offer is impossible; reversing a confirmed order is a returns concern |
| Order idempotency | `orders.quote_id UNIQUE` plus an advisory lock per quote | Concurrent retries return the same order |

**Exact spread** (`spread.py`): floor each line's proportional share, then hand out the leftover paise by largest remainder, with ties to the last line. Property tests check that the sum is exact, each share is between 0 and the line amount, each share is within 1 paisa of the exact proportion, and the result is deterministic. 1000 across three lines gives 333/333/334, so returning the 334 line refunds 666.

**Deal savings are spread too.** A buy-X-get-Y or bundle saving is spread across every unit in the deal by price, not put only on the "free" unit. Otherwise a customer could buy 2 shirts, get a cap free, return both shirts for a full refund and keep the cap. With the spread, a return gives back that unit's share of the deal. Line totals still sum exactly.

## 6. Failure modes

| Failure | Handling |
|---|---|
| Postgres down | Quotes fail (5xx). Prices that can't be stored can't be replayed or audited. Rule snapshots stay in memory, so recovery is instant. |
| Poll fails or is slow | The replica keeps serving the versions it has; `/health` turns degraded after 10 s. A replica that missed an activation lags but never mixes versions. |
| Replica crash mid-order | The order is one transaction: crash before commit leaves no claim and no order; after commit, a client retry returns the same order (unique quote_id). |
| Two orders, same customer, same offer | Row lock; exactly one wins (200-way concurrent test across two replicas). |
| Claim deadlock | Claims are taken in sorted rule-id order, so there is no lock cycle. |
| Pathological rule overlap | Deterministic bounds keep latency finite; the answer is never worse than greedy; `exact=false` is reported. |
| Bad rule JSON | Rejected at publish (pydantic and compile); never reaches pricing. |

## 7. Left out on purpose

Stackable item-level promotions and net-subtotal thresholds (both break the two-layer split and need a knapsack-aware search). Authentication and an approval workflow for publishing. Date windows on rules (versions with `activate_at` cover scheduling). A returns endpoint, including reversal of confirmed orders and their offer claims (line allocations already carry what it needs). Push-based activation (polling plus a delay is simpler and bounded). Distributed tracing.
