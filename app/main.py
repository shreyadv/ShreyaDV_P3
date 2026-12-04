"""HTTP API. Thin layer: validation, persistence, wiring. Pricing logic lives
in app/pricing (pure), concurrency-sensitive redemption in app/orders.py."""
from __future__ import annotations

import asyncio
import hmac
import os
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, Header, HTTPException
import orjson
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from . import orders as orders_mod
from .config import settings
from .db import create_pool
from .pricing.compiler import compile_ruleset
from .pricing.lint import lint
from .pricing.engine import CartLine, PricingContext, outcome, price_cart
from .pricing.rules import parse_ruleset
from .observability import (ACTIVE_VERSION, CONTENT_TYPE, ENGINE_SECONDS, INEXACT, ORDERS, QUOTE_SECONDS, QUOTES,
                            REFUNDED, RETURNS, render_metrics, setup_tracing, tracer)
from .partitions import maintain_forever
from .versions import VersionCache

MAX_UNITS_PER_CART = 2_000


# ------------------------------------------------------------------ models
class LineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_id: str = Field(min_length=1, max_length=64)
    sku: str = Field(min_length=1, max_length=64)
    category: str = Field(default="", max_length=64)
    unit_price: int = Field(ge=0, le=10**10)
    qty: int = Field(ge=1, le=1000)


class CustomerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64)
    visit_number: int | None = Field(default=None, ge=1)


class QuoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    branch_id: str | None = None
    customer: CustomerIn | None = None
    lines: list[LineIn] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def _check(self) -> "QuoteIn":
        if len({line.line_id for line in self.lines}) != len(self.lines):
            raise ValueError("line_id must be unique")
        if sum(line.qty for line in self.lines) > MAX_UNITS_PER_CART:
            raise ValueError(f"cart exceeds {MAX_UNITS_PER_CART} units")
        return self


class PublishIn(BaseModel):
    rules: list[dict]
    activate_at: datetime | None = None
    note: str | None = None


class OrderIn(BaseModel):
    quote_id: uuid.UUID


class ReturnLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_id: str
    qty: int = Field(ge=1, le=1000)


class ReturnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lines: list[ReturnLineIn] = Field(min_length=1, max_length=200)


class WindowIn(BaseModel):
    since: datetime | None = None
    until: datetime | None = None
    limit: int = Field(default=5_000, ge=1, le=50_000)


class SimulateIn(WindowIn):
    rules: list[dict]


class DraftIn(BaseModel):
    rules: list[dict]
    note: str | None = None


class ApproveIn(BaseModel):
    activate_at: datetime | None = None


class FastJSON(Response):
    """JSON via orjson: the quote payload (lines + full trace) is large, and
    the stdlib encoder was a visible share of request time."""

    media_type = "application/json"

    def render(self, content) -> bytes:
        return orjson.dumps(content)


# ------------------------------------------------------------------ state
class State:
    pool = None
    versions = VersionCache()
    poller: asyncio.Task | None = None
    listener: asyncio.Task | None = None
    housekeeping: asyncio.Task | None = None
    engine_ms: deque = deque(maxlen=5_000)
    request_ms: deque = deque(maxlen=5_000)  # POST /quotes, end to end inside the server
    counters: dict = {"quotes": 0, "replays": 0, "orders": 0, "inexact_searches": 0}


S = State()


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_tracing(settings.replica_id)
    S.pool = await create_pool(settings.database_url, settings.pool_size)
    await S.versions.refresh(S.pool)
    S.poller = asyncio.create_task(S.versions.poll_forever(S.pool, settings.poll_interval_ms / 1000))
    S.listener = asyncio.create_task(S.versions.listen_forever(settings.database_url, S.pool))
    S.housekeeping = asyncio.create_task(maintain_forever(S.pool, settings.quote_retention_months))
    yield
    for task in (S.poller, S.listener, S.housekeeping):
        task.cancel()
    await S.pool.close()


app = FastAPI(title="Promotion & pricing engine", lifespan=lifespan, default_response_class=FastJSON)


