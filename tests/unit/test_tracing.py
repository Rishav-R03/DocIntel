"""Tracing: context crosses SQS, spans carry the right attributes, logs carry trace ids, and
nothing happens when tracing is off. Uses an in-memory exporter; no collector needed."""

import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from docintel import tracing
from docintel.domain.ids import uuid7
from docintel.domain.messages import JobSubmitted
from docintel.messaging import JobQueue
from docintel.schemas.registry import get_schema
from docintel.settings import Settings
from docintel.worker.runner import Worker
from tests.fakes import ScriptedGemini, call_error, invoice_payload, pipeline_with, response

QUEUE = "http://sqs.local/000000000000/docintel-test-jobs"
EXPORTER = InMemorySpanExporter()


@pytest.fixture(scope="module", autouse=True)
def provider() -> Iterator[TracerProvider]:
    # The global provider can be set once per process; this module owns it. Other modules keep
    # running against it harmlessly (spans go to memory).
    current = trace.get_tracer_provider()
    if isinstance(current, TracerProvider):
        tp = current
    else:
        tp = TracerProvider()
        trace.set_tracer_provider(tp)
    tp.add_span_processor(SimpleSpanProcessor(EXPORTER))
    tracing._state["provider"] = tp  # what configure_tracing would have done
    yield tp
    tracing._state["provider"] = None


@pytest.fixture(autouse=True)
def clean_exporter() -> None:
    EXPORTER.clear()


def spans(name_contains: str = "") -> list[ReadableSpan]:
    return [s for s in EXPORTER.get_finished_spans() if name_contains in s.name]


class CapturingSQS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.deleted: list[str] = []

    async def send_message(self, **kwargs: Any) -> dict[str, str]:
        self.sent.append(kwargs)
        return {"MessageId": f"msg-{len(self.sent)}"}

    async def delete_message(self, **kwargs: Any) -> None:
        self.deleted.append(kwargs["ReceiptHandle"])

    async def change_message_visibility(self, **_: Any) -> None:
        return None


class TraceRecordingHandler:
    def __init__(self) -> None:
        self.trace_ids: list[int] = []

    async def handle(self, message: Any) -> None:
        self.trace_ids.append(trace.get_current_span().get_span_context().trace_id)


async def test_trace_continues_from_api_through_sqs_into_the_worker() -> None:
    sqs = CapturingSQS()
    with tracing.tracer().start_as_current_span("POST /api/v1/extract") as request_span:
        await JobQueue(sqs, QUEUE).publish(
            JobSubmitted(job_id=uuid7(), schema_id="invoice.v1"), request_id="req-1"
        )
    request_trace = request_span.get_span_context().trace_id

    sent = sqs.sent[0]
    assert "traceparent" in sent["MessageAttributes"]
    assert sent["MessageAttributes"]["request_id"]["StringValue"] == "req-1"  # still there

    # The worker receives what was sent (SQS hands message attributes back unchanged).
    handler = TraceRecordingHandler()
    worker = Worker(sqs=sqs, queue_url=QUEUE, handler=handler, concurrency=1)
    message = {
        "MessageId": "msg-1",
        "ReceiptHandle": "r-1",
        "Body": sent["MessageBody"],
        "MessageAttributes": sent["MessageAttributes"],
        "Attributes": {"ApproximateReceiveCount": "2"},
    }
    await worker._process(message)

    assert handler.trace_ids == [request_trace]  # same trace inside the handler
    [producer] = spans(" send")
    [consumer] = spans(" process")
    assert producer.kind is SpanKind.PRODUCER
    assert consumer.kind is SpanKind.CONSUMER
    assert consumer.parent is not None
    assert consumer.parent.span_id == producer.context.span_id
    assert consumer.attributes is not None
    assert consumer.attributes["messaging.destination.name"] == "docintel-test-jobs"
    assert consumer.attributes["messaging.aws_sqs.receive_count"] == 2
    assert sqs.deleted == ["r-1"]


async def test_message_without_trace_context_starts_a_new_trace() -> None:
    handler = TraceRecordingHandler()
    worker = Worker(sqs=CapturingSQS(), queue_url=QUEUE, handler=handler, concurrency=1)
    await worker._process({"MessageId": "m", "ReceiptHandle": "r", "Body": "{}"})
    [consumer] = spans(" process")
    assert consumer.parent is None  # e.g. a message published before tracing was enabled
    assert handler.trace_ids == [consumer.context.trace_id]


async def test_handler_failure_marks_the_consumer_span_as_error() -> None:
    class Boom:
        async def handle(self, message: Any) -> None:
            raise RuntimeError("poison")

    sqs = CapturingSQS()
    worker = Worker(sqs=sqs, queue_url=QUEUE, handler=Boom(), concurrency=1)
    await worker._process({"MessageId": "m", "ReceiptHandle": "r", "Body": "{}"})
    [consumer] = spans(" process")
    assert consumer.status.status_code.name == "ERROR"
    assert sqs.deleted == []  # not acked: SQS redelivers


def test_no_active_trace_adds_no_attributes() -> None:
    attributes: dict[str, Any] = {}
    tracing.inject_sqs_attributes(attributes)
    assert attributes == {}


def test_log_lines_carry_w3c_and_xray_trace_ids() -> None:
    assert tracing.add_trace_ids(None, "info", {}) == {}  # outside a span: nothing added
    with tracing.tracer().start_as_current_span("x") as span:
        event = tracing.add_trace_ids(None, "info", {"event": "hello"})
    trace_id = format(span.get_span_context().trace_id, "032x")
    assert event["trace_id"] == trace_id
    assert event["xray_trace_id"] == f"1-{trace_id[:8]}-{trace_id[8:]}"
    assert len(event["span_id"]) == 16


async def test_each_gemini_attempt_is_a_span_with_genai_attributes() -> None:
    gemini = ScriptedGemini(call_error(503), response(invoice_payload()))
    pipeline = pipeline_with(gemini)
    await pipeline.run(
        document=b"%PDF-",
        mime_type="application/pdf",
        spec=get_schema("invoice.v1"),
        deadline=time.monotonic() + 30,
        attempts=[],
    )
    failed, succeeded = spans("generate_content")
    assert failed.attributes is not None
    assert succeeded.attributes is not None
    assert failed.attributes["gen_ai.request.model"] == "gemini-3.8-flash"
    assert failed.attributes["docintel.breaker.outcome"] == "failure"
    assert failed.attributes["docintel.retryable"] is True
    assert succeeded.attributes["docintel.breaker.outcome"] == "success"
    assert succeeded.attributes["gen_ai.usage.output_tokens"] > 0
    assert succeeded.kind is SpanKind.CLIENT


def test_http_requests_are_traced_but_health_checks_are_not() -> None:
    app = FastAPI()

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v1/schemas")
    async def schemas() -> list[str]:
        return []

    tracing.instrument_app(app)
    client = TestClient(app)
    client.get("/health/live")
    client.get("/api/v1/schemas")
    server = [s for s in spans() if s.kind is SpanKind.SERVER]
    assert [s.name for s in server] == ["GET /api/v1/schemas"]


def test_disabled_tracing_installs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(tracing._state, "provider", None)
    settings = Settings(
        tracing_enabled=False,
        db_password="x",
        s3_bucket="b",
        sqs_jobs_url="http://q",
    )
    tracing.configure_tracing(settings, component="api")
    assert not tracing.enabled()
    app = FastAPI()
    tracing.instrument_app(app)  # no-op: no middleware added
    assert not any("OpenTelemetry" in repr(m) for m in app.user_middleware)
