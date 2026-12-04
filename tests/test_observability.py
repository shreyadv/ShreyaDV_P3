from app.observability import ENGINE_SECONDS, render_metrics
from tests.conftest import SPANS


def test_pricing_emits_a_span_and_metrics():
    from app import main
    from app.pricing.compiler import compile_ruleset
    from app.pricing.rules import parse_ruleset

    snap = compile_ruleset(7, parse_ruleset({"rules": [
        {"id": "T", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 10}]}))
    before = ENGINE_SECONDS._sum.get()
    SPANS.clear()
    main._price(snap, {"lines": [{"line_id": "1", "sku": "x", "category": "", "unit_price": 1000, "qty": 2}]})
    span = [s for s in SPANS.get_finished_spans() if s.name == "price_cart"][-1]
    assert span.attributes["promo.version"] == 7
    assert span.attributes["promo.total"] == 1800
    assert span.attributes["promo.exact"] is True
    assert ENGINE_SECONDS._sum.get() > before
    text = render_metrics().decode()
    assert "promo_engine_seconds_bucket" in text and "promo_quotes_total" in text