class QuoteTimer:
    """Tiny ASGI middleware: server-side latency of POST /quotes."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/quotes" or scope["method"] != "POST":
            return await self.inner(scope, receive, send)
        t0 = time.perf_counter()
        try:
            await self.inner(scope, receive, send)
        finally:
            elapsed = time.perf_counter() - t0
            S.request_ms.append(elapsed * 1000)
            QUOTE_SECONDS.observe(elapsed)


app.add_middleware(QuoteTimer)


# ------------------------------------------------------------------ helpers
def _lines(request: dict) -> list[CartLine]:
    return [
        CartLine(l["line_id"], l["sku"], l.get("category", ""), l["unit_price"], l["qty"])
        for l in request["lines"]
    ]


def _ctx(request: dict) -> PricingContext:
    c = request.get("customer") or {}
    return PricingContext(
        customer_id=c.get("id"),
        visit_number=c.get("visit_number"),
        blocked_offers=tuple(request.get("blocked_offers", [])),
    )


def _price(snapshot, request: dict) -> dict:
    with tracer.start_as_current_span("price_cart") as span:
        t0 = time.perf_counter()
        result = price_cart(snapshot, _lines(request), _ctx(request), node_budget=settings.node_budget)
        elapsed = time.perf_counter() - t0
        search = result["trace"]["search"]
        span.set_attribute("promo.version", snapshot.version)
        span.set_attribute("promo.lines", len(request["lines"]))
        span.set_attribute("promo.candidate_rules", search["candidate_rules"])
        span.set_attribute("promo.search_nodes", search["nodes"])
        span.set_attribute("promo.exact", search["exact"])
        span.set_attribute("promo.total", result["total"])
    S.engine_ms.append(elapsed * 1000)
    ENGINE_SECONDS.observe(elapsed)
    if not search["exact"]:
        S.counters["inexact_searches"] += 1
        INEXACT.inc()
    return result


async def _snapshot(version: int):
    snap = await S.versions.get(version, S.pool)
    if snap is None:
        raise HTTPException(404, {"error": "unknown_version", "version": version})
    return snap


def _needs_claim_lookup(snapshot, lines: list[CartLine]) -> bool:
    if any(r.limit for r in snapshot.candidate_item_rules(lines)):
        return True
    return any(r.limit for r in snapshot.order_rules)


# ------------------------------------------------------------------ admin auth
def require_admin(x_admin_key: str | None = Header(default=None)) -> None:
    """Publishing prices and reading history is an admin action. A missing
    server key disables these endpoints rather than leaving them open."""
    if not settings.admin_api_key:
        raise HTTPException(503, {"error": "admin_key_not_configured"})
    if not x_admin_key or not hmac.compare_digest(x_admin_key, settings.admin_api_key):
        raise HTTPException(401, {"error": "invalid_admin_key"})


def _parse(rules: list[dict]):
    try:
        doc = parse_ruleset({"rules": rules})
        compile_ruleset(0, doc)  # reject anything that would not compile
        return doc
    except ValidationError as e:
        raise HTTPException(422, {"error": "invalid_ruleset", "details": e.errors(include_url=False, include_context=False)})


async def _publish(conn, doc, activate_at: datetime | None, note: str | None) -> dict:
    """Must run inside a transaction on `conn`."""
    activate_at = activate_at or (datetime.now(timezone.utc) + timedelta(milliseconds=settings.activation_delay_ms))
    await conn.execute("SELECT pg_advisory_xact_lock(72002)")  # serialise version numbering
    version = await conn.fetchval("SELECT COALESCE(MAX(version), 0) + 1 FROM rule_sets")
    snap = compile_ruleset(version, doc)
    await conn.execute(
        "INSERT INTO rule_sets (version, doc, checksum, activate_at, note) VALUES ($1, $2, $3, $4, $5)",
        version, doc.model_dump(mode="json"), snap.checksum, activate_at, note,
    )
    # Wake every replica now instead of waiting for its next poll (polling stays as the fallback).
    await conn.execute("SELECT pg_notify('rule_sets', $1)", str(version))
    return {"version": version, "activate_at": activate_at.isoformat(), "checksum": snap.checksum,
            "rules": len(doc.rules), "lint": lint(doc)}


# ------------------------------------------------------------------ rule sets
@app.post("/rulesets", status_code=201, dependencies=[Depends(require_admin)])
async def publish(body: PublishIn):
    """Direct publish (automation, emergencies). Marketing uses /drafts."""
    doc = _parse(body.rules)
    async with S.pool.acquire() as conn:
        async with conn.transaction():
            return await _publish(conn, doc, body.activate_at, body.note)


@app.get("/rulesets/active")
async def active_ruleset():
    snap = S.versions.active()
    if snap is None:
        raise HTTPException(503, {"error": "no_active_ruleset"})
    return {"version": snap.version, "checksum": snap.checksum, "rules": len(snap.rules),
            "replica": settings.replica_id}


@app.get("/rulesets/{version}")
async def get_ruleset(version: int):
    row = await S.pool.fetchrow("SELECT * FROM rule_sets WHERE version = $1", version)
    if row is None:
        raise HTTPException(404, {"error": "unknown_version"})
    return {"version": version, "checksum": row["checksum"], "activate_at": row["activate_at"].isoformat(),
            "note": row["note"], **row["doc"]}


# ------------------------------------------------------------------ quotes
@app.post("/quotes", status_code=201)
async def create_quote(body: QuoteIn):
    snapshot = S.versions.active()  # ONE snapshot for the whole quote
    if snapshot is None:
        raise HTTPException(503, {"error": "no_active_ruleset"})
    request = body.model_dump(mode="json")
    lines = _lines(request)
    blocked: list[str] = []
    if body.customer and _needs_claim_lookup(snapshot, lines):
        blocked = await orders_mod.active_claims(S.pool, body.customer.id)
    request["blocked_offers"] = blocked
    result = _price(snapshot, request)
    quote_id = uuid.uuid4()
    await S.pool.execute(
        "INSERT INTO quotes (id, version, request, result, total, replica) VALUES ($1, $2, $3, $4, $5, $6)",
        quote_id, snapshot.version, request, result, result["total"], settings.replica_id,
    )
    S.counters["quotes"] += 1
    QUOTES.inc()
    ACTIVE_VERSION.set(snapshot.version)
    # Return a Response directly: skips FastAPI's (slow) recursive encoder.
    return FastJSON({"quote_id": str(quote_id), **result}, status_code=201)


async def _quote_row(quote_id: uuid.UUID):
    row = await S.pool.fetchrow("SELECT * FROM quotes WHERE id = $1", quote_id)
    if row is None:
        raise HTTPException(404, {"error": "quote_not_found"})
    return row


@app.get("/quotes/{quote_id}")
async def get_quote(quote_id: uuid.UUID):
    row = await _quote_row(quote_id)
    return {"quote_id": str(row["id"]), "created_at": row["created_at"].isoformat(),
            "request": row["request"], **row["result"]}


@app.get("/quotes/{quote_id}/replay")
async def replay_quote(quote_id: uuid.UUID):
    row = await _quote_row(quote_id)
    snapshot = await _snapshot(row["version"])
    replayed = _price(snapshot, row["request"])
    original = row["result"]
    S.counters["replays"] += 1
    return FastJSON({
        "quote_id": str(quote_id),
        "version": row["version"],
        # match = same price, same lines, same applied/rejected rules + reasons, same version
        "match": outcome(replayed) == outcome(original),
        "diagnostics_match": replayed["trace"].get("search") == original["trace"].get("search"),
        "total_match": replayed["total"] == original["total"],
        "trace_match": outcome(replayed)["trace"] == outcome(original)["trace"],
        "original_total": original["total"],
        "replayed_total": replayed["total"],
        "replayed": replayed,
    })


# ------------------------------------------------------------------ orders
@app.post("/orders")
async def create_order(body: OrderIn):
    row = await _quote_row(body.quote_id)
    snapshot = await _snapshot(row["version"])

    def reprice(blocked: list[str]) -> dict:
        req = dict(row["request"])
        req["blocked_offers"] = blocked
        return _price(snapshot, req)

    order, created = await orders_mod.place_order(S.pool, row, snapshot, reprice, settings.order_hold_minutes)
    S.counters["orders"] += int(created)
    ORDERS.labels(outcome="created" if created else "existing").inc()
    return JSONResponse(order, status_code=201 if created else 200)


@app.get("/orders/{order_id}")
async def get_order(order_id: uuid.UUID):
    row = await S.pool.fetchrow("SELECT * FROM orders WHERE id = $1", order_id)
    if row is None:
        raise HTTPException(404, {"error": "order_not_found"})
    return orders_mod._order_view(row)


@app.post("/orders/{order_id}/confirm")
async def confirm(order_id: uuid.UUID):
    code, body = await orders_mod.confirm_order(S.pool, order_id, _snapshot)
    return JSONResponse(body, status_code=code)


@app.post("/orders/{order_id}/cancel")
async def cancel(order_id: uuid.UUID):
    code, body = await orders_mod.cancel_order(S.pool, order_id)
    return JSONResponse(body, status_code=code)


@app.post("/orders/{order_id}/returns")
async def create_return(order_id: uuid.UUID, body: ReturnIn, idempotency_key: str = Header(...)):
    """Return units of a confirmed order; refund = each unit's exact share of
    its line's net. Requires an Idempotency-Key header (retries are safe)."""
    code, out = await orders_mod.return_items(
        S.pool, order_id, [l.model_dump() for l in body.lines], idempotency_key
    )
    if code == 201:
        RETURNS.inc()
        REFUNDED.inc(out["refund"])
    return JSONResponse(out, status_code=code)


