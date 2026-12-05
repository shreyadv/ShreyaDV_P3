"""Metrics (Prometheus) and traces (OpenTelemetry).

Prometheus: with several uvicorn workers per container, each worker is its
own process, so the client runs in multiprocess mode: every worker writes to
PROMETHEUS_MULTIPROC_DIR and GET /metrics/prometheus aggregates all of them.
Without that variable (a plain single-process run) the default registry is used.

OpenTelemetry: spans are always created through the API (a no-op when no SDK
is configured, so it costs nothing). Setting OTEL_EXPORTER_OTLP_ENDPOINT
turns on the SDK and ships spans over OTLP/HTTP, e.g. to Jaeger. FastAPI's
own request spans then become the parents of ours.
"""
from __future__ import annotations

import os

# Multiprocess mode needs its directory to exist before the first metric is
# created. The app's start command creates it; anything else that imports
# this module (tests, the harness, a shell) must not crash because it is missing.
if os.environ.get("PROMETHEUS_MULTIPROC_DIR", None) == "":
    # prometheus_client treats a set-but-empty variable as "write metric files
    # into the current directory"; empty must mean single-process mode.
    del os.environ["PROMETHEUS_MULTIPROC_DIR"]
if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
    os.makedirs(os.environ["PROMETHEUS_MULTIPROC_DIR"], exist_ok=True)

from opentelemetry import trace  # noqa: E402
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest  # noqa: E402

_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5)

QUOTES = Counter("promo_quotes_total", "Quotes priced")
QUOTE_SECONDS = Histogram("promo_quote_request_seconds", "POST /quotes, end to end inside the server", buckets=_BUCKETS)
ENGINE_SECONDS = Histogram("promo_engine_seconds", "Pricing engine time per cart", buckets=_BUCKETS)
INEXACT = Counter("promo_search_inexact_total", "Searches where a deterministic bound or fallback bit")
ORDERS = Counter("promo_orders_total", "POST /orders", ["outcome"])  # created | existing
CLAIMS_LOST = Counter("promo_offer_claims_lost_total", "Once-per-N-days offers lost to a concurrent order")
RETURNS = Counter("promo_returns_total", "Returns recorded")
REFUNDED = Counter("promo_refunded_minor_units_total", "Money refunded (minor units)")
ACTIVE_VERSION = Gauge("promo_active_ruleset_version", "Rule-set version this worker serves", multiprocess_mode="max")

CONTENT_TYPE = CONTENT_TYPE_LATEST
tracer = trace.get_tracer("promo-engine")


def render_metrics() -> bytes:
    path = os.getenv("PROMETHEUS_MULTIPROC_DIR")
    if path:
        from prometheus_client import multiprocess

        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry, path=path)
        return generate_latest(registry)
    from prometheus_client import REGISTRY

    return generate_latest(REGISTRY)


def setup_tracing(replica_id: str) -> bool:
    """Configure the OTel SDK only if an OTLP endpoint is given."""
    if not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(
        resource=Resource.create({"service.name": "promo-engine", "service.instance.id": replica_id})
    )
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return True
