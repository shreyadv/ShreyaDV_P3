"""Concurrency + state tests against a real Postgres.

Needs TEST_DATABASE_URL (default postgresql://postgres@localhost:5432/postgres);
skipped if Postgres is not reachable. Two separate connection pools stand in
for two replicas: the guarantees come from the database, not from Python.
"""
import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
import pytest_asyncio

from app import orders
from app.db import create_pool
from app.pricing.compiler import compile_ruleset
from app.pricing.engine import CartLine, PricingContext, price_cart
from app.pricing.rules import parse_ruleset
from app.versions import VersionCache

ADMIN_URL = os.getenv("TEST_DATABASE_URL", "postgresql://postgres@localhost:5432/postgres")
pytestmark = pytest.mark.asyncio(loop_scope="module")

RULES = {"rules": [
    {"id": "ONCE", "kind": "fixed_off", "target": {"skus": ["latte"]}, "amount": 150, "limit": {"once_per_days": 30}},
    {"id": "TEN", "kind": "percent_off", "target": {"skus": ["latte"]}, "percent": 10},
]}
LINES = [{"line_id": "l1", "sku": "latte", "category": "coffee", "unit_price": 400, "qty": 1}]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def pools():
    try:
        admin = await asyncpg.connect(ADMIN_URL, timeout=3)
    except Exception:
        pytest.skip("Postgres not reachable")
    name = f"promo_test_{uuid.uuid4().hex[:8]}"
    await admin.execute(f'CREATE DATABASE "{name}"')
    url = ADMIN_URL.rsplit("/", 1)[0] + "/" + name
    replica_a = await create_pool(url, 20)
    replica_b = await create_pool(url, 20)
    doc = parse_ruleset(RULES)
    snap = compile_ruleset(1, doc)
    await replica_a.execute(
        "INSERT INTO rule_sets (version, doc, checksum, activate_at) VALUES (1, $1, $2, now())",
        doc.model_dump(mode="json"), snap.checksum,
    )
    yield replica_a, replica_b, snap
    await replica_a.close()
    await replica_b.close()
    await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    await admin.close()


async def make_quote(pool, snap, customer, lines=LINES):
    request = {"customer": {"id": customer}, "lines": lines,
               "blocked_offers": await orders.active_claims(pool, customer)}
    result = price_cart(snap, [CartLine(**l) for l in lines], PricingContext(customer, None, tuple(request["blocked_offers"])))
    qid = uuid.uuid4()
    await pool.execute("INSERT INTO quotes (id, version, request, result, total) VALUES ($1, 1, $2, $3, $4)",
                       qid, request, result, result["total"])
    return await pool.fetchrow("SELECT * FROM quotes WHERE id = $1", qid)


def repricer(snap, row):
    def reprice(blocked):
        req = row["request"]
        c = req["customer"]
        return price_cart(snap, [CartLine(**l) for l in req["lines"]], PricingContext(c["id"], None, tuple(blocked)))
    return reprice


async def place(pool, snap, row, hold=15):
    return await orders.place_order(pool, row, snap, repricer(snap, row), hold)


async def test_200_concurrent_redemptions_across_two_replicas_exactly_one_wins(pools):
    a, b, snap = pools
    customer = "race-customer"
    quotes = [await make_quote(a, snap, customer) for _ in range(200)]
    assert all("ONCE" in [x["rule"] for x in q["result"]["trace"]["applied"]] for q in quotes)

    results = await asyncio.gather(*[place(a if i % 2 else b, snap, q) for i, q in enumerate(quotes)])
    winners = [o for o, _ in results if o["lost_offers"] == []]
    losers = [o for o, _ in results if o["lost_offers"] == ["ONCE"]]
    assert len(winners) == 1 and len(losers) == 199
    assert winners[0]["total"] == 400 - 150
    for o in losers:  # priced without the offer, with the reason in the trace
        assert o["total"] == 400 - 40
        assert {"rule": "ONCE", "reason": "customer_limit:already_redeemed_within_30_days"} in o["result"]["trace"]["rejected"]
    assert await a.fetchval("SELECT count(*) FROM offer_claims WHERE customer_id = $1", customer) == 1


async def test_order_is_idempotent_per_quote(pools):
    a, b, snap = pools
    q = await make_quote(a, snap, "idem")
    results = await asyncio.gather(*[place(a if i % 2 else b, snap, q) for i in range(20)])
    ids = {o["order_id"] for o, _ in results}
    assert len(ids) == 1 and sum(created for _, created in results) == 1