# ------------------------------------------------------------------ simulation (level 3)
async def _simulate(draft, w: WindowIn) -> dict:
    until = w.until or datetime.now(timezone.utc)
    since = w.since or (until - timedelta(days=7))
    rows = await S.pool.fetch(
        "SELECT id, request, total FROM quotes WHERE created_at >= $1 AND created_at < $2 ORDER BY created_at, id LIMIT $3",
        since, until, w.limit,
    )
    current = draft_total = changed = 0
    deltas = []
    for r in rows:
        new = price_cart(draft, _lines(r["request"]), _ctx(r["request"]), node_budget=settings.node_budget)["total"]
        current += r["total"]
        draft_total += new
        if new != r["total"]:
            changed += 1
            deltas.append((new - r["total"], str(r["id"])))
    deltas.sort(key=lambda d: (-abs(d[0]), d[1]))
    return {
        "window": {"since": since.isoformat(), "until": until.isoformat()},
        "quotes": len(rows),
        "current_total": current,
        "draft_total": draft_total,
        "delta": draft_total - current,
        "quotes_changed": changed,
        "largest_changes": [{"quote_id": q, "delta": d} for d, q in deltas[:10]],
    }


@app.post("/simulate", dependencies=[Depends(require_admin)])
async def simulate(body: SimulateIn):
    """What would past quotes have cost under a DRAFT rule set? Read-only."""
    return await _simulate(compile_ruleset(-1, _parse(body.rules)), body)


