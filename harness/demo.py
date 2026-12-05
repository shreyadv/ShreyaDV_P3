"""A narrated 2-minute tour for evaluators. Every claim is shown live over
HTTP, alternating between the two replicas.

    docker compose run --rm harness python -m harness.demo
"""
from __future__ import annotations

import asyncio
import sys
import uuid

from harness.common import ADMIN_KEY, Cluster

ADMIN = {"X-Admin-Key": ADMIN_KEY}


def scene(n: int, title: str) -> None:
    print(f"\n━━ {n}. {title} " + "━" * max(0, 60 - len(title)))


def line(sku, price, qty=1, cat=""):
    return {"line_id": f"{sku}-{uuid.uuid4().hex[:4]}", "sku": sku, "category": cat, "unit_price": price, "qty": qty}


async def publish(cl: Cluster, rules) -> int:
    v = await cl.publish(rules)
    await cl.wait_active(v)
    return v


async def main() -> int:
    cl = Cluster()
    await cl.wait_healthy()

    scene(1, "Greedy is wrong; the search is not")
    X = {"id": "X", "kind": "buy_x_get_y", "buy": {"categories": ["shirts"]}, "get": {"skus": ["cap"]}, "buy_qty": 2, "get_qty": 1}
    Y = {"id": "Y", "kind": "percent_off", "target": {"categories": ["shirts"]}, "percent": 40}
    v1 = await publish(cl, [X, Y])
    cart = {"lines": [line("shirt", 2000, 2, "shirts"), line("cap", 1000, 1, "hats")]}
    q1 = (await cl.at(0).post("/quotes", json=cart)).json()
    s = q1["trace"]["search"]
    print(f"   2 shirts @ 20.00 + cap @ 10.00, rules X (buy 2 shirts get cap free) and Y (40% off shirts), v{v1}")
    print(f"   biggest-saving-first would charge {(q1['gross'] - s['greedy_item_saving']) / 100:.2f}")
    print(f"   this engine charges {q1['total'] / 100:.2f}: applied {[(a['rule'], a['units']) for a in q1['trace']['applied']]}")
    print(f"   rejected {q1['trace']['rejected']}")

    scene(2, "An auditor replays a quote after the rules changed")
    v2 = await publish(cl, [{**Y, "percent": 10}])
    r = (await cl.at(1).get(f"/quotes/{q1['quote_id']}/replay")).json()
    q_now = (await cl.at(1).post("/quotes", json=cart)).json()
    print(f"   v{v2} is live now; the same cart costs {q_now['total'] / 100:.2f} today")
    print(f"   replay of the v{v1} quote on the OTHER replica: total {r['replayed_total'] / 100:.2f}, match={r['match']}")

    scene(3, "Once-per-30-days: 100 orders, same customer, same second, 2 replicas")
    offer = {"id": "WELCOME", "kind": "fixed_off", "target": {"skus": ["latte"]}, "amount": 150, "limit": {"once_per_days": 30}}
    await publish(cl, [offer])
    who = {"id": f"demo-{uuid.uuid4().hex[:6]}"}
    body = {"customer": who, "lines": [line("latte", 400)]}
    quotes = await asyncio.gather(*[cl.at(i).post("/quotes", json=body) for i in range(100)])
    orders = await asyncio.gather(*[cl.at(i + 1).post("/orders", json={"quote_id": q.json()["quote_id"]})
                                    for i, q in enumerate(quotes)])
    totals = sorted(o.json()["total"] for o in orders)
    print(f"   every quote showed the offer; at order time: {totals.count(250)} order paid 2.50, "
          f"{totals.count(400)} paid 4.00 with reason "
          f"'{[x['reason'] for x in orders[-1].json()['result']['trace']['rejected']][0] if totals[-1] == 400 else '-'}'")

    scene(4, "Money splits to the paisa, and returns refund exactly that")
    await publish(cl, [{"id": "TEN", "kind": "order_threshold", "min_subtotal": 0, "amount": 1000}])
    lines = [line("p", 1000), line("q", 1000), line("r", 1000)]
    q = (await cl.at(0).post("/quotes", json={"customer": {"id": "demo-ret"}, "lines": lines})).json()
    print(f"   10.00 off three 10.00 lines -> {[l['order_discount'] for l in q['lines']]} (sums to {q['order_discount']})")
    o = (await cl.at(1).post("/orders", json={"quote_id": q["quote_id"]})).json()
    await cl.at(0).post(f"/orders/{o['order_id']}/confirm")
    ret = (await cl.at(1).post(f"/orders/{o['order_id']}/returns", json={"lines": [{"line_id": lines[2]["line_id"], "qty": 1}]},
                               headers={"Idempotency-Key": "demo"})).json()
    print(f"   return the third line -> refund {ret['refund'] / 100:.2f}; cancel a confirmed order -> "
          f"HTTP {(await cl.at(0).post(f'/orders/{o['order_id']}/cancel')).status_code}")

    scene(5, "Stacking and a spend threshold measured AFTER item discounts")
    await publish(cl, [
        {"id": "P10", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 10},
        {"id": "NET", "kind": "order_threshold", "min_subtotal": 2000, "amount": 500, "threshold_on": "net"},
    ])
    q = (await cl.at(1).post("/quotes", json={"lines": [line("x", 1100, 2)]})).json()
    print("   two 11.00 items, 10% off each, 'spend 20.00 after discounts get 5.00 off'")
    print(f"   discount both -> 19.80; neither -> 17.00; the engine finds one -> {q['total'] / 100:.2f} "
          f"{[(a['rule'], a['saving']) for a in q['trace']['applied']]}")

    scene(6, "Marketing workflow: lint, simulate, four-eyes approval")
    dup = [Y, {**Y, "id": "Y2"}]
    d = (await cl.at(0).post("/drafts", json={"rules": dup, "note": "demo"}, headers={**ADMIN, "X-Author": "asha"})).json()
    print(f"   lint on the draft: {d['lint']}")
    r1 = await cl.at(0).post(f"/drafts/{d['draft_id']}/approve", json={}, headers={**ADMIN, "X-Author": "ravi"})
    sim = (await cl.at(0).post(f"/drafts/{d['draft_id']}/simulate", json={}, headers=ADMIN)).json()["simulation"]
    r2 = await cl.at(0).post(f"/drafts/{d['draft_id']}/approve", json={}, headers={**ADMIN, "X-Author": "asha"})
    r3 = (await cl.at(0).post(f"/drafts/{d['draft_id']}/approve", json={}, headers={**ADMIN, "X-Author": "ravi"})).json()
    print(f"   approve before simulating -> {r1.status_code}; simulated {sim['quotes']} past quotes "
          f"(delta {sim['delta'] / 100:+.2f}); author approves own draft -> {r2.status_code}; "
          f"colleague approves -> published v{r3['version']}")

    await cl.close()
    print("\nDone. Full proof: docker compose run --rm harness   (golden pack, 200-way race, 200 rps load, invariants)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
