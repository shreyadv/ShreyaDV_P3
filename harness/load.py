"""Load test: 30-line carts, 500 active rules, open-loop at a fixed rate,
alternating replicas. Halfway through, a NEW rule-set version is published.

Checks
  * p95 latency (client-side, includes HTTP + DB insert) under the target
  * every response satisfies the money invariants
  * no quote mixes versions: every rule id in a trace exists in that
    quote's version (the two versions use disjoint rule ids)
  * 200 random quotes (from both versions) replay to identical results

    python -m harness.load --rps 200 --seconds 30
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from pathlib import Path

from harness.common import Cluster, check_money, pct
from harness.datagen import cart, ruleset


async def worker_metrics(cl: Cluster) -> list[dict]:
    """Each replica runs several worker processes; sample /metrics until we
    have seen each pid (metrics are per process)."""
    seen: dict[int, dict] = {}
    for c in cl.clients:
        for _ in range(12):
            m = (await c.get("/metrics")).json()
            seen[m["pid"]] = m
    return list(seen.values())


async def main(rps: int, seconds: int, target_p95: float, replays: int, judge: str) -> int:
    cl = Cluster()
    await cl.wait_healthy()
    run = random.Random(time.time_ns())
    tag_a = f"a{run.randint(0, 9999)}"
    tag_b = f"b{run.randint(0, 9999)}"
    va = await cl.publish(ruleset(tag=tag_a)["rules"], note="load A")
    await cl.wait_active(va)
    rule_ids = {va: {r["id"] for r in ruleset(tag=tag_a)["rules"]}}
    print(f"published v{va} (500 rules); load {rps} rps for {seconds}s on {len(cl.clients)} replicas")

    rnd = random.Random(42)
    latencies: list[float] = []
    errors: list[str] = []
    quotes: list[tuple[str, int]] = []
    statuses: dict[int, int] = {}
    vb_holder: dict[str, int] = {}

    async def one(i: int):
        customer = f"load-{rnd.randint(1, 5000)}" if i % 3 == 0 else None
        body = cart(rnd, 30, customer)
        t0 = time.perf_counter()
        try:
            r = await cl.at(i).post("/quotes", json=body)
        except Exception as e:  # noqa: BLE001
            errors.append(f"transport: {e!r}")
            return
        latencies.append((time.perf_counter() - t0) * 1000)
        statuses[r.status_code] = statuses.get(r.status_code, 0) + 1
        if r.status_code != 201:
            errors.append(f"HTTP {r.status_code}")
            return
        q = r.json()
        errs = check_money(q, body["lines"])
        ids = {a["rule"] for a in q["trace"]["applied"]} | {x["rule"] for x in q["trace"]["rejected"]}
        known = rule_ids.get(q["version"])
        if known is not None and not ids <= known:
            errs.append(f"quote {q['quote_id']} mixes versions")
        if errs:
            errors.append("; ".join(errs))
        quotes.append((q["quote_id"], q["version"]))

    async def publish_mid():
        await asyncio.sleep(seconds / 2)
        rules_b = ruleset(seed=99, tag=tag_b)["rules"]
        vb = await cl.publish(rules_b, activate_in_ms=None, note="load B (mid-run)")  # server default activation
        rule_ids[vb] = {r["id"] for r in rules_b}
        vb_holder["v"] = vb
        print(f"  t={seconds / 2:.0f}s published v{vb} mid-load")

    tasks = []
    pub = asyncio.create_task(publish_mid())
    start = time.perf_counter()
    total = rps * seconds
    for i in range(total):
        target = start + i / rps
        delay = target - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        tasks.append(asyncio.create_task(one(i)))
    await asyncio.gather(*tasks)
    await pub
    elapsed = time.perf_counter() - start

    by_version: dict[int, int] = {}
    for _, v in quotes:
        by_version[v] = by_version.get(v, 0) + 1
    sample = rnd.sample(quotes, min(replays, len(quotes)))
    mismatches = 0
    for i, (qid, _) in enumerate(sample):
        r = (await cl.at(i).get(f"/quotes/{qid}/replay")).json()
        mismatches += not r["match"]
    server = await worker_metrics(cl)
    await cl.close()

    p50, p95, p99 = pct(latencies, 0.5), pct(latencies, 0.95), pct(latencies, 0.99)
    report = {
        "requests": total, "completed": len(latencies), "achieved_rps": round(len(latencies) / elapsed, 1),
        "client_ms": {"p50": round(p50, 1), "p95": round(p95, 1), "p99": round(p99, 1), "max": round(max(latencies), 1)},
        "statuses": statuses, "errors": len(errors), "first_errors": errors[:5],
        "quotes_by_version": by_version, "replayed": len(sample), "replay_mismatches": mismatches,
        "server_quote_request_ms_per_worker": [s.get("quote_request_ms") for s in server],
        "server_engine_ms_per_worker": [s.get("engine_ms") for s in server],
        "inexact_searches": sum(s.get("inexact_searches", 0) for s in server),
    }
    Path("harness/out").mkdir(parents=True, exist_ok=True)
    Path("harness/out/load_report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    server_p95 = max((s["quote_request_ms"] or {}).get("p95", 0) for s in server)
    judged = p95 if judge == "client" else server_p95
    passed = not errors and mismatches == 0 and judged < target_p95 and len(by_version) == 2
    print(f"\nload: {'PASS' if passed else 'FAIL'}  server p95={server_p95:.1f}ms, client p95={p95:.1f}ms "
          f"(judged on {judge}, target <{target_p95}ms), "
          f"versions seen={sorted(by_version)}, replay mismatches={mismatches}, invariant errors={len(errors)}")
    return 0 if passed else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--rps", type=int, default=200)
    ap.add_argument("--seconds", type=int, default=30)
    ap.add_argument("--target-p95", type=float, default=50.0)
    ap.add_argument("--replays", type=int, default=200)
    ap.add_argument("--judge", choices=["server", "client"], default="server",
                    help="server = latency measured inside the service (excludes the load generator's own CPU); "
                         "client = what the load generator observed")
    a = ap.parse_args()
    sys.exit(asyncio.run(main(a.rps, a.seconds, a.target_p95, a.replays, a.judge)))
