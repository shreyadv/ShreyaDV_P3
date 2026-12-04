from datetime import datetime, timezone

import orjson
from pathlib import Path

import asyncpg

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()
_SCHEMA_LOCK = 72_001  # advisory lock id: replicas create the schema one at a time


async def _init_conn(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec(
        "jsonb", encoder=lambda v: orjson.dumps(v).decode(), decoder=orjson.loads, schema="pg_catalog"
    )


async def create_pool(dsn: str, size: int) -> asyncpg.Pool:
    pool = await asyncpg.create_pool(dsn, min_size=2, max_size=size, init=_init_conn)
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _SCHEMA_LOCK)
            await conn.execute(SCHEMA)
        from .partitions import maintain

        await maintain(conn, datetime.now(timezone.utc).date())  # partitions exist before the first quote
    return pool
