"""Redeeming a quote: where once-per-N-days offers are actually claimed.

Quoting is read-only: it only CHECKS whether the customer already holds an
active claim (so the shopper sees a realistic price). The claim itself is
taken here, at order placement, inside one transaction:

    INSERT ... ON CONFLICT (customer_id, rule_id) DO UPDATE ... WHERE <claim is free>

Postgres takes a row lock on the (customer, offer) key. A concurrent order
for the same customer on another replica blocks on that lock, then re-checks
the WHERE against the committed row, sees an active claim, and updates
nothing -> it lost. Exactly one wins; no global lock, no lost update.

A loser is not an error: the order is re-priced under the SAME rule-set
version with that offer blocked, and the trace says why.

Abandoned orders: a claim starts as 'held' with hold_until = now + 15 min.
If the order is never confirmed the hold simply lapses; the WHERE clause
treats an expired hold as free. No background job is needed.
"""
from __future__ import annotations

import uuid

import asyncpg

from .observability import CLAIMS_LOST, tracer

CLAIM_SQL = """
INSERT INTO offer_claims AS oc (customer_id, rule_id, order_id, status, claimed_at, hold_until, window_days)
VALUES ($1, $2, $3, 'held', now(), now() + make_interval(mins => $5), $4)
ON CONFLICT (customer_id, rule_id) DO UPDATE
   SET order_id = EXCLUDED.order_id, status = 'held', claimed_at = EXCLUDED.claimed_at,
       hold_until = EXCLUDED.hold_until, window_days = EXCLUDED.window_days
 WHERE oc.status = 'released'
    OR (oc.status = 'held' AND oc.hold_until <= now())
    OR (oc.status = 'confirmed' AND oc.claimed_at <= now() - make_interval(days => oc.window_days))
RETURNING order_id
"""

ACTIVE_CLAIMS_SQL = """
SELECT rule_id FROM offer_claims
 WHERE customer_id = $1
   AND ((status = 'held' AND hold_until > now())
     OR (status = 'confirmed' AND claimed_at > now() - make_interval(days => window_days)))
 ORDER BY rule_id
"""


async def active_claims(conn_or_pool, customer_id: str) -> list[str]:
    rows = await conn_or_pool.fetch(ACTIVE_CLAIMS_SQL, customer_id)
    return [r["rule_id"] for r in rows]


def limited_applied(snapshot, result: dict) -> list[str]:
    ids = [a["rule"] for a in result["trace"]["applied"]]
    return sorted(i for i in ids if getattr(snapshot.rules[i], "limit", None) is not None)


class _LostClaim(Exception):
    """Raised inside the savepoint to undo this round's partial wins."""


async def place_order(pool: asyncpg.Pool, quote_row, snapshot, reprice, hold_minutes: int) -> tuple[dict, bool]:
    """Redeem a quote. Returns (order view, created?).

    `reprice(blocked_offers) -> result` re-prices the quote's cart under the
    quote's own version with extra offers blocked.
    """
    with tracer.start_as_current_span("place_order") as span:
        span.set_attribute("promo.quote_id", str(quote_row["id"]))
        return await _place_order(pool, quote_row, snapshot, reprice, hold_minutes)


async def _place_order(pool, quote_row, snapshot, reprice, hold_minutes):
    quote_id = quote_row["id"]
    request = dict(quote_row["request"])
    customer = (request.get("customer") or {}).get("id")
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Serialise concurrent redemptions of the SAME quote (idempotency).
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", str(quote_id))
            existing = await conn.fetchrow("SELECT * FROM orders WHERE quote_id = $1", quote_id)
            if existing:
                return _order_view(existing), False

            order_id = uuid.uuid4()
            result = quote_row["result"]
            blocked = list(request.get("blocked_offers", []))
            lost: list[str] = []
            # Each round either wins every limited offer the current best price
            # uses, or blocks at least one more offer, so it ends after at most
            # (number of limited offers + 1) rounds.
            while True:
                want = limited_applied(snapshot, result)  # sorted -> fixed lock order, no deadlocks
                round_lost: list[str] = []
                try:
                    async with conn.transaction():  # SAVEPOINT
                        for rid in want:
                            won = await conn.fetchval(
                                CLAIM_SQL, customer, rid, order_id,
                                snapshot.rules[rid].limit.once_per_days, hold_minutes,
                            )
                            if won != order_id:
                                round_lost.append(rid)
                        if round_lost:
                            raise _LostClaim()
                except _LostClaim:
                    pass
                for rid in want:
                    outcome = "lost" if rid in round_lost else ("rolled_back" if round_lost else "won")
                    await conn.execute(
                        "INSERT INTO claim_log (customer_id, rule_id, order_id, outcome) VALUES ($1,$2,$3,$4)",
                        customer, rid, order_id, outcome,
                    )
                if not round_lost:
                    break
                CLAIMS_LOST.inc(len(round_lost))
                lost += round_lost
                blocked = sorted(set(blocked) | set(round_lost))
                result = reprice(blocked)

            request["blocked_offers"] = blocked
            row = await conn.fetchrow(
                """INSERT INTO orders (id, quote_id, customer_id, status, version, request, result, total, lost_offers)
                   VALUES ($1, $2, $3, 'pending', $4, $5, $6, $7, $8) RETURNING *""",
                order_id, quote_id, customer, snapshot.version, request, result, result["total"], lost,
            )
            return _order_view(row), True


