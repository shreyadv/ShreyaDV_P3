"""Per-replica cache of compiled, immutable rule-set snapshots.

Publish (any replica):   INSERT one row with activate_at = now() + delay.
                         One SQL statement, so a version is visible all-or-nothing.
Poll (every replica):    load + compile rows with version > highest known.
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
