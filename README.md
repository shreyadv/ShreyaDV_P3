# P3: Promotion and pricing engine with best-price stacking

Shreya DV · Aptos intern hiring 2027 · Problem 3

Marketing publishes promotions as JSON. The engine prices every cart at the **lowest valid total**. It does this deterministically, with a trace of applied and rejected rules. It replays any old quote under the rule-set version it was priced with, and it enforces once-per-30-days offers across replicas.

On top of the core it has:
- stackable promotions and spend thresholds checked after item discounts
- returns with exact refunds
- a draft → simulate → approve workflow with rule linting
- push-based version activation
- monthly partitioning of quotes with retention
- Prometheus metrics and OpenTelemetry traces

The design, its trade-offs and failure modes are in **[DESIGN.md](DESIGN.md)**.

## Evaluators: start here (3 commands)

```bash
docker compose up --build -d
docker compose run --rm harness python -m harness.demo                 # 2-minute narrated tour of every claim
docker compose run --rm harness python -m harness.compare_strategies   # vs. how commercial engines stack promotions
```

### Why search instead of a priority order?

Mainstream commerce platforms decide stacking with a hand-maintained order:

| Platform | How it combines promotions |
|---|---|
| commercetools | Cart discounts apply in rank (sort-order) order; a discount can stop further discounts (`StopAfterThisDiscount`). Its own training material notes that a higher-ranked "10% off" wins even when a "$5 off" was the better deal. |
| Salesforce B2C Commerce | Promotions are processed in a fixed class order, controlled by rank and exclusivity. |
| Oracle Commerce | Within a stacking rule, promotions apply by priority; among mutually exclusive rules, the highest priority wins and the rest are skipped. |
| HCL Commerce | Priority order; when priorities are equal, the engine picks at random. |
| Talon.One | An evaluation group can apply only the campaign with the highest discount, a choice made between whole campaigns. |

This engine instead **searches** for the cheapest valid assignment of units to deals, with deterministic tie-breaks. Ranks only break ties, so nobody has to keep an ordering right by hand. `harness/compare_strategies.py` prices the same carts through the same engine with only the item strategy swapped:

| Strategy (300 realistic carts, 500 rules) | Carts where the customer overpays | Overpayment |
|---|---|---|
| Rank order (the model above) | 299 / 300 | 7.4% of total spend (worst cart +38.81) |
| Biggest saving first (greedy) | 129 / 300 | 0.19% of spend (worst cart +4.03) |
| This engine | never beaten (asserted on every cart) | — |

Caveat: ranks in the synthetic rule set are random. Real merchandisers tune ranks, so a real catalogue would show a smaller gap. But a tuned order is still a guess that goes stale whenever a rule changes, and it can't resolve cases where the right order depends on the cart (golden carts G19, G23–G31).

