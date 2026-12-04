"""HTTP-level tests: admin auth, the draft -> simulate -> approve workflow and
returns, through the real FastAPI app against a throwaway Postgres database."""
import os
import uuid

import asyncpg
import httpx
import pytest
import pytest_asyncio

ADMIN_URL = os.getenv("TEST_DATABASE_URL", "postgresql://postgres@localhost:5432/postgres")
pytestmark = pytest.mark.asyncio(loop_scope="module")
KEY = {"X-Admin-Key": "test-key"}
RULES = [{"id": "TEN", "kind": "percent_off", "target": {"skus": ["latte"]}, "percent": 10}]
CART = {"customer": {"id": "api-c"}, "lines": [{"line_id": "l1", "sku": "latte", "category": "c", "unit_price": 400, "qty": 3}]}


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def client():
    try:
        admin = await asyncpg.connect(ADMIN_URL, timeout=3)
    except Exception:
        pytest.skip("Postgres not reachable")
    name = f"promo_api_{uuid.uuid4().hex[:8]}"
    await admin.execute(f'CREATE DATABASE "{name}"')
    from app import main
    from app.config import settings

    object.__setattr__(settings, "database_url", ADMIN_URL.rsplit("/", 1)[0] + "/" + name)
    object.__setattr__(settings, "admin_api_key", "test-key")
    object.__setattr__(settings, "activation_delay_ms", 0)
    async with main.lifespan(main.app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
            yield c, settings
    await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    await admin.close()


async def wait_active(c, version):
    from app import main

    await main.S.versions.refresh(main.S.pool)
    assert (await c.get("/rulesets/active")).json()["version"] >= version


async def test_admin_endpoints_require_the_key(client):
    c, settings = client
    assert (await c.post("/rulesets", json={"rules": RULES})).status_code == 401
    assert (await c.post("/rulesets", json={"rules": RULES}, headers={"X-Admin-Key": "wrong"})).status_code == 401
    assert (await c.post("/simulate", json={"rules": RULES})).status_code == 401
    object.__setattr__(settings, "admin_api_key", "")
    try:
        assert (await c.post("/rulesets", json={"rules": RULES}, headers=KEY)).status_code == 503
    finally:
        object.__setattr__(settings, "admin_api_key", "test-key")
    r = await c.post("/rulesets", json={"rules": RULES}, headers=KEY)
    assert r.status_code == 201 and r.json()["lint"] == []


async def test_draft_simulate_approve_four_eyes(client):
    c, _ = client
    r = await c.post("/rulesets", json={"rules": RULES}, headers=KEY)
    await wait_active(c, r.json()["version"])
    assert (await c.post("/quotes", json=CART)).status_code == 201  # history to simulate against

    draft_rules = RULES + [{"id": "DUP", "kind": "percent_off", "target": {"skus": ["latte"]}, "percent": 10}]
    d = (await c.post("/drafts", json={"rules": draft_rules, "note": "promo"}, headers={**KEY, "X-Author": "asha"})).json()
    assert d["status"] == "draft" and d["lint"][0]["code"] == "duplicate"
    did = d["draft_id"]
    r = await c.post(f"/drafts/{did}/approve", json={}, headers={**KEY, "X-Author": "ravi"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "simulate_before_approving"
    sim = (await c.post(f"/drafts/{did}/simulate", json={}, headers=KEY)).json()
    assert sim["status"] == "simulated" and sim["simulation"]["quotes"] >= 1
    r = await c.post(f"/drafts/{did}/approve", json={}, headers={**KEY, "X-Author": "asha"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "four_eyes"
    pub = (await c.post(f"/drafts/{did}/approve", json={}, headers={**KEY, "X-Author": "ravi"})).json()
    assert pub["status"] == "published" and pub["approver"] == "ravi"
    again = (await c.post(f"/drafts/{did}/approve", json={}, headers={**KEY, "X-Author": "ravi"})).json()
    assert again["version"] == pub["version"]  # idempotent
    stored = (await c.get(f"/rulesets/{pub['version']}")).json()
    assert [r["id"] for r in stored["rules"]] == ["TEN", "DUP"]


async def test_return_over_http(client):
    c, _ = client
    r = await c.post("/rulesets", json={"rules": RULES}, headers=KEY)
    await wait_active(c, r.json()["version"])
    q = (await c.post("/quotes", json=CART)).json()
    assert q["total"] == 1080
    o = (await c.post("/orders", json={"quote_id": q["quote_id"]})).json()
    assert (await c.post(f"/orders/{o['order_id']}/confirm")).status_code == 200
    assert (await c.post(f"/orders/{o['order_id']}/cancel")).status_code == 409
    body = {"lines": [{"line_id": "l1", "qty": 1}]}
    assert (await c.post(f"/orders/{o['order_id']}/returns", json=body)).status_code == 422  # header required
    r = await c.post(f"/orders/{o['order_id']}/returns", json=body, headers={"Idempotency-Key": "a"})
    assert r.status_code == 201 and r.json()["refund"] == 360