# ------------------------------------------------------------------ drafts: draft -> simulate -> approve
def _draft_view(row) -> dict:
    return {"draft_id": str(row["id"]), "status": row["status"], "author": row["author"], "approver": row["approver"],
            "note": row["note"], "lint": row["lint"], "simulation": row["simulation"], "version": row["version"],
            "rules": len(row["doc"]["rules"])}


@app.post("/drafts", status_code=201, dependencies=[Depends(require_admin)])
async def create_draft(body: DraftIn, x_author: str = Header(...)):
    doc = _parse(body.rules)
    row = await S.pool.fetchrow(
        "INSERT INTO rule_drafts (id, doc, author, note, lint, status) VALUES ($1, $2, $3, $4, $5, 'draft') RETURNING *",
        uuid.uuid4(), doc.model_dump(mode="json"), x_author, body.note, lint(doc),
    )
    return _draft_view(row)


@app.get("/drafts/{draft_id}", dependencies=[Depends(require_admin)])
async def get_draft(draft_id: uuid.UUID):
    row = await S.pool.fetchrow("SELECT * FROM rule_drafts WHERE id = $1", draft_id)
    if row is None:
        raise HTTPException(404, {"error": "draft_not_found"})
    return _draft_view(row)


@app.post("/drafts/{draft_id}/simulate", dependencies=[Depends(require_admin)])
async def simulate_draft(draft_id: uuid.UUID, body: WindowIn):
    row = await S.pool.fetchrow("SELECT * FROM rule_drafts WHERE id = $1", draft_id)
    if row is None:
        raise HTTPException(404, {"error": "draft_not_found"})
    if row["status"] == "published":
        raise HTTPException(409, {"error": "draft_already_published", "version": row["version"]})
    sim = await _simulate(compile_ruleset(-1, parse_ruleset(row["doc"])), body)
    row = await S.pool.fetchrow(
        "UPDATE rule_drafts SET status = 'simulated', simulation = $2, updated_at = now() WHERE id = $1 RETURNING *",
        draft_id, sim,
    )
    return _draft_view(row)


