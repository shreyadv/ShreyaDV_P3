"""Offline invariant checker: reads the database directly (not the API).

  1. money     : every stored quote and order satisfies the exact-sum rules
  2. versions  : quote.version == result.version == trace.version, and every
                 rule id in a trace exists in that version's rule set
  3. offers    : for each (customer, once-per-N-days offer) the CONFIRMED
                 orders that used it are at least N days apart
  4. replay    : a random sample of quotes is re-priced in-process from the
                 stored rule-set document and must give the identical outcome
                 (totals, lines, applied/rejected rules and reasons)

    DATABASE_URL=postgresql://... python -m harness.check_invariants
"""
from __future__ import annotations

import asyncio
import os
import random
import sys

import asyncpg

from app.db import _init_conn
from app.pricing.compiler import compile_ruleset
from app.pricing.engine import CartLine, PricingContext, outcome, price_cart
from app.pricing.rules import parse_ruleset
from harness.common import check_money

DSN = os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/promo")


async def main(sample: int = 300) -> int:
    conn = await asyncpg.connect(DSN)
    await _init_conn(conn)
    docs = {r["version"]: r["doc"] for r in await conn.fetch("SELECT version, doc FROM rule_sets")}
    ids = {v: {r["id"] for r in d["rules"]} for v, d in docs.items()}
    limits = {v: {r["id"]: r["limit"]["once_per_days"] for r in d["rules"] if r.get("limit")} for v, d in docs.items()}
    problems: list[str] = []

    n_quotes = 0
    quote_ids = []
    async with conn.transaction():
        async for q in conn.cursor("SELECT id, version, request, result FROM quotes"):
            n_quotes += 1
            quote_ids.append(q["id"])
            res = q["result"]
            for e in check_money(res, q["request"]["lines"]):
                problems.append(f"quote {q['id']}: {e}")
            if not (q["version"] == res["version"] == res["trace"]["version"]):
                problems.append(f"quote {q['id']}: version mismatch")
            used = {a["rule"] for a in res["trace"]["applied"]} | {r["rule"] for r in res["trace"]["rejected"]}
            if not used <= ids[q["version"]]:
                problems.append(f"quote {q['id']}: rules from another version {sorted(used - ids[q['version']])[:3]}")

    orders = await conn.fetch("SELECT id, customer_id, status, version, request, result, created_at FROM orders")
    confirmed: dict[tuple, list] = {}
    for o in orders:
        for e in check_money(o["result"], o["request"]["lines"]):
            problems.append(f"order {o['id']}: {e}")
        if o["status"] != "confirmed":
            continue
        for a in o["result"]["trace"]["applied"]:
            days = limits[o["version"]].get(a["rule"])
            if days:
                confirmed.setdefault((o["customer_id"], a["rule"], days), []).append(o["created_at"])
    for (cust, rule, days), times in confirmed.items():
        times.sort()
        for t1, t2 in zip(times, times[1:]):
            if (t2 - t1).total_seconds() < days * 86400:
                problems.append(f"offer {rule} confirmed twice within {days} days for {cust}")

    snaps = {}
    mismatches = 0
    picked = random.Random(7).sample(quote_ids, min(sample, len(quote_ids)))
    for qid in picked:
        q = await conn.fetchrow("SELECT version, request, result FROM quotes WHERE id = $1", qid)
        v = q["version"]
        snaps.setdefault(v, compile_ruleset(v, parse_ruleset(docs[v])))
        req = q["request"]
        c = req.get("customer") or {}
        again = price_cart(snaps[v], [CartLine(**l) for l in req["lines"]],
                           PricingContext(c.get("id"), c.get("visit_number"), tuple(req.get("blocked_offers", []))))
        if outcome(again) != outcome(q["result"]):
            mismatches += 1
            problems.append(f"quote {qid}: offline replay differs")
    await conn.close()

    print(f"checked {n_quotes} quotes, {len(orders)} orders, {len(confirmed)} (customer, offer) pairs, "
          f"{len(picked)} offline replays ({mismatches} mismatches), {len(docs)} rule-set versions")
    for p in problems[:20]:
        print("  VIOLATION:", p)
    print("invariants:", "PASS" if not problems else f"FAIL ({len(problems)} violations)")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