async def test_quote_shows_offer_blocked_after_confirm(pools):
    a, _, snap = pools
    q1 = await make_quote(a, snap, "blocked")
    o1, _ = await place(a, snap, q1)
    assert (await orders.confirm_order(a, uuid.UUID(o1["order_id"]), _snap(snap)))[0] == 200
    q2 = await make_quote(a, snap, "blocked")
    assert q2["result"]["total"] == 360
    assert q2["request"]["blocked_offers"] == ["ONCE"]


async def test_abandoned_hold_lapses_then_first_order_cannot_confirm(pools):
    a, _, snap = pools
    q1 = await make_quote(a, snap, "abandon")
    o1, _ = await place(a, snap, q1, hold=0)  # hold expires immediately: shopper walked away
    q2 = await make_quote(a, snap, "abandon")
    assert q2["result"]["total"] == 250  # offer available again, no job needed
    o2, _ = await place(a, snap, q2)
    assert o2["lost_offers"] == []
    code, body = await orders.confirm_order(a, uuid.UUID(o1["order_id"]), _snap(snap))
    assert code == 409 and body["error"] == "offer_hold_lost"
    assert (await orders.confirm_order(a, uuid.UUID(o2["order_id"]), _snap(snap)))[0] == 200


async def test_cancel_releases_claim(pools):
    a, _, snap = pools
    q1 = await make_quote(a, snap, "cancel")
    o1, _ = await place(a, snap, q1)
    await orders.cancel_order(a, uuid.UUID(o1["order_id"]))
    o2, _ = await place(a, snap, await make_quote(a, snap, "cancel"))
    assert o2["lost_offers"] == [] and o2["total"] == 250


async def test_confirmed_order_cannot_be_cancelled_to_reuse_the_offer(pools):
    a, _, snap = pools
    o1, _ = await place(a, snap, await make_quote(a, snap, "no-reuse"))
    assert (await orders.confirm_order(a, uuid.UUID(o1["order_id"]), _snap(snap)))[0] == 200
    code, body = await orders.cancel_order(a, uuid.UUID(o1["order_id"]))
    assert code == 409 and body["error"] == "order_confirmed"
    claim = await a.fetchrow("SELECT status FROM offer_claims WHERE customer_id = 'no-reuse'")
    assert claim["status"] == "confirmed"
    o2, _ = await place(a, snap, await make_quote(a, snap, "no-reuse"))
    assert o2["total"] == 360  # still blocked for 30 days


async def test_window_expires_after_30_days(pools):
    a, _, snap = pools
    o1, _ = await place(a, snap, await make_quote(a, snap, "window"))
    await orders.confirm_order(a, uuid.UUID(o1["order_id"]), _snap(snap))
    await a.execute("UPDATE offer_claims SET claimed_at = now() - interval '29 days' WHERE customer_id = 'window'")
    o2, _ = await place(a, snap, await make_quote(a, snap, "window"))
    assert o2["lost_offers"] == []  # quote already excluded it (blocked) -> nothing to lose
    assert o2["total"] == 360
    await a.execute("UPDATE offer_claims SET claimed_at = now() - interval '31 days' WHERE customer_id = 'window'")
    o3, _ = await place(a, snap, await make_quote(a, snap, "window"))
    assert o3["total"] == 250


async def test_version_activation_is_scheduled_and_snapshots_are_immutable(pools):
    a, _, _ = pools
    cache = VersionCache()
    await cache.refresh(a)
    v1 = cache.active()
    assert v1.version == 1
    later = datetime.now(timezone.utc) + timedelta(seconds=30)
    doc2 = parse_ruleset({"rules": [{"id": "NEW", "kind": "percent_off", "target": {"skus": ["latte"]}, "percent": 50}]})
    await a.execute("INSERT INTO rule_sets (version, doc, checksum, activate_at) VALUES (2, $1, 'x', $2)",
                    doc2.model_dump(mode="json"), later)
    await cache.refresh(a)
    assert cache.active().version == 1  # loaded, not yet active
    assert cache.active(now=later.timestamp() + 0.001).version == 2
    assert "NEW" not in v1.rules  # an in-flight quote's snapshot never changes


