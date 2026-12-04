import os
import uuid
from datetime import date, datetime, timezone

import asyncpg
import pytest
import pytest_asyncio

from app.db import create_pool
from app.partitions import _month_start, maintain, partition_name

ADMIN_URL = os.getenv("TEST_DATABASE_URL", "postgresql://postgres@localhost:5432/postgres")
aio = pytest.mark.asyncio(loop_scope="module")


def test_month_arithmetic_rolls_over_years():
    assert _month_start(date(2026, 12, 5), 1) == date(2027, 1, 1)
    assert _month_start(date(2026, 1, 31), -1) == date(2025, 12, 1)
    assert _month_start(date(2026, 3, 15), -13) == date(2025, 2, 1)
    assert partition_name(date(2027, 1, 1)) == "quotes_y2027m01"


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def pool():
    try:
        admin = await asyncpg.connect(ADMIN_URL, timeout=3)
    except Exception:
        pytest.skip("Postgres not reachable")
    name = f"promo_part_{uuid.uuid4().hex[:8]}"
    await admin.execute(f'CREATE DATABASE "{name}"')
    p = await create_pool(ADMIN_URL.rsplit("/", 1)[0] + "/" + name, 5)
    await p.execute("INSERT INTO rule_sets (version, doc, checksum, activate_at) VALUES (1, '{\"rules\": []}', 'x', now())")
    yield p
    await p.close()
    await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    await admin.close()


async def partitions(p):
    rows = await p.fetch("""SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
                            JOIN pg_class t ON t.oid = i.inhparent WHERE t.relname = 'quotes'""")
    return {r["relname"] for r in rows}


async def insert_quote(p, at: datetime) -> uuid.UUID:
    qid = uuid.uuid4()
    await p.execute("INSERT INTO quotes (id, version, request, result, total, created_at) VALUES ($1, 1, '{}', '{}', 0, $2)",
                    qid, at)
    return qid


@aio
async def test_startup_creates_this_and_next_two_months(pool):
    today = datetime.now(timezone.utc).date()
    expected = {partition_name(_month_start(today, k)) for k in range(3)}
    assert expected <= await partitions(pool)
    qid = await insert_quote(pool, datetime.now(timezone.utc))
    where = await pool.fetchval("SELECT tableoid::regclass::text FROM quotes WHERE id = $1", qid)
    assert where == partition_name(_month_start(today))


@aio
async def test_retention_drops_whole_old_months_only(pool):
    today = datetime.now(timezone.utc).date()
    old_month = _month_start(today, -20)
    async with pool.acquire() as conn:
        await maintain(conn, old_month, ahead=0, retention_months=100)  # create an old partition
    old = await insert_quote(pool, datetime(old_month.year, old_month.month, 10, tzinfo=timezone.utc))
    recent = await insert_quote(pool, datetime.now(timezone.utc))
    async with pool.acquire() as conn:
        result = await maintain(conn, today, retention_months=13)
    assert partition_name(old_month) in result["dropped"]
    assert await pool.fetchval("SELECT count(*) FROM quotes WHERE id = $1", old) == 0
    assert await pool.fetchval("SELECT count(*) FROM quotes WHERE id = $1", recent) == 1
    async with pool.acquire() as conn:  # idempotent
        assert await maintain(conn, today, retention_months=13) == {"created": [], "dropped": []}
