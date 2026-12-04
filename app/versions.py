"""Per-replica cache of compiled, immutable rule-set snapshots.

Publish (any replica):   INSERT one row with activate_at = now() + delay.
                         One SQL statement, so a version is visible all-or-nothing.
Notify + poll:           publish sends pg_notify; every worker LISTENs and
                         loads + compiles the new row at once. A poll every
                         250 ms is the fallback if a notification is lost.
Activate:                active() = highest loaded version whose activate_at
                         has passed. Because every replica loads the version
                         before its activate_at, they all switch at the same
                         wall-clock instant.
Quote:                   takes one snapshot reference at the start and uses
                         only it, so a quote can never mix two versions.
"""
from __future__ import annotations

import asyncio
import bisect
import logging
import time
from datetime import datetime

import asyncpg

from .pricing.compiler import CompiledRuleSet, compile_ruleset
from .pricing.rules import parse_ruleset

log = logging.getLogger("versions")


class VersionCache:
    def __init__(self) -> None:
        self._snapshots: dict[int, CompiledRuleSet] = {}
        self._activations: list[tuple[float, int]] = []  # (activate_at epoch, version), sorted
        self._max_known = 0
        self.last_poll_ok: float = 0.0
        self.notifications = 0

    def _add(self, version: int, doc: dict, activate_at: datetime) -> None:
        if version in self._snapshots:
            return
        self._snapshots[version] = compile_ruleset(version, parse_ruleset(doc))
        bisect.insort(self._activations, (activate_at.timestamp(), version))
        self._max_known = max(self._max_known, version)

    async def refresh(self, pool: asyncpg.Pool) -> None:
        rows = await pool.fetch(
            "SELECT version, doc, activate_at FROM rule_sets WHERE version > $1 ORDER BY version",
            self._max_known,
        )
        for r in rows:
            self._add(r["version"], r["doc"], r["activate_at"])
        self.last_poll_ok = time.time()

    async def listen_forever(self, dsn: str, pool: asyncpg.Pool) -> None:
        """Push path: publish does pg_notify('rule_sets'); every worker LISTENs
        on its own connection and loads the new version immediately. Polling
        stays on as the fallback, so a lost notification only costs latency."""
        backoff = 0.5
        while True:
            conn = None
            try:
                conn = await asyncpg.connect(dsn)
                woke = asyncio.Event()
                await conn.add_listener("rule_sets", lambda *_: woke.set())
                backoff = 0.5
                while not conn.is_closed():
                    try:
                        await asyncio.wait_for(woke.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        continue
                    woke.clear()
                    try:
                        await self.refresh(pool)
                        self.notifications += 1
                    except Exception:
                        log.exception("refresh after notify failed")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("rule-set listener disconnected; retrying in %.1fs", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10)
            finally:
                if conn is not None and not conn.is_closed():
                    await conn.close()

    async def poll_forever(self, pool: asyncpg.Pool, interval_s: float) -> None:
        while True:
            try:
                await self.refresh(pool)
            except Exception:  # keep serving the versions we have
                log.exception("rule-set poll failed")
            await asyncio.sleep(interval_s)

    def active(self, now: float | None = None) -> CompiledRuleSet | None:
        now = time.time() if now is None else now
        best = None
        for at, v in self._activations:
            if at > now:
                break
            if best is None or v > best:
                best = v
        return self._snapshots.get(best) if best is not None else None

    async def get(self, version: int, pool: asyncpg.Pool) -> CompiledRuleSet | None:
        snap = self._snapshots.get(version)
        if snap is None:
            row = await pool.fetchrow("SELECT doc, activate_at FROM rule_sets WHERE version = $1", version)
            if row is None:
                return None
            self._add(version, row["doc"], row["activate_at"])
            snap = self._snapshots[version]
        return snap

    @property
    def loaded(self) -> list[int]:
        return sorted(self._snapshots)
