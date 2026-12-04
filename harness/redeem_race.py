"""200 concurrent redemptions of a once-per-30-days offer by ONE customer,
split across both replicas. Exactly one order may get the offer; every other
order must be re-priced without it, with the reason in its trace.

Also: 20 concurrent POST /orders for the SAME quote -> one order (idempotent).

    python -m harness.redeem_race --n 200
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

from harness.common import Cluster

OFFER = {"id": "RACE30", "kind": "fixed_off", "target": {"skus": ["latte"]}, "amount": 150,
         "limit": {"once_per_days": 30}, "priority": 9}
OTHER = {"id": "LATTE10", "kind": "percent_off", "target": {"skus": ["latte"]}, "percent": 10}
CART = [{"line_id": "l1", "sku": "latte", "category": "coffee", "unit_price": 400, "qty": 1}]


async def main(n: int) -> int:
    cl = Cluster(timeout=60)
    await cl.wait_healthy()
    v = await cl.publish([OFFER, OTHER], note="redeem race")
    await cl.wait_active(v)
    customer = f"race-{uuid.uuid4().hex[:8]}"
    body = {"customer": {"id": customer}, "lines": CART}

    quotes = await asyncio.gather(*[cl.at(i).post("/quotes", json=body) for i in range(n)])
    qids = [q.json()["quote_id"] for q in quotes]
    assert all("RACE30" in [a["rule"] for a in q.json()["trace"]["applied"]] for q in quotes), "offer missing at quote time"

    orders = await asyncio.gather(*[cl.at(i + 1).post("/orders", json={"quote_id": q}) for i, q in enumerate(qids)])
    data = [o.json() for o in orders]
    with_offer = [d for d in data if "RACE30" in [a["rule"] for a in d["result"]["trace"]["applied"]]]
    without = [d for d in data if d["lost_offers"] == ["RACE30"]]
    traced = all({"rule": "RACE30", "reason": "customer_limit:already_redeemed_within_30_days"}
                 in d["result"]["trace"]["rejected"] for d in without)

    # idempotency: hammer one quote
    q = (await cl.at(0).post("/quotes", json={"lines": CART})).json()["quote_id"]
    same = await asyncio.gather(*[cl.at(i).post("/orders", json={"quote_id": q}) for i in range(20)])
    ids = {s.json()["order_id"] for s in same}
    created = sum(s.status_code == 201 for s in same)
    await cl.close()

    ok = len(with_offer) == 1 and len(without) == n - 1 and traced and len(ids) == 1 and created == 1
    print(f"race: {n} concurrent orders for {customer} across {len(cl.clients)} replicas -> "
          f"{len(with_offer)} got the offer (total {with_offer[0]['total'] if with_offer else '-'}), "
          f"{len(without)} re-priced without it (total {without[0]['total'] if without else '-'}), reason traced={traced}")
    print(f"idempotency: 20 concurrent POST /orders for one quote -> {len(ids)} order id, {created} created")
    print("redeem_race:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200)
    sys.exit(asyncio.run(main(ap.parse_args().n)))
