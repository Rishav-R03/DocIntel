"""Distributed tracing (OpenTelemetry), exported over OTLP/HTTP to a collector.

In ECS the collector is an ADOT sidecar that forwards to AWS X-Ray; locally it can be Jaeger
(``docker compose --profile tracing``). Off unless ``tracing_enabled``: then every helper here is a
no-op and the OTel API hands out non-recording spans, so call sites never branch on it.

What a trace covers: HTTP request (FastAPI) -> SQL statements -> SQS send -> [queue] -> worker
"process" span (continued from the message's ``traceparent`` attribute) -> SQL -> each Gemini
attempt (span per attempt, with model, tokens, outcome and breaker state). Sampling is
parent-based: the API decides once per request, and the worker inherits that decision, so a trace
is either complete or absent, never half there.

Not traced at the HTTP-client level: S3 (aioboto3 has no OTel instrumentation; staging timings are
in the job's event timeline) and Gemini's raw HTTP (google-genai uses ``httpx2``, which no OTel
instrumentation hooks; the generate_content span measures the same call).
"""

from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from typing import Any

import structlog
from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from structlog.types import EventDict, WrappedLogger

from docintel.settings import Settings

TRACER_NAME = "docintel"
log = structlog.get_logger(__name__)

_state: dict[str, Any] = {"provider": None}


def tracer() -> trace.Tracer:
    return trace.get_tracer(TRACER_NAME)


def enabled() -> bool:
    return _state["provider"] is not None


def configure_tracing(settings: Settings, *, component: str) -> None:
    """Install the global tracer provider once per process (``component``: api / worker)."""
    if not settings.tracing_enabled or enabled():
        return
    # Imported lazily: none of this is loaded in processes that don't trace (tests, local dev).
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

    provider = TracerProvider(
        resource=Resource.create(
            {
                "service.name": f"{settings.service_name}-{component}",
                "service.namespace": settings.service_name,
                "service.version": settings.version,
                "deployment.environment.name": settings.env,
            }
        ),
        sampler=ParentBased(TraceIdRatioBased(settings.tracing_sample_ratio)),
    )
    # Endpoint from OTEL_EXPORTER_OTLP_ENDPOINT (default http://localhost:4318): the sidecar.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _state["provider"] = provider
    log.info("tracing_enabled", sample_ratio=settings.tracing_sample_ratio)


def shutdown_tracing() -> None:
    """Flush buffered spans (call on graceful shutdown)."""
    provider = _state["provider"]
    if provider is not None:
        provider.shutdown()
        _state["provider"] = None


def instrument_app(app: Any) -> None:
    if not enabled():
        return
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    # Health checks arrive every few seconds from the ALB and ECS: pure noise in traces.
    FastAPIInstrumentor.instrument_app(app, excluded_urls="/health/.*,/ui.*")


def instrument_engine(engine: Any) -> None:
    """SQL spans for an ``AsyncEngine`` (the instrumentation hooks its sync core).

    The instrumentor is a process-wide singleton: only the FIRST call takes effect. Each api and
    worker process creates exactly one engine, so that's sufficient.
    """
    if not enabled():
        return
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    # The instrumentation declares "sqlalchemy < 2.1" and refuses to run on 2.1.x. It only hooks
    # the cursor-execute events, which 2.1 keeps unchanged; tests/integration/test_tracing_sql.py
    # proves the spans appear on our version, so the declared range is skipped deliberately.
    SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine, skip_dep_check=True)


# ----------------------------------------------------------------------------- SQS propagation
def inject_sqs_attributes(attributes: MutableMapping[str, Any]) -> None:
    """Add W3C ``traceparent``/``tracestate`` to SQS message attributes (no-op when not tracing)."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    for key, value in carrier.items():
        attributes[key] = {"DataType": "String", "StringValue": value}


def extract_sqs_context(attributes: Mapping[str, Any]) -> Context:
    carrier = {
        key: value["StringValue"]
        for key, value in attributes.items()
        if isinstance(value, Mapping) and "StringValue" in value
    }
    return propagate.extract(carrier)


@contextmanager
def sqs_send_span(queue: str) -> Iterator[Span]:
    with tracer().start_as_current_span(
        f"{queue} send",
        kind=SpanKind.PRODUCER,
        attributes={
            "messaging.system": "aws_sqs",
            "messaging.operation.type": "send",
            "messaging.destination.name": queue,
        },
    ) as span:
        yield span


@contextmanager
def sqs_process_span(queue: str, message: Mapping[str, Any]) -> Iterator[Span]:
    """Continue the producer's trace (parent = the message's traceparent)."""
    with tracer().start_as_current_span(
        f"{queue} process",
        context=extract_sqs_context(message.get("MessageAttributes", {})),
        kind=SpanKind.CONSUMER,
        attributes={
            "messaging.system": "aws_sqs",
            "messaging.operation.type": "process",
            "messaging.destination.name": queue,
            "messaging.message.id": str(message.get("MessageId", "")),
        },
    ) as span:
        yield span


def queue_name(queue_url: str) -> str:
    return queue_url.rstrip("/").rsplit("/", 1)[-1]


def mark_error(span: Span, exc: BaseException) -> None:
    span.record_exception(exc)
    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))


# ----------------------------------------------------------------------------- log correlation
def add_trace_ids(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    """structlog processor: put the active trace id on every log line, in W3C form and in X-Ray
    form (``1-<8 hex epoch>-<24 hex>``), so a log line leads to its trace and back."""
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        trace_id = format(context.trace_id, "032x")
        event_dict.setdefault("trace_id", trace_id)
        event_dict.setdefault("span_id", format(context.span_id, "016x"))
        event_dict.setdefault("xray_trace_id", f"1-{trace_id[:8]}-{trace_id[8:]}")
    return event_dict
