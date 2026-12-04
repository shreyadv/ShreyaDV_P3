"""Run the 40-cart golden pack over HTTP across both replicas, then replay
every golden quote on the OTHER replica (each case has its own rule-set
version, so this also proves replay under old versions).

    python -m harness.golden
"""
from __future__ import annotations

import asyncio
import sys
import uuid

from harness.common import Cluster, check_money
from harness.golden_cases import CASES


async def run_case(cl: Cluster, i: int, c: dict, run_id: str) -> tuple[bool, str, str | None]:
    version = await cl.publish(c["rules"], immediate=True, note=f"golden {c['id']}")
    await cl.wait_active(version)
    body = {"lines": c["lines"]}
    if c["customer"] is not None:
        body["customer"] = {"id": f"golden-{run_id}-{c['id']}", **c["customer"]}
    for rid in c["already_redeemed"]:  # make the claim real: quote, order, confirm
        q = (await cl.at(i).post("/quotes", json=body)).json()
        o = (await cl.at(i).post("/orders", json={"quote_id": q["quote_id"]})).json()
        r = await cl.at(i).post(f"/orders/{o['order_id']}/confirm")
        assert r.status_code == 200 and rid in [a["rule"] for a in q["trace"]["applied"]]
    r = await cl.at(i + 1).post("/quotes", json=body)
    if r.status_code != 201:
        return False, f"HTTP {r.status_code}: {r.text[:200]}", None
    q = r.json()
    problems = check_money(q, c["lines"])
    if q["version"] != version:
        problems.append(f"priced under v{q['version']}, expected v{version}")
    if q["total"] != c["expected_total"]:
        problems.append(f"total {q['total']} != expected {c['expected_total']}")
    if c["line_order_discounts"] and [l["order_discount"] for l in q["lines"]] != c["line_order_discounts"]:
        problems.append("line allocation differs")
    if c["greedy_total"] is not None:
        s = q["trace"]["search"]
        greedy = q["gross"] - s["greedy_item_saving"] - q["order_discount"]
        if not q["total"] < greedy:
            problems.append(f"did not beat greedy ({greedy})")
    return not problems, "; ".join(problems) or "ok", q["quote_id"]


async def main() -> int:
    cl = Cluster()
    await cl.wait_healthy()
    run_id = uuid.uuid4().hex[:6]
    ok = 0
    quote_ids = []
    greedy_wrong = 0
    print(f"{'case':5} {'result':6} {'expected':>9}  detail")
    for i, c in enumerate(CASES):
        passed, msg, qid = await run_case(cl, i, c, run_id)
        ok += passed
        greedy_wrong += passed and c["greedy_total"] is not None
        if qid:
            quote_ids.append((i, qid))
        print(f"{c['id']:5} {'PASS' if passed else 'FAIL':6} {c['expected_total']:>9}  {msg if not passed else c['why']}")

    replay_ok = 0
    for i, qid in quote_ids:  # replay on the replica that did NOT price it
        r = (await cl.at(i).get(f"/quotes/{qid}/replay")).json()
        replay_ok += r["match"]
    await cl.close()
    print(f"\ngolden: {ok}/{len(CASES)} correct, greedy beaten on {greedy_wrong} adversarial carts, "
          f"replay matched {replay_ok}/{len(quote_ids)} (across {len(quote_ids)} rule-set versions)")
    return 0 if ok == len(CASES) and replay_ok == len(quote_ids) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