def _snap(snap):
    async def get(_version):
        return snap
    return get


THREE_LATTES = [{"line_id": "l1", "sku": "latte", "category": "coffee", "unit_price": 400, "qty": 3}]


async def confirmed_order(a, snap, customer, lines=THREE_LATTES):
    o, _ = await place(a, snap, await make_quote(a, snap, customer, lines))
    assert (await orders.confirm_order(a, uuid.UUID(o["order_id"]), _snap(snap)))[0] == 200
    return uuid.UUID(o["order_id"]), o


async def test_partial_then_full_return_refunds_exactly_what_was_paid(pools):
    a, _, snap = pools
    oid, o = await confirmed_order(a, snap, "ret-full")
    assert o["total"] == 1200 - 150 - 40 - 40  # ONCE on one unit, 10% on the other two -> 970
    code, r1 = await orders.return_items(a, oid, [{"line_id": "l1", "qty": 1}], "k1")
    assert code == 201 and r1["refund"] == 323 and r1["order_status"] == "confirmed"
    # partial return: the offer was used, so the claim stays
    assert await a.fetchval("SELECT status FROM offer_claims WHERE customer_id = 'ret-full'") == "confirmed"
    code, r2 = await orders.return_items(a, oid, [{"line_id": "l1", "qty": 2}], "k2")
    assert code == 201 and r2["refund"] == 647 and r2["order_status"] == "returned"
    assert r1["refund"] + r2["refund"] == o["total"]  # never more, never less than paid
    # everything came back, so the once-per-30-days offer is given back too
    assert await a.fetchval("SELECT status FROM offer_claims WHERE customer_id = 'ret-full'") == "released"
    o2, _ = await place(a, snap, await make_quote(a, snap, "ret-full"))
    assert o2["total"] == 250


async def test_return_is_idempotent_and_bounded(pools):
    a, _, snap = pools
    oid, _ = await confirmed_order(a, snap, "ret-idem")
    first = await orders.return_items(a, oid, [{"line_id": "l1", "qty": 2}], "same-key")
    again = await orders.return_items(a, oid, [{"line_id": "l1", "qty": 2}], "same-key")
    assert first[0] == 201 and again[0] == 200 and first[1]["return_id"] == again[1]["return_id"]
    code, body = await orders.return_items(a, oid, [{"line_id": "l1", "qty": 2}], "other-key")
    assert code == 422 and body["returnable"] == 1
    code, body = await orders.return_items(a, oid, [{"line_id": "nope", "qty": 1}], "k3")
    assert code == 422


async def test_only_confirmed_orders_can_be_returned(pools):
    a, _, snap = pools
    o, _ = await place(a, snap, await make_quote(a, snap, "ret-pending", THREE_LATTES))
    code, body = await orders.return_items(a, uuid.UUID(o["order_id"]), [{"line_id": "l1", "qty": 1}], "k")
    assert code == 409


async def test_concurrent_returns_never_over_refund(pools):
    a, b, snap = pools
    oid, o = await confirmed_order(a, snap, "ret-race")
    results = await asyncio.gather(*[
        orders.return_items(a if i % 2 else b, oid, [{"line_id": "l1", "qty": 1}], f"race-{i}") for i in range(10)
    ])
    ok = [r for code, r in results if code == 201]
    assert len(ok) == 3 and sum(r["refund"] for r in ok) == o["total"]


async def test_publish_notification_loads_version_without_polling(pools):
    a, _, _ = pools
    cache = VersionCache()
    await cache.refresh(a)
    known = max(cache.loaded)
    dsn = a._connect_args[0]
    task = asyncio.create_task(cache.listen_forever(dsn, a))
    await asyncio.sleep(0.3)  # listener connected
    doc = parse_ruleset({"rules": [{"id": "N", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 5}]})
    async with a.acquire() as conn:
        async with conn.transaction():
            await conn.execute("INSERT INTO rule_sets (version, doc, checksum, activate_at) VALUES ($1, $2, 'n', now())",
                               known + 1, doc.model_dump(mode="json"))
            await conn.execute("SELECT pg_notify('rule_sets', $1)", str(known + 1))
    for _ in range(40):  # no refresh() call here: only the notification can load it
        if known + 1 in cache.loaded:
            break
        await asyncio.sleep(0.05)
    task.cancel()
    assert known + 1 in cache.loaded and cache.notifications >= 1
