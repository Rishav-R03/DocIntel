"""SQS publishers: job submissions and audit replays.

Every message carries the W3C trace context (``traceparent``/``tracestate`` message attributes)
when tracing is on, so the worker continues the submitting request's trace (docintel.tracing).
"""

from typing import Any

from docintel.domain.messages import AuditReplay, JobSubmitted
from docintel.tracing import inject_sqs_attributes, queue_name, sqs_send_span


class JobQueue:
    def __init__(self, sqs: Any, queue_url: str) -> None:
        self._sqs = sqs
        self._queue_url = queue_url

    async def publish(
        self, message: JobSubmitted, *, request_id: str | None, delay_s: int = 0
    ) -> str:
        """``delay_s`` (SQS DelaySeconds, max 900) hides the message for that long: the worker
        uses it to back off from a provider outage without spending a receive."""
        attributes = {"type": {"DataType": "String", "StringValue": message.type}}
        if request_id:
            # Worker logs carry the originating request id even when the trace isn't sampled.
            attributes["request_id"] = {"DataType": "String", "StringValue": request_id}
        with sqs_send_span(queue_name(self._queue_url)) as span:
            inject_sqs_attributes(attributes)
            response = await self._sqs.send_message(
                QueueUrl=self._queue_url,
                MessageBody=message.model_dump_json(),
                MessageAttributes=attributes,
                DelaySeconds=min(max(delay_s, 0), 900),
            )
            message_id: str = response["MessageId"]
            span.set_attribute("messaging.message.id", message_id)
        return message_id


class AuditReplayQueue:
    """Optional: without a queue URL, publishing reports failure and callers fall back to the
    structured ``audit_fallback`` log line."""

    def __init__(self, sqs: Any, queue_url: str | None) -> None:
        self._sqs = sqs
        self._queue_url = queue_url

    async def publish(self, bundle: AuditReplay) -> bool:
        if not self._queue_url:
            return False
        attributes = {"type": {"DataType": "String", "StringValue": bundle.type}}
        with sqs_send_span(queue_name(self._queue_url)):
            inject_sqs_attributes(attributes)
            await self._sqs.send_message(
                QueueUrl=self._queue_url,
                MessageBody=bundle.model_dump_json(),
                MessageAttributes=attributes,
            )
        return True
