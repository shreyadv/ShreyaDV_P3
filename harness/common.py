"""Shared harness helpers. The harness talks to EACH replica directly and
alternates between them, so every scenario really crosses replicas."""
from __future__ import annotations

import asyncio
import itertools
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx

ADMIN_KEY = os.getenv("ADMIN_API_KEY", "dev-admin-key")
REPLICAS = [u.strip() for u in os.getenv("REPLICAS", "http://localhost:8001,http://localhost:8002").split(",") if u.strip()]


class Cluster:
    def __init__(self, timeout: float = 30.0):
        limits = httpx.Limits(max_connections=400, max_keepalive_connections=200)
        self.clients = [httpx.AsyncClient(base_url=u, timeout=timeout, limits=limits) for u in REPLICAS]
        self._rr = itertools.cycle(range(len(self.clients)))

    def any(self) -> httpx.AsyncClient:
        return self.clients[next(self._rr)]

    def at(self, i: int) -> httpx.AsyncClient:
        return self.clients[i % len(self.clients)]

    async def close(self):
        for c in self.clients:
            await c.aclose()

    async def wait_healthy(self, timeout_s: float = 60):
        deadline = time.time() + timeout_s
        for c in self.clients:
            while True:
                try:
                    if (await c.get("/health")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if time.time() > deadline:
                    sys.exit(f"replica {c.base_url} not healthy")
                await asyncio.sleep(0.5)

    async def publish(self, rules: list[dict], activate_in_ms: int | None = 700, note: str = "") -> int:
        """activate_in_ms must exceed the replicas' poll interval (250 ms) so
        every worker has loaded the version before it activates. None = use
        the server default (1.5 s)."""
        body = {"rules": rules, "note": note}
        if activate_in_ms is not None:
            body["activate_at"] = (datetime.now(timezone.utc) + timedelta(milliseconds=activate_in_ms)).isoformat()
        r = await self.at(0).post("/rulesets", json=body, headers={"X-Admin-Key": ADMIN_KEY})
        r.raise_for_status()
        return r.json()["version"]

    async def wait_active(self, version: int, timeout_s: float = 15):
        """Block until EVERY replica serves `version` (or newer). A small
        grace period covers the other worker process behind each port."""
        deadline = time.time() + timeout_s
        for c in self.clients:
            while True:
                r = await c.get("/rulesets/active")
                if r.status_code == 200 and r.json()["version"] >= version:
                    break
                if time.time() > deadline:
                    sys.exit(f"{c.base_url} did not activate v{version}")
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.05)


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")


def check_money(res: dict, lines: list[dict]) -> list[str]:
    """Same invariants as tests/invariants.py, returned as messages instead of asserts."""
    errs = []
    gross = sum(l["unit_price"] * l["qty"] for l in lines)
    if res["gross"] != gross:
        errs.append("gross")
    if res["total"] != gross - res["total_discount"]:
        errs.append("total != gross - discount")
    if sum(l["item_discount"] + l["order_discount"] for l in res["lines"]) != res["total_discount"]:
        errs.append("line discounts do not sum to total discount")
    if any(l["net"] < 0 for l in res["lines"]):
        errs.append("negative line")
    if sum(a["saving"] for a in res["trace"]["applied"]) != res["total_discount"]:
        errs.append("trace savings != discount")
    units = [u for a in res["trace"]["applied"] if not a.get("stackable") for u in a.get("units", [])]
    if len(units) != len(set(units)):
        errs.append("unit used by two promotions")
    if res["trace"]["version"] != res["version"]:
        errs.append("trace version mismatch")
    return errs
