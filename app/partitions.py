"""Monthly partitions for `quotes`: create ahead, drop after retention.

Runs at startup and then hourly on every worker; an advisory lock makes it a
no-op everywhere except the one worker that gets the lock.

Dropping a month removes those quotes (and their replay). Orders are not
affected: an order stores its own copy of the request and the final price.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timezone

import asyncpg

log = logging.getLogger("partitions")
_LOCK = 72_003


def _month_start(d: date, add: int = 0) -> date:
    y, m = divmod(d.year * 12 + (d.month - 1) + add, 12)
    return date(y, m + 1, 1)


def partition_name(month: date) -> str:
    return f"quotes_y{month.year:04d}m{month.month:02d}"


async def maintain(conn: asyncpg.Connection, today: date, ahead: int = 2, retention_months: int = 13) -> dict:
    """Create partitions for this month and the next `ahead` months; drop
    monthly partitions that end before (this month - retention_months)."""
    created, dropped = [], []
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", _LOCK)
        existing = {r["relname"] for r in await conn.fetch(
            """SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
               JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = 'quotes'""")}
        for k in range(ahead + 1):
            start, end = _month_start(today, k), _month_start(today, k + 1)
            name = partition_name(start)
            if name not in existing:
                await conn.execute(
                    f"CREATE TABLE {name} PARTITION OF quotes FOR VALUES FROM ('{start}') TO ('{end}')"
                )
                created.append(name)
        cutoff = _month_start(today, -retention_months)
        for name in sorted(existing):
            if not name.startswith("quotes_y"):
                continue
            month = date(int(name[8:12]), int(name[13:15]), 1)
            if _month_start(month, 1) <= cutoff:
                await conn.execute(f"DROP TABLE {name}")
                dropped.append(name)
    if created or dropped:
        log.info("quote partitions: created %s, dropped %s", created, dropped)
    return {"created": created, "dropped": dropped}


async def maintain_forever(pool: asyncpg.Pool, retention_months: int, interval_s: float = 3600) -> None:
    while True:
        try:
            async with pool.acquire() as conn:
                await maintain(conn, datetime.now(timezone.utc).date(), retention_months=retention_months)
        except Exception:
            log.exception("partition maintenance failed")
        await asyncio.sleep(interval_s)
