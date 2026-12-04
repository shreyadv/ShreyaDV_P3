"""Run the whole suite with a real OpenTelemetry SDK installed (in-memory
exporter). FastAPI's built-in telemetry switches on when an SDK provider is
configured, so this also proves every endpoint works with tracing enabled:
an OpenTelemetry version mismatch once broke every request."""
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

SPANS = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(SPANS))
trace.set_tracer_provider(_provider)