Sources: [commercetools: how cart discounts work](https://docs.commercetools.com/learning-price-and-discount-your-products/cart-discounts/how-cart-discounts-work), [commercetools: best deal mode](https://docs.commercetools.com/certifications/composable-commerce-functional-refresher-2026/pricing-and-discounts), [Salesforce B2C promotion controls](https://trailhead.salesforce.com/content/learn/modules/b2c-campaigns-and-promotions/b2c-explore-discount-types-promotion-controls), [Oracle Commerce stacking rules](https://docs.oracle.com/cd/E80490_01/Cloud.16-6/UsingCC/html/s1114understandstackingrules01.html), [HCL Commerce combining promotions](https://help.hcl-software.com/commerce/8.0.0/management-center/concepts/cprcombinepromo.html), [Talon.One campaign evaluation](https://docs.talon.one:443/docs/product/applications/managing-campaign-evaluation).

## Run it

```bash
docker compose up --build -d          # postgres + 2 app replicas (:8001, :8002) + nginx (:8080)
docker compose run --rm harness       # golden pack, 200-way race, load test, invariant checker
docker compose run --rm harness pytest -q          # 134 tests (unit, property, Postgres concurrency, HTTP)
docker compose down -v
```

- Load-test shape: `docker compose run --rm -e RPS=200 -e SECONDS=30 harness`.
- Admin endpoints need the `X-Admin-Key` header. The compose file sets a demo key, `dev-admin-key`; override it with `ADMIN_API_KEY=...`.
- Traces and metrics dashboards: `OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 docker compose --profile observability up -d` adds Jaeger (http://localhost:16686) and Prometheus (http://localhost:9090).

**Without Docker** (Python 3.12+ and a local Postgres):

```bash
pip install -r requirements-dev.txt
export DATABASE_URL=postgresql://postgres@localhost:5432/promo ADMIN_API_KEY=dev-admin-key
REPLICA_ID=r1 uvicorn app.main:app --port 8001 --workers 2 &
REPLICA_ID=r2 uvicorn app.main:app --port 8002 --workers 2 &
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/postgres pytest -q
./harness/run_all.sh
```

## Try it

```bash
curl -s -XPOST localhost:8080/rulesets -H 'X-Admin-Key: dev-admin-key' -H 'content-type: application/json' -d '{"rules":[
  {"id":"X","kind":"buy_x_get_y","buy":{"categories":["shirts"]},"get":{"skus":["cap"]},"buy_qty":2,"get_qty":1},
  {"id":"Y","kind":"percent_off","target":{"categories":["shirts"]},"percent":40}]}'
sleep 2   # versions activate 1.5 s after publish, on every replica at once
curl -s -XPOST localhost:8080/quotes -H 'content-type: application/json' -d '{"lines":[
  {"line_id":"l1","sku":"shirt","category":"shirts","unit_price":2000,"qty":2},
  {"line_id":"l2","sku":"cap","category":"hats","unit_price":1000,"qty":1}]}'
# -> "total": 3400, trace: applied Y on shirt#1, shirt#2 (saving 1600); rejected X: worse_total
curl -s localhost:8080/quotes/<quote_id>/replay       # -> "match": true
```

## API

| Method | Path | What it does |
|---|---|---|
| POST | `/quotes` | Price a cart: `{lines:[{line_id,sku,category,unit_price,qty}], customer?:{id,visit_number}}` |
| GET | `/quotes/{id}`, `/quotes/{id}/replay` | Stored quote / reprice under its own version and compare |
| POST | `/orders` | Redeem a quote: claims once-per-N-days offers atomically, re-prices if one was lost. Idempotent per quote. |
| POST | `/orders/{id}/confirm` | Make the order's offer claims permanent |
| POST | `/orders/{id}/cancel` | Pending orders only: releases held claims. A confirmed order returns 409; use returns. |
| POST | `/orders/{id}/returns` | Return units of a confirmed order (`Idempotency-Key` header required). Refund is each unit's exact share of its line's net. A full return gives the 30-day offer back. |
| POST 🔑 | `/rulesets` | Direct publish of a new immutable version (automation). Returns lint warnings. |
| POST 🔑 | `/drafts` → `/drafts/{id}/simulate` → `/drafts/{id}/approve` | Marketing workflow. Lint on create; simulation required; the approver (`X-Author`) must differ from the author. |
| POST 🔑 | `/simulate` | What past quotes (default: last 7 days) would cost under a draft rule set |
| GET | `/rulesets/active`, `/rulesets/{v}` | Version this replica serves now / a stored version |
| GET | `/health`, `/metrics`, `/metrics/prometheus` | Liveness; JSON latency per worker; Prometheus text aggregated over all workers |

🔑 = needs `X-Admin-Key`. All money is in **integer minor units** (paise or cents).

## Rule JSON

Every rule has `id`, `kind`, and optionally `priority` (higher wins ties), `exclusivity_group`, `max_applications`, `conditions: {"nth_visit": 3}` and `limit: {"once_per_days": 30}`.

| kind | fields | meaning |
|---|---|---|
| `percent_off` | `target`, `percent` (≤ 2 decimals), `stackable` | % off each qualifying unit. With `"stackable": true`, it applies after the other item promotions, on the remaining price, so it can stack (no group, limit or cap allowed). |
| `fixed_off` | `target`, `amount` | amount off each qualifying unit, capped at its price |
| `buy_x_get_y` | `buy`, `get`, `buy_qty`, `get_qty` | buy X from `buy`, get Y from `get` free; cheapest qualifying units are the free ones |
| `bundle` | `components: [{target, qty}]`, `bundle_price` | these units together cost `bundle_price` |
| `order_threshold` | `min_subtotal`, `percent` or `amount`, `threshold_on` | order-level discount spread across lines. `"gross"` (default) checks the subtotal before discounts; `"net"` checks it after item promotions, and the search may give up item discounts to stay above it. |

A `target` is `{"skus": [...], "categories": [...]}`. Each unit gets at most one non-stackable item promotion, then its stackable ones. Order-level rules come last, in priority order. At most one rule per exclusivity group applies (across both layers).

## Measured results

`docker compose run --rm -e RPS=200 -e SECONDS=30 harness` on an **Apple M4 MacBook Air** (Docker Desktop; 2 app replicas + Postgres + the load generator on the same machine):

| Check | Result |
|---|---|
| Golden pack (40 hand-computed carts, 10 where greedy is wrong) | 40/40 correct over HTTP across replicas; greedy beaten on all 10; 40/40 replays match across 40 versions |
| 200 concurrent redemptions of a 30-day offer, one customer, both replicas | exactly 1 wins; 199 re-priced without it, reason in trace |
| 20 concurrent `POST /orders` for one quote | 1 order |
| Load: **200 rps × 30 s**, 30-line carts, 500 rules (incl. stackable and net-threshold rules), new version published mid-run | 6,000/6,000 succeeded (201), 0 invariant errors, 0 mixed-version quotes, 200/200 replays match |
| Latency at 200 rps | server-side p95 **9.6 ms** (p99 26.0 ms); engine p95 7.3 ms; client-side p95 15.8 ms. Target: under 50 ms |
| Offline checker (reads the DB directly) | 6,242 quotes and 202 orders consistent; 300 offline replays identical |
| Search exactness | **5 of 6,000 (0.08%)** hit a deterministic bound, down from 61 before the exact subset-sum leaf. A bounded result is still never worse than greedy and is flagged `exact: false`. |

From the test suite (`pytest`, 134 tests):
- **Brute force:** 1,000/1,000 random carts, including stackable rules and net thresholds, equal an independent brute-force solver. Three deliberately broken mutants are each caught: greedy only, saving instead of value, and the net cap ignored.
- **Determinism:** the same cart priced 1,000 times, and in 3 processes with different hash seeds, gives identical output. Shuffling the rule order in the JSON never changes a price or trace (300 random cases).
- **Concurrency:** returns never over-refund, and the 30-day race holds across two connection pools.

`harness/load.py --judge server` (the default) judges latency measured inside the service. `--judge client` judges what the load generator saw.

## Known limits

- **Search bounds.** The search is exact on all 1,200 load-test carts in a sweep, and on 99.92% of quotes in the 200 rps run. When a deterministic bound bites (node budget, total-combinations budget, per-step caps, more than 1,024 order-layer combinations, or the fill-group fallback), the answer is the best found, never worse than greedy, and the trace says `exact: false`. A pathological cart (dozens of overlapping category-wide rules on one category) takes about 2 s.
- **Stackable rules** are percent-only and cannot be grouped or capped, so their effect stays exactly computable per unit.
- **Approvals.** `X-Author` is self-declared. The four-eyes check stops accidents, not a determined insider holding the admin key; a real identity provider would close that.
- **Activation timing.** Activation is pushed by LISTEN/NOTIFY, with a 250 ms poll as backup. It relies on replica clocks agreeing to within about a second (NTP in production). A replica that misses both keeps serving the previous version briefly, and never mixes versions.
- **Caller-supplied visit number.** `visit_number` comes from the ordering channel; the engine doesn't count visits.
- **Quote retention.** Quotes older than 13 months (`QUOTE_RETENTION_MONTHS`) are dropped with their partition and can no longer be replayed. Orders keep their own copy of the price.
- **Persistence is synchronous.** If Postgres is down, quotes fail rather than return prices that can't be audited.

## Future improvements (what I'd do with another week)

1. **Branch, channel and date-window conditions.** Rules like `branches: ["B04"]`, `channels: ["app", "till"]` and `valid_from` / `valid_to`. The quote already carries `branch_id`; the checks would go in the eligibility step, so the search doesn't change. This is the most valuable real-world gap.
2. **Buy-X-get-Y at a percentage** ("buy 2, get the 3rd at 50% off"), not only free. It's one more field on the rule and a different saving per application; the search already handles any saving.
3. **A fully specified tie-break.** Today ties resolve deterministically (greedy seed, then canonical search order). Next would be a documented total order on plans (e.g. compare application counts rule by rule in priority order), checked against the brute-force solver on ties too, not only on totals.
4. **Publish-and-wait.** `POST /rulesets/{v}/publish?wait=true` that returns only once every replica reports the version active. That makes the rollout explicit to the caller, on top of today's scheduled activation and NOTIFY.
5. **An alternative 30-day guard to evaluate:** a Postgres exclusion constraint (`btree_gist`) over (customer, offer, validity range), compared with today's conditional upsert on one row per (customer, offer) for contention and for audit history.
6. **Move the search hot loop to Rust or Cython**, to bring the pathological dense case (about 2 s) well under a second. It was left out because native builds for every target platform can't be verified in the time available, and realistic carts already price in about 12 ms, exactly.
7. Add fixed-amount stackable promotions, and returns that re-price the remaining basket when a deal is broken (today a refund uses the stored allocation).
8. Use real identities for publishing (OIDC, not a shared key plus `X-Author`), and add rule-level approvals.
9. Export OpenTelemetry metrics and logs as well as traces, and add per-rule redemption dashboards.

## Layout

```
app/pricing/   rules.py (JSON DSL) · compiler.py (index) · search.py (branch-and-bound) · spread.py · engine.py · lint.py
app/           main.py (HTTP) · versions.py (snapshots, notify + poll) · orders.py (claims, returns) · partitions.py
               observability.py (Prometheus, OpenTelemetry) · schema.sql
tests/         unit, property (Hypothesis), brute-force reference, golden pack, Postgres concurrency, HTTP API
harness/       demo · compare_strategies · datagen · golden_cases (40 carts) · golden · redeem_race · load · check_invariants · run_all.sh
deploy/        nginx.conf · prometheus.yml
```
