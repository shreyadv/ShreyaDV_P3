#!/usr/bin/env bash
# Runs the full harness against a running stack (docker compose up).
#   REPLICAS      comma-separated replica URLs (default http://localhost:8001,http://localhost:8002)
#   DATABASE_URL  for the offline invariant checker (default postgresql://postgres:postgres@localhost:5432/promo)
#   RPS / SECONDS load-test shape (default 200 rps for 30 s)
set -u
cd "$(dirname "$0")/.."
export REPLICAS="${REPLICAS:-http://localhost:8001,http://localhost:8002}"
export DATABASE_URL="${DATABASE_URL:-postgresql://postgres:postgres@localhost:5432/promo}"
RPS="${RPS:-200}"
SECONDS_="${SECONDS:-30}"

PY="${PYTHON:-python3}"
status=0
step() { echo; echo "==================== $1"; shift; "$@" || status=1; }

step "1/4 golden pack (40 carts, both replicas, replay)" "$PY" -m harness.golden
step "2/4 once-per-30-days race (200 concurrent orders, both replicas)" "$PY" -m harness.redeem_race --n 200
step "3/4 load: ${RPS} rps x ${SECONDS_}s, 30-line carts, 500 rules, publish mid-run" \
     "$PY" -m harness.load --rps "$RPS" --seconds "$SECONDS_"
step "4/4 offline invariants (reads the database directly)" "$PY" -m harness.check_invariants

echo
[ $status -eq 0 ] && echo "HARNESS: ALL PASSED" || echo "HARNESS: FAILURES (see above)"
exit $status
