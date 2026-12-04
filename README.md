# P3: Promotion and pricing engine with best-price stacking

Shreya DV · Aptos intern hiring 2027 · Problem 3

Marketing publishes promotions as JSON. The engine prices every cart at the **lowest valid total**. It does this deterministically, with a trace of applied and rejected rules. It replays any old quote under the rule-set version it was priced with, and it enforces once-per-30-days offers across replicas.

The design, its trade-offs and failure modes are in **[DESIGN.md](DESIGN.md)**.

## Run it

```bash
docker compose up --build -d          # postgres + 2 app replicas (:8001, :8002) + nginx (:8080)
docker compose run --rm harness       # golden pack, 200-way race, load test, invariant checker
docker compose run --rm harness pytest -q          # 107 tests (unit, property, Postgres concurrency)
docker compose down -v
```

Load-test shape: `docker compose run --rm -e RPS=200 -e SECONDS=30 harness`. See *Measured results* for the cores you need.

**Without Docker** (Python 3.12+ and a local Postgres):

```bash
pip install -r requirements-dev.txt
export DATABASE_URL=postgresql://postgres@localhost:5432/promo
REPLICA_ID=r1 uvicorn app.main:app --port 8001 --workers 2 &
REPLICA_ID=r2 uvicorn app.main:app --port 8002 --workers 2 &
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/postgres pytest -q
./harness/run_all.sh
```

## Try it

```bash
curl -s -XPOST localhost:8080/rulesets -H 'content-type: application/json' -d '{"rules":[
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
| POST | `/rulesets` | Validate, compile and publish a new immutable version. Optional `activate_at`; defaults to now + 1.5 s. |
| GET | `/rulesets/active`, `/rulesets/{v}` | Version this replica serves now / a stored version |
| POST | `/quotes` | Price a cart: `{lines:[{line_id,sku,category,unit_price,qty}], customer?:{id,visit_number}}` |
| GET | `/quotes/{id}`, `/quotes/{id}/replay` | Stored quote / reprice under its own version and compare |
| POST | `/orders` | Redeem a quote: claims once-per-N-days offers atomically, re-prices if one was lost. Idempotent per quote. |
| POST | `/orders/{id}/confirm`, `/cancel` | Make claims permanent / release them |
| POST | `/simulate` | What past quotes (default: last 7 days) would cost under a **draft** rule set |
| GET | `/health`, `/metrics` | Liveness; engine and request latency percentiles (per worker) |

All money is in **integer minor units** (paise or cents).

## Rule JSON

Every rule has `id`, `kind`, and optionally `priority` (higher wins ties), `exclusivity_group`, `max_applications`, `conditions: {"nth_visit": 3}` and `limit: {"once_per_days": 30}`.

| kind | fields | meaning |
|---|---|---|
| `percent_off` | `target`, `percent` (≤ 2 decimals) | % off each qualifying unit |
| `fixed_off` | `target`, `amount` | amount off each qualifying unit, capped at its price |
| `buy_x_get_y` | `buy`, `get`, `buy_qty`, `get_qty` | buy X from `buy`, get Y from `get` free; cheapest qualifying units are the free ones |
| `bundle` | `components: [{target, qty}]`, `bundle_price` | these units together cost `bundle_price` |
| `order_threshold` | `min_subtotal`, `percent` or `amount` | order-level discount if the **gross** subtotal reaches the threshold; spread across lines |

A `target` is `{"skus": [...], "categories": [...]}`. Each unit is used by at most one item-level rule. Order-level rules stack after item rules, in priority order. At most one rule per exclusivity group applies (across both layers).

## Measured results

The harness ran against two replicas (2 uvicorn workers each) and Postgres in a **2-vCPU sandbox**, with the load generator on the same 2 cores:

| Check | Result |
|---|---|
| Golden pack (40 hand-computed carts, 10 where greedy is wrong) | 40/40 correct over HTTP across replicas; greedy beaten on all 10; 40/40 replays match across 40 versions |
| Random carts vs brute-force solver (Hypothesis) | 600/600 equal; a greedy-only mutant is caught |
| Same cart priced 1,000 times; 3 processes with different hash seeds | identical |
| 200 concurrent redemptions of a 30-day offer, one customer, both replicas | exactly 1 wins; 199 re-priced without it, reason in trace |
| 20 concurrent `POST /orders` for one quote | 1 order |
| Load: 30-line carts, 500 rules, new version published mid-run | 0 invariant errors, 0 mixed-version quotes, 200/200 replays match |
| Load latency at **100 rps** (30 s) | server-side p95 **43–50 ms** per worker; engine p95 **19 ms**; client-side p95 102 ms |
| Offline checker (reads the DB directly) | 3,242 quotes and 202 orders consistent; 300 offline replays identical |

**About the 200 rps target.** One quote costs about 13 ms of CPU in total (engine ≈ 8 ms plus validation, JSON and the DB insert). So 200 rps needs about 2.6 cores for the app alone, which a 2-core box can't provide. That's why the run above stops at 100 rps. With 4+ cores, run `RPS=200`. `harness/load.py --judge server` (the default) judges latency measured inside the service. `--judge client` judges what the load generator saw, which also includes the generator's own CPU use.

## Known limits

- **Search bounds.** The search is exact on realistic carts (300/300 in a sweep). For pathological overlap (dozens of category-wide rules on one category) the deterministic bounds bite: the answer is the best found (never worse than greedy), latency is about 1.5 s, and the trace says `exact: false`.
- **Gross threshold.** Spend thresholds use the gross subtotal, and item promotions are non-stackable. Both are deliberate (DESIGN.md §2, §7).
- **Activation timing.** Activation relies on replica clocks agreeing to within about a second (NTP in production). A replica whose poller is more than 1.5 s behind keeps serving the previous version briefly. It never mixes versions.
- **Caller-supplied visit number.** `visit_number` comes from the ordering channel; the engine doesn't count visits.
- **Per-worker metrics.** `/metrics` is per worker process; there's no Prometheus aggregation.
- **No authentication** on `/rulesets` or `/simulate`.
- **Persistence is synchronous.** If Postgres is down, quotes fail rather than return prices that can't be audited.

## Next week

1. Move the search hot loop to bitsets in Rust or Cython, or a process pool, for about 5× headroom per core. Then measure 200 rps on 4 cores.
2. Add stackable item promotions and net-subtotal thresholds (a knapsack-aware bound in the search).
3. Add a publish workflow: auth, a draft → simulate → approve flow, and rule linting ("this rule can never apply").
4. Add a returns endpoint that uses the stored line allocations, and partition `quotes` by month with retention.
5. Add OpenTelemetry traces and Prometheus metrics; push activation via LISTEN/NOTIFY as well as polling.

## Layout

```
app/pricing/   rules.py (JSON DSL) · compiler.py (index) · search.py (branch-and-bound) · spread.py · engine.py
app/           main.py (HTTP) · versions.py (snapshots, activation) · orders.py (claims) · schema.sql
tests/         unit, property (Hypothesis), brute-force reference, golden pack, Postgres concurrency
harness/       datagen · golden_cases (40 carts) · golden · redeem_race · load · check_invariants · run_all.sh
```
