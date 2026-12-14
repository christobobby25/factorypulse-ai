"""OpenTelemetry: tracing and metrics for the API, the workers and the simulator.

Exporters (both optional, both may be on):

* **OTLP/HTTP** when ``FP_OTEL_EXPORTER_OTLP_ENDPOINT`` is set: the local Aspire dashboard in docker compose, or
  any collector.
* **Azure Monitor** when ``APPLICATIONINSIGHTS_CONNECTION_STRING`` is set (Container Apps). Application Insights
  has local authentication disabled, so the exporter authenticates with the workload's managed identity.

Without either, spans are still created (log lines carry ``trace_id``) but nothing is exported.

Context crosses process boundaries as a W3C ``traceparent``: in the CloudEvent extension attribute on the bus, in
Event Hubs application properties, and in the ``traceparent`` column of rows that wait between processes (agent
runs, approval requests). See doc 05 §6 for the resulting trace shape.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from opentelemetry import context as otel_context
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Link, Span, SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

if TYPE_CHECKING:
    from fastapi import FastAPI

log = logging.getLogger(__name__)

_propagator = TraceContextTextMapPropagator()
_configured = False

tracer = trace.get_tracer("factorypulse")
meter = metrics.get_meter("factorypulse")

# Instruments are created on the global proxy meter, so they work before (and without) configure_telemetry().
detection_latency_ms = meter.create_histogram(
    "fp.detection.latency_ms",
    unit="ms",
    description="Reading enqueued to anomaly persisted (and its event published), live streams only.",
)
anomalies_detected = meter.create_counter("fp.anomalies.detected", description="New anomalies, by type and severity.")
agent_tokens = meter.create_counter("fp.agent.tokens", unit="{token}", description="LLM tokens, by model and type.")
agent_cost_usd = meter.create_counter("fp.agent.cost_usd", unit="USD", description="Estimated LLM cost.")
agent_runs = meter.create_counter("fp.agent.runs", description="Finished agent runs, by agent and status.")
agent_run_duration_ms = meter.create_histogram("fp.agent.run.duration_ms", unit="ms", description="Agent run time.")
bus_processed = meter.create_counter("fp.bus.messages", description="Bus messages settled, by queue and outcome.")
actions_executed = meter.create_counter("fp.actions.executed", description="Approved actions executed, by outcome.")
# M9
rate_limited = meter.create_counter("fp.api.rate_limited", description="Requests refused with 429, by limiter.")
authz_denied = meter.create_counter("fp.api.authz_denied", description="Requests refused with 403, by permission.")
notifications_sent = meter.create_counter("fp.notifications", description="In-app notifications written, by kind.")
approval_decision_s = meter.create_histogram(
    "fp.approval.time_to_decision_s", unit="s", description="Request to final decision, by action type."
)
dead_letters_resolved = meter.create_counter("fp.bus.dead_letters.resolved", description="Replayed or discarded.")
break_glass = meter.create_counter("fp.security.break_glass", description="Break-glass sessions, by event.")


def configure_telemetry(
    service_name: str,
    *,
    otlp_endpoint: str | None = None,
    azure_monitor_connection_string: str | None = None,
    sample_ratio: float = 1.0,
    environment: str | None = None,
) -> None:
    """Install the global tracer and meter providers once per process (later calls are no-ops)."""
    global _configured
    if _configured:
        return
    resource = Resource.create(
        {
            "service.name": service_name,
            "service.namespace": "factorypulse",
            **({"deployment.environment.name": environment} if environment else {}),
        }
    )
    provider = TracerProvider(resource=resource, sampler=ParentBased(TraceIdRatioBased(sample_ratio)))
    readers: list[MetricReader] = []
    if otlp_endpoint:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        base = otlp_endpoint.rstrip("/")
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{base}/v1/traces")))
        readers.append(PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=f"{base}/v1/metrics"), 10_000))
    if azure_monitor_connection_string:
        from azure.identity import DefaultAzureCredential
        from azure.monitor.opentelemetry.exporter import AzureMonitorMetricExporter, AzureMonitorTraceExporter

        credential = DefaultAzureCredential()
        provider.add_span_processor(
            BatchSpanProcessor(
                AzureMonitorTraceExporter(connection_string=azure_monitor_connection_string, credential=credential)
            )
        )
        readers.append(
            PeriodicExportingMetricReader(
                AzureMonitorMetricExporter(connection_string=azure_monitor_connection_string, credential=credential),
                60_000,
            )
        )
    trace.set_tracer_provider(provider)
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=readers))
    _configured = True
    log.debug("telemetry configured", extra={"otlp": bool(otlp_endpoint), "azure_monitor": bool(readers)})


def configure_from_settings(settings: Any, service_name: str | None = None) -> None:
    configure_telemetry(
        service_name or settings.service_name,
        otlp_endpoint=settings.otel_exporter_otlp_endpoint,
        azure_monitor_connection_string=settings.applicationinsights_connection_string,
        sample_ratio=settings.otel_sample_ratio,
        environment=str(settings.environment),
    )


def shutdown() -> None:
    """Flush exporters (short-lived processes such as fp-sim and fp-demo)."""
    for provider in (trace.get_tracer_provider(), metrics.get_meter_provider()):
        stop = getattr(provider, "shutdown", None)
        if stop is not None:
            stop()


def instrument_app(app: FastAPI) -> None:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    # SSE streams are long-lived; a span per connection would stay open for minutes.
    FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz,api/v1/health,api/v1/stream")


# ---------------------------------------------------------------- propagation


def current_traceparent() -> str | None:
    """W3C traceparent of the current span, or None when there is no sampled span."""
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    return carrier.get("traceparent")


def context_from(traceparent: str | bytes | None) -> otel_context.Context | None:
    if not traceparent:
        return None
    if isinstance(traceparent, bytes):
        traceparent = traceparent.decode("ascii", "replace")
    ctx = _propagator.extract({"traceparent": traceparent})
    return ctx if trace.get_current_span(ctx).get_span_context().is_valid else None


def trace_id_of(traceparent: str | None) -> str | None:
    """The 32-hex trace id inside a traceparent (stored on audit events and agent runs)."""
    parts = (traceparent or "").split("-")
    return parts[1] if len(parts) == 4 and len(parts[1]) == 32 else None


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None


def link_to_current(attributes: Mapping[str, Any] | None = None) -> list[Link]:
    ctx = trace.get_current_span().get_span_context()
    return [Link(ctx, attributes=dict(attributes or {}))] if ctx.is_valid else []


def property_traceparent(properties: Mapping[Any, Any] | None) -> str | None:
    """traceparent from Event Hubs application properties (keys arrive as bytes)."""
    if not properties:
        return None
    value = properties.get(b"traceparent", properties.get("traceparent"))
    if isinstance(value, bytes):
        return value.decode("ascii", "replace")
    return value if isinstance(value, str) else None


@contextmanager
def span(
    name: str,
    *,
    parent: str | bool | None = True,
    kind: SpanKind = SpanKind.INTERNAL,
    attributes: Mapping[str, Any] | None = None,
    links: Sequence[Link] = (),
) -> Iterator[Span]:
    """Start a current span.

    ``parent=True`` (default) continues the current context; a traceparent string continues that remote context
    (falling back to a new trace when it is missing or invalid); ``parent=False`` starts a new trace.
    """
    if parent is True:
        ctx = None
    elif isinstance(parent, str):
        ctx = context_from(parent) or otel_context.Context()
    else:
        ctx = otel_context.Context()
    attrs = {k: v for k, v in (attributes or {}).items() if v is not None}
    with tracer.start_as_current_span(
        name, context=ctx, kind=kind, attributes=attrs, links=list(links), record_exception=True
    ) as s:
        yield s


def mark_error(s: Span, message: str) -> None:
    s.set_status(Status(StatusCode.ERROR, message[:200]))