async def confirm_order(pool: asyncpg.Pool, order_id: uuid.UUID, snapshot_for) -> tuple[int, dict]:
    async with pool.acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE", order_id)
            if order is None:
                return 404, {"error": "order_not_found"}
            if order["status"] == "confirmed":
                return 200, _order_view(order)
            if order["status"] != "pending":
                return 409, {"error": f"order_is_{order['status']}"}
            snapshot = await snapshot_for(order["version"])
            want = limited_applied(snapshot, order["result"])
            held = await conn.fetch(
                "SELECT rule_id FROM offer_claims WHERE order_id = $1 AND status = 'held' FOR UPDATE", order_id
            )
            missing = sorted(set(want) - {r["rule_id"] for r in held})
            if missing:
                # Hold lapsed AND another order took the offer. Do not confirm
                # a price the customer is no longer entitled to.
                return 409, {"error": "offer_hold_lost", "offers": missing, "hint": "request a new quote"}
            await conn.execute(
                "UPDATE offer_claims SET status = 'confirmed', hold_until = NULL WHERE order_id = $1 AND status = 'held'",
                order_id,
            )
            row = await conn.fetchrow(
                "UPDATE orders SET status = 'confirmed', updated_at = now() WHERE id = $1 RETURNING *", order_id
            )
            return 200, _order_view(row)


async def cancel_order(pool: asyncpg.Pool, order_id: uuid.UUID) -> tuple[int, dict]:
    async with pool.acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE", order_id)
            if order is None:
                return 404, {"error": "order_not_found"}
            if order["status"] == "cancelled":
                return 200, _order_view(order)
            if order["status"] == "confirmed":
                # A confirmed order has consumed its offers. Undoing it is a
                # return/refund, which must decide what to give back; simply
                # releasing the claim would let a customer confirm, cancel and
                # use a once-per-30-days offer again. Out of scope here.
                return 409, {"error": "order_confirmed", "hint": "confirmed orders are reversed through a returns flow"}
            await conn.execute(
                "UPDATE offer_claims SET status = 'released', hold_until = NULL WHERE order_id = $1 AND status = 'held'",
                order_id,
            )
            row = await conn.fetchrow(
                "UPDATE orders SET status = 'cancelled', updated_at = now() WHERE id = $1 RETURNING *", order_id
            )
            return 200, _order_view(row)


def _order_view(row) -> dict:
    return {
        "order_id": str(row["id"]),
        "quote_id": str(row["quote_id"]),
        "status": row["status"],
        "version": row["version"],
        "total": row["total"],
        "lost_offers": row["lost_offers"],
        "result": row["result"],
    }


# ---------------------------------------------------------------- returns
def unit_refunds(line: dict) -> list[int]:
    """What each unit of a line is worth back: the line's net spread exactly
    over its units (largest remainder, ties to the last unit). Summing every
    unit gives back exactly the line's net, so repeated partial returns can
    never refund more, or less, than was paid."""
    from .pricing.spread import spread

    return spread(line["net"], [1] * line["qty"])


async def return_items(pool: asyncpg.Pool, order_id: uuid.UUID, items: list[dict], key: str) -> tuple[int, dict]:
    """Return units of a CONFIRMED order. Partial returns refund each unit's
    share; returning everything also gives back any once-per-N-days offer the
    order used (the customer no longer has the benefit). Idempotent per key."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE", order_id)
            if order is None:
                return 404, {"error": "order_not_found"}
            done = await conn.fetchrow(
                "SELECT * FROM order_returns WHERE order_id = $1 AND idempotency_key = $2", order_id, key
            )
            if done is not None:
                return 200, _return_view(done, order["status"])
            if order["status"] != "confirmed":
                return 409, {"error": f"order_is_{order['status']}", "hint": "only confirmed orders can be returned"}

            lines = {l["line_id"]: l for l in order["result"]["lines"]}
            already: dict[str, int] = {}
            for r in await conn.fetch("SELECT lines FROM order_returns WHERE order_id = $1", order_id):
                for l in r["lines"]:
                    already[l["line_id"]] = already.get(l["line_id"], 0) + l["qty"]

            out, refund = [], 0
            seen = set()
            for it in items:
                lid, qty = it["line_id"], it["qty"]
                if lid not in lines or lid in seen:
                    return 422, {"error": "unknown_or_repeated_line", "line_id": lid}
                seen.add(lid)
                left = lines[lid]["qty"] - already.get(lid, 0)
                if not 1 <= qty <= left:
                    return 422, {"error": "qty_exceeds_returnable", "line_id": lid, "returnable": left}
                shares = unit_refunds(lines[lid])
                start = already.get(lid, 0)
                amount = sum(shares[start:start + qty])
                out.append({"line_id": lid, "qty": qty, "refund": amount})
                refund += amount
                already[lid] = start + qty

            row = await conn.fetchrow(
                """INSERT INTO order_returns (id, order_id, idempotency_key, lines, refund)
                   VALUES ($1, $2, $3, $4, $5) RETURNING *""",
                uuid.uuid4(), order_id, key, out, refund,
            )
            status = "confirmed"
            if all(already.get(lid, 0) == l["qty"] for lid, l in lines.items()):
                status = "returned"
                await conn.execute(
                    "UPDATE offer_claims SET status = 'released', hold_until = NULL WHERE order_id = $1", order_id
                )
                await conn.execute("UPDATE orders SET status = 'returned', updated_at = now() WHERE id = $1", order_id)
            return 201, _return_view(row, status)


def _return_view(row, order_status: str) -> dict:
    return {
        "return_id": str(row["id"]),
        "order_id": str(row["order_id"]),
        "lines": row["lines"],
        "refund": row["refund"],
        "order_status": order_status,
    }