@app.post("/drafts/{draft_id}/approve", dependencies=[Depends(require_admin)])
async def approve_draft(draft_id: uuid.UUID, body: ApproveIn, x_author: str = Header(...)):
    """Publish a draft. Requires a simulation first, and a different person
    from the author (four-eyes)."""
    async with S.pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT * FROM rule_drafts WHERE id = $1 FOR UPDATE", draft_id)
            if row is None:
                raise HTTPException(404, {"error": "draft_not_found"})
            if row["status"] == "published":
                return _draft_view(row)  # idempotent
            if row["status"] != "simulated":
                raise HTTPException(409, {"error": "simulate_before_approving"})
            if x_author == row["author"]:
                raise HTTPException(409, {"error": "four_eyes", "message": "the author cannot approve their own draft"})
            pub = await _publish(conn, parse_ruleset(row["doc"]), body.activate_at, f"draft {draft_id}: {row['note'] or ''}")
            row = await conn.fetchrow(
                """UPDATE rule_drafts SET status = 'published', approver = $2, version = $3, updated_at = now()
                   WHERE id = $1 RETURNING *""",
                draft_id, x_author, pub["version"],
            )
    return {**_draft_view(row), "activate_at": pub["activate_at"]}


# ------------------------------------------------------------------ ops
@app.get("/health")
async def health():
    snap = S.versions.active()
    ok = S.pool is not None and time.time() - S.versions.last_poll_ok < 10
    return JSONResponse(
        {"status": "ok" if ok else "degraded", "replica": settings.replica_id,
         "active_version": snap.version if snap else None, "loaded_versions": S.versions.loaded},
        status_code=200 if ok else 503,
    )


@app.get("/metrics/prometheus")
async def prometheus_metrics():
    """Prometheus text format, aggregated over every worker in this container."""
    return Response(render_metrics(), media_type=CONTENT_TYPE)


@app.get("/metrics")
async def metrics():
    """Per worker process (pid included): each uvicorn worker keeps its own samples."""

    def summary(samples):
        xs = sorted(samples)
        if not xs:
            return None
        p = lambda q: round(xs[min(len(xs) - 1, int(q * len(xs)))], 2)  # noqa: E731
        return {"p50": p(0.5), "p95": p(0.95), "p99": p(0.99), "samples": len(xs)}

    return {"replica": settings.replica_id, "pid": os.getpid(), **S.counters,
            "rule_set_notifications": S.versions.notifications,
            "engine_ms": summary(S.engine_ms), "quote_request_ms": summary(S.request_ms)}
